"""Independent manual new-software upload, immutable evidence and cursor feed."""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import io
import json
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import Response
from openpyxl import Workbook
from sqlalchemy import select, func, tuple_, or_
from sqlalchemy.exc import IntegrityError

from app.config import Settings, get_settings
from app.models import User, UserRole, YingyongbaoImport, YingyongbaoDiscovery, YingyongbaoDiscoveryMapping, DiscoveryEvent
from app.security import get_current_user, require_role_csrf
from app.services.api_access import can_manage_shared_runtime
from app.services.audit import write_audit
from app.services.yingyongbao_daily import MAX_BYTES, archive_daily_workbook
from app.services.yingyongbao_discovery_report import REPORT_STATUSES, REPORT_HEADERS, COUNTER_LABELS
from app.services.yingyongbao_discoveries import HEADERS, parse_discovery_workbook, import_discovery_workbook
from app.services.yingyongbao_page_types import PageTypeRegistryError
from app.timeutil import utcnow, ensure_utc
from app.yingyongbao_api import BoundedUploadRoute, Session, Key, ImportResult, ImportOut, _evidence_block

router=APIRouter(tags=['yingyongbao-discoveries'],route_class=BoundedUploadRoute)
SettingsDep=Annotated[Settings,Depends(get_settings)]


@router.get('/api/v1/yingyongbao/discoveries/template',summary='下载应用宝新软件名单模板')
async def discovery_template(_user:Annotated[User,Depends(get_current_user)],format:Literal['manual','report']='manual'):
    book=Workbook();summary=book.active;summary.title='核对汇总'
    summary.append(['核对基准日期',utcnow().astimezone(timezone(timedelta(hours=8))).strftime('%Y.%m.%d')])
    summary.append(['说明','今日候选发布首次发现；存量只保留基线，不发布动态。' if format=='report' else '新软件名单是明确发布新发现的名单，不是每日版本核对全表。'])
    summary.append(['填写规则','应用标识、名称、页面类型、URL及核对结果必填；华军ID和名称可同时留空，页面类型独立填写。' if format=='report' else '包名和应用宝名称必填；版本未知留空。华军ID/名称/页面类型一起填写或全部留空。'])
    if format=='report':
        summary.append(['报告规则','今日新软件须与全部核对结果中的今日发现行一致；存量行仅保留基线。汇总分类计数可留空，填写时须一致。'])
        for label in sorted(COUNTER_LABELS):summary.append([label,None])
        for name in ('今日新软件','全部核对结果'):
            sheet=book.create_sheet(name);sheet.append(REPORT_HEADERS);sheet.freeze_panes='A2'
            for column in 'ABCDEFGHIJ':sheet.column_dimensions[column].width=30
    else:
        sheet=book.create_sheet('新软件名单');sheet.append(HEADERS);sheet.freeze_panes='A2'
        for column in 'ABCDEFGH':sheet.column_dimensions[column].width=30
    summary.column_dimensions['A'].width=22;summary.column_dimensions['B'].width=110
    stream=io.BytesIO();book.save(stream);book.close()
    download_name='yingyongbao-new-software-report-template.xlsx' if format=='report' else 'yingyongbao-new-software-template.xlsx'
    return Response(stream.getvalue(),media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        headers={'Content-Disposition':f'attachment; filename="{download_name}"','Cache-Control':'no-store'})


@router.post('/api/v1/yingyongbao/discoveries/imports',response_model=ImportResult,summary='导入应用宝新软件名单')
async def upload_discoveries(request:Request,session:Session,settings:SettingsDep,
    user:Annotated[User,Depends(require_role_csrf(UserRole.OWNER,UserRole.ADMIN))],
    file:Annotated[UploadFile,File(...)],):
    try:
        if not await can_manage_shared_runtime(session,user,settings):raise HTTPException(403,'只有部署工作区所有者可导入共享软件目录')
        filename=file.filename or 'new-software.xlsx'
        if not filename.lower().endswith('.xlsx'):raise HTTPException(400,'请选择xlsx新软件名单')
        content=await file.read(MAX_BYTES+1)
        workbook=await asyncio.to_thread(parse_discovery_workbook,content)
        await asyncio.to_thread(archive_daily_workbook,Path(settings.import_dir)/'yingyongbao',workbook,content)
        batch,duplicate=await import_discovery_workbook(session,workbook,filename)
        if not duplicate:
            await write_audit(session,action='yingyongbao.discovery_import',user=user,request=request,
                resource_type='yingyongbao_import',resource_id=batch.id,metadata={'sha256':batch.sha256,**batch.summary})
        await session.commit()
        return {'duplicate':duplicate,'snapshot':ImportOut.model_validate(batch)}
    except PageTypeRegistryError:
        await session.rollback()
        raise HTTPException(503,detail={'code':'page_type_registry_unavailable','message':'华军映射表不可用，请稍后重试'}) from None
    except ValueError as exc:
        await session.rollback();raise HTTPException(400,str(exc)) from exc
    except IntegrityError:
        await session.rollback();raise HTTPException(409,detail={'code':'discovery_import_conflict','message':'目录同时发生变化，本次未提交，请重新导入'}) from None
    except BaseException:
        await session.rollback();raise
    finally:await file.close()


def invalid_cursor():
    return HTTPException(400,detail={'code':'invalid_cursor','message':'新软件游标无效或筛选条件已改变，请从头同步'})


def token(batch,position,fingerprint,secret,*,checkpoint=False):
    prefix='yybdc:' if checkpoint else 'yybdp:'
    payload=base64.urlsafe_b64encode(json.dumps([batch,position,fingerprint],separators=(',',':')).encode()).decode().rstrip('=')
    signature=hmac.new(secret.encode(),(prefix+payload).encode(),hashlib.sha256).hexdigest()
    return prefix+payload+'.'+signature


def decode(cursor,fingerprint,secret):
    try:
        prefix=cursor[:6]
        if prefix not in {'yybdc:','yybdp:'}:raise ValueError
        payload,signature=cursor[6:].split('.')
        expected=hmac.new(secret.encode(),(prefix+payload).encode(),hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature,expected):raise ValueError
        batch,position,bound=json.loads(base64.urlsafe_b64decode(payload+'='*(-len(payload)%4)))
        if not isinstance(batch,str):raise ValueError
        UUID(batch)
        if bound!=fingerprint or not isinstance(position,str) or (prefix=='yybdc:' and position):raise ValueError
        return batch,position,prefix=='yybdc:'
    except (ValueError,TypeError,UnicodeError,binascii.Error):raise invalid_cursor() from None


@router.get('/api/v1/open/yingyongbao/discoveries',summary='应用宝手动新软件发现接口')
async def discovery_feed(request:Request,_key:Key,session:Session,settings:SettingsDep,
    format:Literal['events','checks']='events',package_name:Annotated[str|None,Query(max_length=300)]=None,
    huajun_id:Annotated[str|None,Query(max_length=100)]=None,check_date:date|None=None,import_id:str|None=None,
    source_status:Annotated[str|None,Query(min_length=1,max_length=100)]=None,
    cursor:Annotated[str|None,Query(max_length=4096)]=None,limit:Annotated[int,Query(ge=1,le=2000)]=100,
    offset:Annotated[int,Query(ge=0,le=2**63-1)]=0):
    # Bind the exact request filter before normalizing the numeric lookup.
    # This also preserves signed checkpoints issued with padded ID filters.
    filters=['discoveries-v1',format,package_name,huajun_id,str(check_date)]
    # Keep existing unpinned stream tokens valid, but bind pinned tokens to
    # their explicit scope so removing import_id cannot expand the stream.
    if import_id:filters.extend(['import_id',import_id])
    if source_status is not None:
        if source_status not in REPORT_STATUSES:raise HTTPException(422,'未知原表发现分类')
        filters.extend(['source_status',source_status])
    fingerprint=hashlib.sha256(json.dumps(filters,separators=(',',':')).encode()).hexdigest()
    if huajun_id and huajun_id.isascii() and huajun_id.isdigit() and int(huajun_id)>0:
        huajun_id=str(int(huajun_id))
    batches=select(YingyongbaoImport).where(YingyongbaoImport.kind=='discoveries')
    if check_date:
        start=datetime.combine(check_date,datetime.min.time(),timezone(timedelta(hours=8)))
        batches=batches.where(YingyongbaoImport.checked_at>=(datetime.min.replace(tzinfo=UTC) if check_date==date.min else start))
        if check_date<date.max:batches=batches.where(YingyongbaoImport.checked_at<start+timedelta(days=1))
    order=(YingyongbaoImport.sequence_at,YingyongbaoImport.imported_at,YingyongbaoImport.id)
    position=None;checkpoint=False;anchor=None;batch=None;caught_up=False
    if cursor and offset:raise invalid_cursor()
    if cursor and cursor!='start':
        batch_id,position,checkpoint=decode(cursor,fingerprint,settings.app_secret_key)
        anchor=await session.scalar(batches.where(YingyongbaoImport.id==batch_id))
        if anchor is None:raise invalid_cursor()
        if import_id and import_id!=batch_id:raise invalid_cursor()
        if checkpoint:
            if import_id:
                batch=anchor;caught_up=True
            else:
                batch=await session.scalar(batches.where(tuple_(*order)>tuple_(anchor.sequence_at,anchor.imported_at,anchor.id)).order_by(*order).limit(1))
                if batch is None:batch=anchor;caught_up=True
            position=None
        else:batch=anchor
    elif import_id:
        batch=await session.scalar(batches.where(YingyongbaoImport.id==import_id))
        if batch is None:raise HTTPException(404,detail={'code':'not_found','message':'新软件导入快照不存在'})
    else:
        batch=await session.scalar(batches.order_by(*(order if cursor=='start' else (c.desc() for c in order))).limit(1))
    root=request.scope.get('root_path','').rstrip('/')
    base=select(YingyongbaoDiscovery)
    if batch:base=base.where(YingyongbaoDiscovery.import_id==batch.id)
    if format=='events':base=base.where(YingyongbaoDiscovery.status=='new',YingyongbaoDiscovery.event_id.is_not(None))
    if source_status:base=base.where(YingyongbaoDiscovery.source_metadata['source_status'].as_string()==source_status)
    if package_name:base=base.where(YingyongbaoDiscovery.package_name==package_name)
    if huajun_id:
        identity=YingyongbaoDiscoveryMapping.huajun_id==huajun_id
        if huajun_id.isascii() and huajun_id.isdigit() and int(huajun_id)>0:
            identity=or_(identity,func.ltrim(YingyongbaoDiscoveryMapping.huajun_id,'0')==huajun_id)
        base=base.where(YingyongbaoDiscovery.id.in_(select(YingyongbaoDiscoveryMapping.discovery_id).where(identity)))
    total=0;rows=[];more=False
    if batch and not caught_up:
        total=int(await session.scalar(select(func.count()).select_from(base.subquery())) or 0)
        if position is not None:
            if not await session.scalar(base.where(YingyongbaoDiscovery.package_name==position)):raise invalid_cursor()
            base=base.where(YingyongbaoDiscovery.package_name>position)
        rows=list((await session.scalars(base.order_by(YingyongbaoDiscovery.package_name).offset(offset).limit(limit+1))).all())
        more=len(rows)>limit;rows=rows[:limit]
    row_ids=[r.id for r in rows];mappings={}
    if row_ids:
        for m in (await session.scalars(select(YingyongbaoDiscoveryMapping).where(YingyongbaoDiscoveryMapping.discovery_id.in_(row_ids)).order_by(YingyongbaoDiscoveryMapping.huajun_id))).all():
            mappings.setdefault(m.discovery_id,[]).append({'huajun_id':m.huajun_id,'huajun_name':m.huajun_name,'page_type':m.page_type})
    event_ids=[r.event_id for r in rows if r.event_id];events={}
    if event_ids:events={e.id:e for e in (await session.scalars(select(DiscoveryEvent).where(DiscoveryEvent.id.in_(event_ids)))).all()}
    items=[]
    for r in rows:
        maps=mappings.get(r.id,[])
        selected=next((m for m in maps if m['huajun_id']==huajun_id
            or (huajun_id and m['huajun_id'].isascii() and m['huajun_id'].isdigit()
                and str(int(m['huajun_id']))==huajun_id)),maps[0] if maps else None)
        event=events.get(r.event_id)
        source_meta=r.source_metadata or {}
        item={'id':r.event_id if format=='events' else r.id,'package_name':r.package_name,'app_name':r.app_name,
            'version':r.version,'new_version':r.version,'old_version':None,'status':r.status,
            'upstream_updated_on':r.upstream_updated_on,'detail_url':r.detail_url,'listing_id':r.listing_id,
            'huajun_mappings':maps,'huajun_ids':[m['huajun_id'] for m in maps],
            'huajun_id':selected['huajun_id'] if selected else None,
            'page_type':source_meta.get('page_type') or (selected['page_type'] if selected else None),
            'source_status':source_meta.get('source_status'),'baseline_version':source_meta.get('baseline_version'),
            'announcement_eligible':source_meta.get('announcement_eligible',True),'identifier_kind':source_meta.get('identifier_kind','android_package'),'source_metadata':source_meta,
            'checked_at':ensure_utc(batch.checked_at),'imported_at':ensure_utc(batch.imported_at),
            'manual_import_id':batch.id,'evidence_id':batch.id,'evidence_type':'operator_workbook','evidence':_evidence_block(batch,root)}
        if format=='events':
            if event is None:raise HTTPException(409,detail={'code':'discovery_event_missing','message':'新发现事实缺失，请联系管理员'})
            item.update(event_type='store_first_seen',created_at=ensure_utc(event.created_at),changed_fields=['manual_discovery_import'],
                listing={'id':r.listing_id,'source':'yingyongbao','store_item_id':r.package_name,'name':r.app_name,
                         'version_claimed':r.version,'detail_url':r.detail_url,'huajun_mappings':maps})
        items.append(item)
    resume=token(batch.id,'',fingerprint,settings.app_secret_key,checkpoint=True) if batch else 'start'
    next_token=token(batch.id,rows[-1].package_name,fingerprint,settings.app_secret_key) if more else None
    if batch and not more and not caught_up and not import_id:
        later=await session.scalar(batches.where(tuple_(*order)>tuple_(batch.sequence_at,batch.imported_at,batch.id)).order_by(*order).limit(1))
        if later:next_token=resume
    return {'schema_version':'1','import_kind':'discoveries','format':format,'generated_at':utcnow(),'total':total,
        'limit':limit,'offset':offset,'has_more':next_token is not None,'next_cursor':next_token,'resume_cursor':next_token or resume,
        'snapshot':ImportOut.model_validate(batch) if batch else None,'evidence':_evidence_block(batch,root) if batch else None,
        'summary':batch.summary if batch else {},'items':items}
