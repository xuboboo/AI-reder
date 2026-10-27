"""Explicit, permissioned external bindings for the existing business handlers.

No catch-all proxy: only operations in the checked-in manifest are published.
Handlers keep their request models, tenant guards, role checks and audit writes.
"""
from __future__ import annotations

import json
import inspect
import functools
from typing import get_type_hints
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import Response
from datetime import datetime
from fastapi.routing import APIRoute
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db import get_session
from app.models import ApiKey, User, UserRole
from app.security import api_key_scopes, get_open_api_key

OPERATIONS = json.loads(Path(__file__).with_name('business_operations.json').read_text(encoding='utf-8'))
SCOPE_GRANTS = {
    'business:read': {'business:read','business:write','operations:manage','full'},
    'business:write': {'business:write','operations:manage','full'},
    'operations:manage': {'operations:manage','full'},
    'full': {'full'},
}
GROUP_NAMES = {'catalog':'目录与发现','library':'自定义监控库与导入','search':'版本溯源搜索',
    'tasks':'任务管理','quality':'质量复核与安装包','heat':'软件热度','targeted':'定向监控管理',
    'notifications':'通知渠道与规则','reports':'邮件报表','operations':'来源与运行管理','security':'团队、审计与 API 治理'}


def redact_business_data(value):
    """External business keys do not retrieve stored integration credentials."""
    if isinstance(value,dict):
        result={}
        for key,item in value.items():
            compact=str(key).lower().replace('_','').replace('-','')
            if compact in {'sourceconfig','headers','requestheaders','responseheaders'}:
                result[key]={'configured':bool(item),'redacted':True}
            elif not compact.endswith('id') and any(word in compact for word in ('password','secret','authorization','cookie','token','apikey','credential','privatekey')):
                result[key]='***' if item else item
            else:
                result[key]=redact_business_data(item)
        return result
    if isinstance(value,list):
        return [redact_business_data(item) for item in value]
    if isinstance(value,str) and '://' in value:
        try:
            parsed=urlsplit(value)
        except ValueError:
            return '[invalid URL redacted]'
        hostname=parsed.netloc.rsplit('@',1)[-1]
        query=[(key,'***' if any(word in key.lower() for word in ('key','token','secret','password','signature','credential')) else item)
               for key,item in parse_qsl(parsed.query,keep_blank_values=True)]
        fragment='***' if any(word in parsed.fragment.lower() for word in ('token=','secret=','password=','key=')) else parsed.fragment
        return urlunsplit((parsed.scheme,hostname,parsed.path,urlencode(query),fragment))
    return value


def external_handler(original):
    hints=get_type_hints(original,include_extras=True)
    request_name=next((name for name,hint in hints.items() if hint is Request),None)
    @functools.wraps(original)
    async def endpoint(**kwargs):
        request=kwargs[request_name] if request_name else kwargs.pop('business_context_request')
        result=await original(**kwargs)
        if not isinstance(result,Response) and 'full' not in getattr(request.state,'open_business_scopes',set()):
            return redact_business_data(jsonable_encoder(result,custom_encoder={datetime:lambda value:value}))
        return result
    # Resolve original-module annotations before copying the signature; a
    # wrapper's globals cannot resolve LibraryItemCreate/UploadFile by name.
    signature=inspect.signature(original)
    parameters=[p.replace(annotation=hints.get(p.name,p.annotation)) for p in signature.parameters.values()]
    if request_name is None:
        parameters.append(inspect.Parameter('business_context_request',inspect.Parameter.KEYWORD_ONLY,annotation=Request))
    endpoint.__signature__=signature.replace(parameters=parameters,return_annotation=hints.get('return',signature.return_annotation))
    return endpoint


class BusinessAccess:
    def __init__(self, operation):
        self.operation = operation

    async def __call__(self, request: Request, key: ApiKey = Depends(get_open_api_key),
                       session: AsyncSession = Depends(get_session), settings: Settings = Depends(get_settings)):
        scopes = set(api_key_scopes(key))
        if not scopes.intersection(SCOPE_GRANTS[self.operation['scope']]):
            raise HTTPException(403, detail={'code':'insufficient_business_scope','message':f"此操作需要 {self.operation['scope']} 权限"})
        # New scoped business credentials must always have a live creator.
        # Legacy full keys can retain their existing same-workspace owner fallback.
        user = await session.get(User,key.created_by_user_id) if key.created_by_user_id else None
        if user is None and not key.created_by_user_id and 'full' in scopes:
            from sqlalchemy import select
            user = await session.scalar(select(User).where(User.workspace_id==key.workspace_id,
                User.role==UserRole.OWNER,User.is_active.is_(True)).order_by(User.id).limit(1))
        if not user or not user.is_active or user.workspace_id!=key.workspace_id:
            raise HTTPException(401,detail={'code':'unauthorized','message':'API Key 创建者已失效'})
        if self.operation['method']!='GET' and user.role not in {UserRole.OWNER,UserRole.ADMIN}:
            raise HTTPException(403,detail={'code':'forbidden','message':'写操作需要管理员角色'})
        if self.operation['scope']=='operations:manage':
            from app.services.api_access import can_manage_shared_runtime
            if not await can_manage_shared_runtime(session,user,settings):
                raise HTTPException(403,detail={'code':'forbidden','message':'共享来源运行管理仅部署工作区所有者可操作'})
        if self.operation['method']!='GET':
            from app.models import TaskRecord, NotificationOutbox
            shared = None
            if request.path_params.get('task_id'):
                shared = await session.get(TaskRecord,request.path_params['task_id'])
            elif request.path_params.get('notification_id'):
                shared = await session.get(NotificationOutbox,request.path_params['notification_id'])
            if shared is not None and shared.workspace_id is None:
                from app.services.api_access import can_manage_shared_runtime
                if not scopes.intersection(SCOPE_GRANTS['operations:manage']) or not await can_manage_shared_runtime(session,user,settings):
                    raise HTTPException(403,detail={'code':'forbidden','message':'共享任务和通知操作需要部署所有者的运行管理权限'})
        request.state.open_business_user = user
        request.state.open_business_scopes = scopes
        request.state.open_business_key_id = key.id
        if self.operation['method']!='GET':
            from app.services.audit import write_audit
            await write_audit(session,action='open_business.requested',user=user,request=request,
                resource_type='api_key',resource_id=key.id,
                metadata={'operation':self.operation['name'],'method':self.operation['method'],
                          'path_template':self.operation['path']})
            await session.commit()
        return key


def build_business_router() -> APIRouter:
    from app import api, library_api, quality_api, heat_api, monitoring_api, api_governance
    available = {}
    for module,prefix in [(api,''),(library_api,''),(quality_api,''),(heat_api,''),
                          (monitoring_api,''),(api_governance,'/api/v1')]:
        for route in module.router.routes:
            if isinstance(route,APIRoute):
                for method in route.methods:
                    available[(method,prefix+route.path)] = route
    result = APIRouter()
    for op in OPERATIONS:
        original = available[(op['method'],op['internal_path'])]
        result.add_api_route(op['path'],external_handler(original.endpoint),methods=[op['method']],
            name='open_business_'+op['name'],summary=original.summary or op['name'].replace('_',' '),
            description=(original.description or '')+f"\n\n外部业务 API；最低 Key 权限：{op['scope']}。同时保留创建者当前角色与工作区限制。响应结构与对应业务接口一致。",
            tags=['business · '+GROUP_NAMES[op['group']]],response_model=original.response_model,
            status_code=original.status_code,response_class=original.response_class,
            responses=original.responses,dependencies=[Depends(BusinessAccess(op)),*original.dependencies])

    @result.get('/api/v1/open/capabilities',tags=['open-data'],summary='业务能力与权限清单')
    async def capabilities(key: ApiKey = Depends(get_open_api_key)):
        scopes = set(api_key_scopes(key))
        return {'version':'1','groups':GROUP_NAMES,'operations':[
            {**op,'allowed_by_scope':bool(scopes.intersection(SCOPE_GRANTS[op['scope']]))} for op in OPERATIONS],
            'authentication':'API Key only; effective permission is scope AND creator role AND workspace',
            'session_only':['/api/v1/auth/login','/api/v1/auth/logout','/api/v1/auth/change-password','/api/v1/auth/me']}
    return result
