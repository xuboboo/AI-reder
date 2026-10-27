"""开放数据 API v1.1 契约回归（docs/EXTERNAL_API_DESIGN.md §12）。

真实 router + 真实鉴权链 + external_api.setup_external_api 完整装配
（错误封装 / X-RateLimit 头 / 304 补偿 / schema 裁剪 / 本地 /docs）+
临时 SQLite；不导入 app.main、不读 .env、不触网。

覆盖：ping 免认证、401/403 三态与统一文案、错误封装（422/404/405）、
scope 三态（catalog:webhook 可读可订阅、内部仍 403）、增量游标（严格不重
不漏、同微秒 id 决胜、latest_cursor 记账）、tombstone 可见性、证据白名单
与 410、限流头三件套 + Retry-After、304 补偿扣减、订阅 CRUD（SSRF 拒绝、
重名 409、上限 409、内部面板对外部持有行 409）、openapi schema 裁剪。

签名密钥与口令均在导入期随机生成：测试只关心契约本身，绝不落真实凭据。
"""
from __future__ import annotations

import asyncio
import base64
import gzip
import hashlib
import secrets
import socket
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import ModuleType
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app import config, security
from app.config import Settings
from app.external_api import decode_event_cursor, encode_event_cursor
from app.models import (
    ApiKey,
    ApiKeyRateWindow,
    AuditLog,
    Base,
    DiscoveryEvent,
    EventType,
    EvidenceSnapshot,
    NotificationChannel,
    SoftwareEntity,
    StoreListing,
    User,
    UserRole,
    WatchRule,
    Workspace,
)

PREFIX = "/api/v1"
OPEN = f"{PREFIX}/open"
OWNER_EMAIL = "owner@example.com"
# 随机测试口令 / 随机签名键：JWT 编解码在同一 settings 对象内自洽。
OWNER_PASSWORD = secrets.token_urlsafe(18) + "-Aa1!"
SIGNING_KEY = "test-signing-" + secrets.token_urlsafe(32)
FIELD_KEY = secrets.token_urlsafe(24) + secrets.token_urlsafe(24)

T0 = datetime(2026, 10, 19, 6, 0, tzinfo=timezone.utc)
# 同一微秒的两个事件：游标恢复必须靠 id 决胜，既不重放也不跳过。
T_SAME = datetime(2026, 10, 19, 7, 0, 0, 123456, tzinfo=timezone.utc)
T1 = datetime(2026, 10, 19, 8, 0, tzinfo=timezone.utc)
T2 = datetime(2026, 10, 19, 12, 0, tzinfo=timezone.utc)
T3 = datetime(2026, 10, 19, 16, 0, tzinfo=timezone.utc)


def _forbid_external_io(*_args, **_kwargs):
    raise AssertionError("开放 API 回归测试禁止访问真实数据库、采集器、外网或 NATS")


async def _forbid_external_async_io(*_args, **_kwargs):
    _forbid_external_io()


def make_key_scoped_headers(raw_key: str) -> dict[str, str]:
    return {"X-API-Key": raw_key}


@dataclass
class Harness:
    application: FastAPI
    api: ModuleType
    maker: async_sessionmaker[AsyncSession]
    settings: Settings
    workspace_id: str
    owner_id: str
    listing_ids: dict[str, str]
    event_ids: dict[str, str]
    evidence_id: str
    snapshot_body: bytes

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.application, client=("203.0.113.9", 54321)),
            base_url="https://open-api.test",
        )

    async def seed_key(
        self,
        *,
        scopes: list[str] | None,
        name: str = "direct-key",
        expires_at: datetime | None = None,
        is_active: bool = True,
    ) -> str:
        raw = "psr_" + secrets.token_urlsafe(36)
        async with self.maker() as session:
            session.add(
                ApiKey(
                    workspace_id=self.workspace_id,
                    name=name,
                    prefix=raw[:12],
                    key_hash=security.hash_api_key(raw),
                    is_active=is_active,
                    scopes=scopes,
                    expires_at=expires_at,
                )
            )
            await session.commit()
        return raw

    async def login_owner(self, client: httpx.AsyncClient) -> str:
        response = await client.post(
            f"{PREFIX}/auth/login", json={"email": OWNER_EMAIL, "password": OWNER_PASSWORD}
        )
        assert response.status_code == 200, response.text
        return response.json()["csrf_token"]


@pytest.fixture()
async def harness(tmp_path, monkeypatch) -> AsyncIterator[Harness]:
    settings = Settings.model_construct(
        environment="test",
        app_secret_key=SIGNING_KEY,
        field_encryption_key=FIELD_KEY,
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'open-api-v2.sqlite3').as_posix()}",
        snapshot_dir=tmp_path / "snapshots",
        import_dir=tmp_path / "imports",
        artifact_dir=tmp_path / "artifacts",
        report_dir=tmp_path / "reports",
        access_token_minutes=60,
        open_api_rate_limit_per_hour=10000,
        api_docs_enabled=True,
        open_api_subscriptions_enabled=True,
        open_api_max_subscriptions_per_key=2,
        notifications_enabled=False,
    )
    monkeypatch.setattr(Settings, "model_config", {**Settings.model_config, "env_file": None})

    def isolated_sources(_cls, _settings_cls, **_sources):
        return (lambda: settings.model_dump(),)

    monkeypatch.setattr(Settings, "settings_customise_sources", classmethod(isolated_sources))
    config.get_settings.cache_clear()
    engine = create_async_engine(settings.database_url)
    # 与 app.main 相同：内置 CDN 版 /docs 关闭，由 external_api 提供本地化版本。
    application = FastAPI(docs_url=None, redoc_url=None)
    try:
        from app import api, db, external_api, messaging, open_api
        from app.services import collector_runner

        @event.listens_for(engine.sync_engine, "connect")
        def enable_foreign_keys(connection, _record):
            cursor = connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

        monkeypatch.setattr(db, "SessionLocal", maker)
        monkeypatch.setattr(collector_runner, "SessionLocal", _forbid_external_io)
        monkeypatch.setattr(api, "run_collector", _forbid_external_async_io)
        monkeypatch.setattr(api, "make_lease_owner", _forbid_external_io)
        monkeypatch.setattr(messaging, "connect_nats", _forbid_external_async_io)
        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _forbid_external_async_io)
        monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _forbid_external_io)
        # 订阅创建期的 DNS 复核（ensure_safe_source_url 的解析阶段）在专属
        # 用例中用假 resolver 覆盖；这里统一替换成离线桩，保证任何用例都
        # 不会发起真实 DNS/网络。
        async def _offline_url_safety(_url, **_kwargs):
            return None

        monkeypatch.setattr(external_api, "ensure_safe_source_url", _offline_url_safety)

        async def request_session():
            async with maker() as session:
                yield session

        application.include_router(api.router)
        application.include_router(open_api.router)
        external_api.setup_external_api(application, settings)
        # /docs 的本地 vendor 资产走 main 里的同款静态挂载。
        from pathlib import Path

        from fastapi.staticfiles import StaticFiles

        application.mount(
            "/static",
            StaticFiles(directory=Path(open_api.__file__).parent / "static"),
            name="static",
        )
        application.dependency_overrides[db.get_session] = request_session
        application.dependency_overrides[config.get_settings] = lambda: settings

        workspace_id, owner_id = str(uuid4()), str(uuid4())
        listing_ids = {
            "tencent_a": str(uuid4()),
            "tencent_b": str(uuid4()),
            "lenovo_a": str(uuid4()),
            "tombstoned": str(uuid4()),
            "retired": str(uuid4()),
        }
        entity_id = str(uuid4())
        event_ids = {
            "same_a": str(uuid4()),
            "same_b": str(uuid4()),
            "later": str(uuid4()),
            "on_lenovo": str(uuid4()),
            "tombstone": str(uuid4()),
            "on_retired": str(uuid4()),
        }
        snapshot_body = b"<html>tencent store page snapshot</html>"
        sha256 = hashlib.sha256(snapshot_body).hexdigest()
        snapshot_dir = settings.snapshot_dir / "tencent" / "2026" / "10" / "19"
        snapshot_dir.mkdir(parents=True, exist_ok=True)
        snapshot_path = snapshot_dir / f"{sha256}.html.gz"
        snapshot_path.write_bytes(gzip.compress(snapshot_body))
        evidence_id = str(uuid4())

        async with maker() as session:
            session.add(
                Workspace(id=workspace_id, name="Open v2 workspace", slug="open-api-v2", is_active=True)
            )
            await session.flush()
            session.add(
                User(
                    id=owner_id,
                    workspace_id=workspace_id,
                    email=OWNER_EMAIL,
                    display_name="owner",
                    password_hash=security.hash_password(OWNER_PASSWORD),
                    role=UserRole.OWNER,
                    is_active=True,
                    token_version=0,
                )
            )
            session.add(
                SoftwareEntity(
                    id=entity_id,
                    canonical_name="腾讯会议",
                    normalized_name="腾讯会议",
                    publisher="腾讯",
                    confidence=0.9,
                )
            )
            session.add_all([
                StoreListing(
                    id=listing_ids["tencent_a"],
                    software_id=entity_id,
                    source="tencent",
                    store_item_id="200001",
                    name="腾讯会议",
                    normalized_name="腾讯会议",
                    publisher_claimed="腾讯",
                    version_claimed="3.2.1",
                    category="办公",
                    content_fingerprint="a" * 64,
                    is_active=True,
                    first_seen_at=T0,
                    last_seen_at=T2,
                ),
                StoreListing(
                    id=listing_ids["tencent_b"],
                    software_id=entity_id,
                    source="tencent",
                    store_item_id="200002",
                    name="QQ 浏览器",
                    normalized_name="qq 浏览器",
                    publisher_claimed="腾讯",
                    content_fingerprint="b" * 64,
                    is_active=True,
                    first_seen_at=T0,
                    last_seen_at=T3,
                ),
                StoreListing(
                    id=listing_ids["lenovo_a"],
                    software_id=entity_id,
                    source="lenovo",
                    store_item_id="len-100",
                    name="联想演示软件",
                    normalized_name="联想演示软件",
                    content_fingerprint="c" * 64,
                    is_active=True,
                    first_seen_at=T0,
                    last_seen_at=T3,
                ),
                # 已下架条目：详情端点 404，但事件流必须保留它的 tombstone。
                StoreListing(
                    id=listing_ids["tombstoned"],
                    software_id=entity_id,
                    source="tencent",
                    store_item_id="200003",
                    name="已下架软件",
                    normalized_name="已下架软件",
                    content_fingerprint="d" * 64,
                    is_active=False,
                    first_seen_at=T0,
                    last_seen_at=T1,
                ),
                StoreListing(
                    id=listing_ids["retired"],
                    source="microsoft",
                    store_item_id="9RET",
                    name="Retired source listing",
                    normalized_name="retired source listing",
                    content_fingerprint="e" * 64,
                    is_active=True,
                    first_seen_at=T0,
                    last_seen_at=T3,
                ),
            ])
            session.add(
                EvidenceSnapshot(
                    id=evidence_id,
                    listing_id=listing_ids["tencent_a"],
                    source="tencent",
                    url="https://sdi.3g.qq.com/v/100001",
                    fetched_at=T2,
                    http_status=200,
                    content_type="text/html; charset=utf-8",
                    sha256=sha256,
                    storage_path=str(snapshot_path),
                    response_headers={"x-internal-proxy": "hop-1"},
                )
            )
            # 无 ORM relationship 的跨表 FK：先落 evidence 再落引用它的事件。
            await session.flush()
            session.add_all([
                DiscoveryEvent(
                    id=event_ids["same_a"],
                    listing_id=listing_ids["tencent_a"],
                    event_type=EventType.STORE_METADATA_CHANGED,
                    changed_fields=["description"],
                    created_at=T_SAME,
                ),
                DiscoveryEvent(
                    id=event_ids["same_b"],
                    listing_id=listing_ids["tencent_b"],
                    event_type=EventType.STORE_FIRST_SEEN,
                    created_at=T_SAME,
                ),
                DiscoveryEvent(
                    id=event_ids["later"],
                    listing_id=listing_ids["tencent_a"],
                    event_type=EventType.STORE_VERSION_CHANGED,
                    old_version="3.1.0",
                    new_version="3.2.1",
                    created_at=T2,
                    evidence_snapshot_id=evidence_id,
                ),
                DiscoveryEvent(
                    id=event_ids["on_lenovo"],
                    listing_id=listing_ids["lenovo_a"],
                    event_type=EventType.STORE_VERSION_CHANGED,
                    new_version="9.9",
                    created_at=T3,
                ),
                DiscoveryEvent(
                    id=event_ids["tombstone"],
                    listing_id=listing_ids["tombstoned"],
                    event_type=EventType.STORE_DISAPPEARED,
                    created_at=T1,
                ),
                DiscoveryEvent(
                    id=event_ids["on_retired"],
                    listing_id=listing_ids["retired"],
                    event_type=EventType.STORE_VERSION_CHANGED,
                    created_at=T3,
                ),
            ])
            await session.commit()

        yield Harness(
            application=application,
            api=api,
            maker=maker,
            settings=settings,
            workspace_id=workspace_id,
            owner_id=owner_id,
            listing_ids=listing_ids,
            event_ids=event_ids,
            evidence_id=evidence_id,
            snapshot_body=snapshot_body,
        )
    finally:
        application.dependency_overrides.clear()
        await engine.dispose()
        config.get_settings.cache_clear()


@pytest.fixture()
async def client(harness) -> AsyncIterator[httpx.AsyncClient]:
    async with harness.client() as http:
        yield http


# ---------------------------------------------------------------------------
# ping 与认证三态
# ---------------------------------------------------------------------------


async def test_ping_is_open_unauthenticated(client: httpx.AsyncClient):
    response = await client.get(f"{PREFIX}/ping")
    assert response.status_code == 200
    body = response.json()
    assert body["pong"] is True
    assert body["version"] and body["generated_at"].endswith("Z")


async def test_business_facade_scope_crud_and_tenant_isolation(harness: Harness, client: httpx.AsyncClient):
    from app.business_api import build_business_router,OPERATIONS
    harness.application.include_router(build_business_router())
    async def key(scope,workspace=None,creator=True):
        raw='psr_'+secrets.token_urlsafe(36)
        async with harness.maker() as s:
            s.add(ApiKey(workspace_id=workspace or harness.workspace_id,name='business-test',prefix=raw[:12],
                key_hash=security.hash_api_key(raw),scopes=[scope],created_by_user_id=harness.owner_id if creator else None))
            await s.commit()
        return {'X-API-Key':raw}
    reader=await key('business:read');writer=await key('business:write');catalog=await key('catalog:read')
    for header in [{},catalog]:
        r=await client.get(f'{OPEN}/business/library/items',headers=header)
        assert r.status_code in (401,403),r.text
    r=await client.get(f'{OPEN}/capabilities',headers=reader)
    assert r.status_code==200 and len(r.json()['operations'])==len(OPERATIONS)
    r=await client.get(f'{OPEN}/business/library/items',headers=reader)
    assert r.status_code==200,r.text
    assert r.headers['Cache-Control']=='no-store'
    integration_secret=secrets.token_urlsafe(24)
    data={'name':'Isolated monitor','source_type':'manual','is_enabled':False,'check_now':False,'notify_on_update':False,
          'source_config':{'headers':{'Authorization':integration_secret}},'official_url':'https://example.com/?token='+integration_secret}
    assert (await client.post(f'{OPEN}/business/library/items',headers=reader,json=data)).status_code==403
    r=await client.post(f'{OPEN}/business/library/items',headers=writer,json=data)
    assert r.status_code==201,r.text
    item=r.json();iid=item['id'] if 'id' in item else item['item']['id']
    assert integration_secret not in r.text and item['source_config']['redacted'] is True
    detail=await client.get(f'{OPEN}/business/library/items/{iid}',headers=reader)
    assert detail.status_code==200 and integration_secret not in detail.text
    export=await client.get(f'{OPEN}/business/library/export.csv',headers=reader)
    assert export.status_code==200 and integration_secret not in export.text
    r=await client.patch(f'{OPEN}/business/library/items/{iid}',headers=writer,json={'tags':['external']})
    assert r.status_code==200,r.text
    assert (await client.get(f'{PREFIX}/team',headers=writer)).status_code==403
    assert (await client.post(f'{OPEN}/business/api-keys',headers=writer,json={'name':'escalation','scope':'full'})).status_code==403
    assert (await client.post(f'{OPEN}/business/crawl/tencent',headers=writer)).status_code==403
    other=str(uuid4());uid=str(uuid4())
    async with harness.maker() as s:
        s.add(Workspace(id=other,name='Other business',slug='other-business'))
        await s.flush()
        s.add(User(id=uid,workspace_id=other,email='business-other@example.com',display_name='Other',role=UserRole.OWNER,password_hash='unused'))
        await s.commit()
    raw='psr_'+secrets.token_urlsafe(36)
    async with harness.maker() as s:
        s.add(ApiKey(workspace_id=other,name='other',prefix=raw[:12],key_hash=security.hash_api_key(raw),scopes=['business:write'],created_by_user_id=uid));await s.commit()
    assert (await client.patch(f'{OPEN}/business/library/items/{iid}',headers={'X-API-Key':raw},json={'name':'tamper'})).status_code==404
    r=await client.delete(f'{OPEN}/business/library/items/{iid}',headers=writer)
    assert r.status_code in (200,204),r.text
    async with harness.maker() as s:
        audits=(await s.scalars(select(AuditLog).where(AuditLog.action=='open_business.requested'))).all()
        assert audits and all(a.resource_type=='api_key' and a.resource_id for a in audits)
    assert (await client.get(f'{OPEN}/business/library/items',headers=await key('business:read',creator=False))).status_code==401
    imported=await client.post(f'{OPEN}/business/targeted-watch/import',headers=writer,json={'names':['Manual identity verification']})
    assert imported.status_code==200,imported.text
    async with harness.maker() as s:
        from app.models import TargetedWatchEntry
        entry=await s.scalar(select(TargetedWatchEntry).where(TargetedWatchEntry.name=='Manual identity verification'))
        eid=entry.id
        listing=await s.get(StoreListing,harness.listing_ids['tencent_a']);listing.detail_verified_at=T3;await s.commit()
    binding={'listing_id':harness.listing_ids['tencent_a'],'confirmed_same_product':True}
    first=await client.post(f'{OPEN}/business/targeted-watch/entries/{eid}/matches',headers=writer,json=binding)
    assert first.status_code==200 and first.json()['existing'] is False,first.text
    repeat=await client.post(f'{OPEN}/business/targeted-watch/entries/{eid}/matches',headers=writer,json=binding)
    assert repeat.status_code==200 and repeat.json()['existing'] is True
    removed=await client.delete(f"{OPEN}/business/targeted-watch/entries/{eid}/matches/{binding['listing_id']}",headers=writer)
    assert removed.status_code==200


async def test_business_facade_roles_revocation_runtime_and_manifest(harness: Harness,client: httpx.AsyncClient):
    from app.business_api import build_business_router,OPERATIONS
    harness.application.include_router(build_business_router())
    async def headers(scope):
        raw='psr_'+secrets.token_urlsafe(36)
        async with harness.maker() as s:
            k=ApiKey(workspace_id=harness.workspace_id,name='role-test',prefix=raw[:12],key_hash=security.hash_api_key(raw),scopes=[scope],created_by_user_id=harness.owner_id)
            s.add(k);await s.commit()
            return {'Authorization':'Bearer '+raw},k.id
    h,kid=await headers('operations:manage')
    # The fixture workspace is not the configured bootstrap deployment workspace.
    assert (await client.post(f'{OPEN}/business/source-health/tencent/probe',headers=h)).status_code==403
    h,kid=await headers('business:write')
    async with harness.maker() as s:
        owner=await s.get(User,harness.owner_id);owner.role=UserRole.VIEWER;await s.commit()
    r=await client.post(f'{OPEN}/business/library/items',headers=h,json={'name':'blocked'})
    assert r.status_code==403
    assert (await client.get(f'{OPEN}/subscriptions',headers=h)).status_code==403
    from app.services.api_access import subscription_delivery_allowed
    async with harness.maker() as s:
        assert not await subscription_delivery_allowed(s,kid,harness.workspace_id,harness.settings)
    async with harness.maker() as s:
        owner=await s.get(User,harness.owner_id);owner.role=UserRole.OWNER
        k=await s.get(ApiKey,kid);k.is_active=False;await s.commit()
    assert (await client.get(f'{OPEN}/business/library/items',headers=h)).status_code==401
    schema=(await client.get('/openapi.json')).json()
    assert all(op['path'] in schema['paths'] for op in OPERATIONS)
    upload=schema['paths'][f'{OPEN}/business/library/imports']['post']['requestBody']['content']
    assert 'multipart/form-data' in upload
    assert '/api/v1/library/items' not in schema['paths']
    from app.models import TaskRecord,TaskStatus
    # A deployment-owner-created workspace key still cannot mutate global work.
    async with harness.maker() as s:
        ws=await s.get(Workspace,harness.workspace_id);ws.slug=harness.settings.bootstrap_workspace_slug
        shared_id=str(uuid4())
        s.add(TaskRecord(id=shared_id,workspace_id=None,task_type='test',subject='test',dedupe_key='shared-business-test'))
        await s.commit()
    h,_=await headers('business:write')
    assert (await client.post(f'{OPEN}/business/tasks/{shared_id}/cancel',headers=h)).status_code==403
    async with harness.maker() as s:
        assert (await s.get(TaskRecord,shared_id)).status==TaskStatus.QUEUED
    # Promotion must not expand credentials that have already been shared.
    uid=str(uuid4())
    async with harness.maker() as s:
        s.add(User(id=uid,workspace_id=harness.workspace_id,email='business-promotion@example.com',display_name='Promotion',password_hash='unused',role=UserRole.VIEWER))
        await s.flush()
        keys=[]
        for scope in ('business:read','business:write','operations:manage'):
            raw='psr_'+secrets.token_urlsafe(36)
            key=ApiKey(workspace_id=harness.workspace_id,created_by_user_id=uid,name='promote',prefix=raw[:12],key_hash=security.hash_api_key(raw),scopes=[scope])
            s.add(key);await s.flush();keys.append(key.id)
        await s.commit()
    full=await harness.seed_key(scopes=['full'])
    r=await client.patch(f'{PREFIX}/team/{uid}',headers={'X-API-Key':full},json={'role':'admin'})
    assert r.status_code==200,r.text
    async with harness.maker() as s:
        assert all([not (await s.get(ApiKey,k)).is_active for k in keys])


async def test_business_manifest_complete_and_every_route_rejects_catalog_key(harness: Harness,client: httpx.AsyncClient):
    from app.business_api import build_business_router,OPERATIONS
    from app.business_api import redact_business_data
    assert redact_business_data('https://[')=='[invalid URL redacted]'
    from app import library_api,quality_api,heat_api,monitoring_api,api_governance
    from fastapi.routing import APIRoute
    harness.application.include_router(build_business_router())
    available=set()
    for module,prefix in [(harness.api,''),(library_api,''),(quality_api,''),(heat_api,''),(monitoring_api,''),(api_governance,'/api/v1')]:
        available.update((method,prefix+r.path) for r in module.router.routes if isinstance(r,APIRoute)
            for method in r.methods if not (prefix+r.path).startswith('/api/v1/auth/'))
    assert {(o['method'],o['internal_path']) for o in OPERATIONS}==available
    raw=await harness.seed_key(scopes=['catalog:read'])
    import re
    for op in OPERATIONS:
        path=re.sub(r'\{[^}]+\}',str(uuid4()),op['path'])
        response=await client.request(op['method'],path,headers={'X-API-Key':raw})
        assert response.status_code==403,(op,response.status_code,response.text[:200])


async def test_multiple_event_types_union_offset_and_cursor_all_sources(harness: Harness, client: httpx.AsyncClient):
    raw=await harness.seed_key(scopes=['catalog:read'])
    headers=make_key_scoped_headers(raw)
    async with harness.maker() as session:
        lid=str(uuid4())
        session.add(StoreListing(id=lid,source='qihoo360',store_item_id='multi-test',name='Multi source',normalized_name='multi source',content_fingerprint='f'*64))
        await session.flush()
        session.add(DiscoveryEvent(listing_id=lid,event_type=EventType.STORE_FIRST_SEEN,created_at=T3))
        await session.commit()
    kinds=['store_first_seen','store_version_changed']
    params=[('event_types',kind) for kind in kinds]
    baseline=set()
    for kind in kinds:
        page=(await client.get(f'{OPEN}/events',params={'event_type':kind,'limit':500},headers=headers)).json()
        baseline.update(r['id'] for r in page['items'])
    offset_ids=[]; offset=0
    while True:
        response=await client.get(f'{OPEN}/events',params=params+[('limit',2),('offset',offset)],headers=headers)
        assert response.status_code==200
        page=response.json()
        assert page['total']==len(baseline)
        offset_ids.extend(r['id'] for r in page['items'])
        if not page['has_more']: break
        offset+=len(page['items'])
    assert len(offset_ids)==len(set(offset_ids)) and set(offset_ids)==baseline
    cursor='start'; events=[]
    while True:
        response=await client.get(f'{OPEN}/events',params=params+[('limit',2),('cursor',cursor)],headers=headers)
        assert response.status_code==200
        page=response.json()
        assert page['offset'] is None and page['total'] is None
        assert page['resume_cursor']!=cursor or not page['items']
        events.extend(page['items']); cursor=page['resume_cursor']
        if not page['has_more']: break
    assert set(r['id'] for r in events)==baseline and len(events)==len(baseline)
    assert {r['event_type'] for r in events}==set(kinds)
    assert {r['listing']['source'] for r in events}=={'tencent','qihoo360','lenovo'}
    assert [r['id'] for r in events]==list(reversed(offset_ids))
    # New events after the consumed checkpoint are delivered exactly once.
    async with harness.maker() as session:
        ids=[]
        for kind in (EventType.STORE_FIRST_SEEN,EventType.STORE_VERSION_CHANGED,EventType.STORE_METADATA_CHANGED):
            eid=str(uuid4()); ids.append(eid)
            session.add(DiscoveryEvent(id=eid,listing_id=lid,event_type=kind,created_at=T3+timedelta(seconds=1)))
        await session.commit()
    added=(await client.get(f'{OPEN}/events',params=params+[('cursor',cursor)],headers=headers)).json()
    assert {r['id'] for r in added['items']}==set(ids[:2])
    caught=(await client.get(f'{OPEN}/events',params=params+[('cursor',added['resume_cursor'])],headers=headers)).json()
    assert caught['items']==[] and caught['resume_cursor']==added['resume_cursor']
    one_source=(await client.get(f'{OPEN}/events',params=params+[('source','lenovo')],headers=headers)).json()
    assert one_source['items'] and all(r['listing']['source']=='lenovo' for r in one_source['items'])


async def test_multiple_event_types_validation_and_history_routes(harness: Harness, client: httpx.AsyncClient):
    raw=await harness.seed_key(scopes=['catalog:read'])
    headers=make_key_scoped_headers(raw)
    params=[('event_types','store_first_seen'),('event_types','store_version_changed')]
    duplicate=(await client.get(f'{OPEN}/events',params=params+[params[0]],headers=headers)).json()
    ordinary=(await client.get(f'{OPEN}/events',params=params,headers=headers)).json()
    assert duplicate['total']==ordinary['total'] and duplicate['items']==ordinary['items']
    for values,status,code in [
        (params+[('event_type','store_first_seen')],400,'conflicting_event_types'),
        ([('event_types','unknown')],422,'validation_error'),
        ([('event_types','')],422,'validation_error'),
        ([('event_types','store_first_seen,store_version_changed')],422,'validation_error'),
        ([('event_types','store_first_seen')]*5,422,'validation_error'),
    ]:
        response=await client.get(f'{OPEN}/events',params=values,headers=headers)
        assert response.status_code==status and response.json()['detail']['code']==code
    lid=harness.listing_ids['tencent_a']
    detail=(await client.get(f'{OPEN}/listings/{lid}',headers=headers)).json()
    for path in [f'/listings/{lid}/events',f"/software/{detail['software_id']}/events"]:
        response=await client.get(OPEN+path,params=params+[('cursor','start')],headers=headers)
        assert response.status_code==200
        assert all(r['event_type'] in {'store_first_seen','store_version_changed'} for r in response.json()['items'])


async def test_missing_forged_revoked_expired_keys_all_uniform_401(
    harness: Harness, client: httpx.AsyncClient
):
    revoked = await harness.seed_key(scopes=["catalog:read"], is_active=False, name="revoked")
    expired = await harness.seed_key(
        scopes=["catalog:read"],
        expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
        name="expired",
    )
    missing = await client.get(f"{OPEN}/meta", headers={})
    assert missing.status_code == 401
    assert missing.headers.get("WWW-Authenticate") == "ApiKey"
    assert missing.json() == {
        "detail": {"code": "unauthorized", "message": "缺少 API Key，请通过 X-API-Key 头提供"}
    }
    # 统一错误封装 + 统一文案防枚举：不存在/吊销/过期完全同形同文。
    for headers in (
        {"X-API-Key": "psr_" + secrets.token_urlsafe(36)},
        {"X-API-Key": revoked},
        {"X-API-Key": expired},
    ):
        response = await client.get(f"{OPEN}/meta", headers=headers)
        assert response.status_code == 401
        assert response.headers.get("WWW-Authenticate") == "ApiKey"
        assert response.json() == {"detail": {"code": "unauthorized", "message": "无效 API Key"}}


async def test_scopeless_key_gets_403_envelope(harness: Harness, client: httpx.AsyncClient):
    raw = await harness.seed_key(scopes=["inventory:write"], name="no-open-scope")
    response = await client.get(f"{OPEN}/meta", headers=make_key_scoped_headers(raw))
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "forbidden"


async def test_internal_api_keeps_default_error_shape(harness: Harness, client: httpx.AsyncClient):
    # 程序化构造的错误口令（绝不写可用凭据字面量）。
    wrong = (OWNER_PASSWORD + "-wrong")[: len(OWNER_PASSWORD) + 6]
    response = await client.post(
        f"{PREFIX}/auth/login", json={"email": OWNER_EMAIL, "password": wrong}
    )
    assert response.status_code == 401
    detail = response.json()["detail"]
    assert isinstance(detail, str)  # 内部面维持 FastAPI 默认形状，不走开放封装


# ---------------------------------------------------------------------------
# 统一错误封装
# ---------------------------------------------------------------------------


async def test_error_envelope_shapes(harness: Harness, client: httpx.AsyncClient):
    raw = await harness.seed_key(scopes=["catalog:read"])
    headers = make_key_scoped_headers(raw)
    validation = await client.get(f"{OPEN}/listings", params={"limit": 0}, headers=headers)
    assert validation.status_code == 422
    assert validation.json()["detail"]["code"] == "validation_error"

    missing = await client.get(f"{OPEN}/definitely-not-a-route", headers=headers)
    assert missing.status_code == 404
    assert missing.json()["detail"]["code"] == "not_found"

    wrong_method = await client.post(f"{OPEN}/listings", headers=headers)
    assert wrong_method.status_code == 405
    assert wrong_method.json()["detail"]["code"] == "method_not_allowed"

    # 错误响应同样带 X-Request-ID。
    assert missing.headers.get("X-Request-ID")


async def test_listings_envelope_has_generated_at_and_has_more(
    harness: Harness, client: httpx.AsyncClient
):
    raw = await harness.seed_key(scopes=["catalog:read"])
    page = (
        await client.get(f"{OPEN}/listings", params={"limit": 2}, headers=make_key_scoped_headers(raw))
    ).json()
    assert page["total"] == 3
    assert page["limit"] == 2 and page["offset"] == 0
    assert page["has_more"] is True
    assert page["next_cursor"] is None
    assert page["generated_at"].endswith("Z")
    # publisher 过滤（6.3 扩展）。
    by_publisher = (
        await client.get(
            f"{OPEN}/listings", params={"publisher": "腾讯"}, headers=make_key_scoped_headers(raw)
        )
    ).json()
    assert by_publisher["total"] == 2


# ---------------------------------------------------------------------------
# tombstone 可见性（6.8 修订）
# ---------------------------------------------------------------------------


async def test_start_cursor_drains_all_pages_and_resumes_from_consumed_not_high_water(harness: Harness, client: httpx.AsyncClient, monkeypatch):
    from app import external_api
    raw=await harness.seed_key(scopes=["catalog:read"])
    headers=make_key_scoped_headers(raw)
    # Simulate the high-water moving beyond the selected page. Consumers must
    # resume after the delivered last event, even on a final page.
    future=encode_event_cursor(T3+timedelta(days=100),str(uuid4()))
    async def moved_high_water(*args,**kwargs): return future
    monkeypatch.setattr(external_api,'_latest_event_cursor',moved_high_water)
    cursor='start'
    seen=[]
    while True:
        r=await client.get(f"{OPEN}/events",params={'cursor':cursor,'limit':2},headers=headers)
        assert r.status_code==200
        body=r.json()
        assert body['latest_cursor']==future
        assert body['resume_cursor']!=future
        for item in body['items']:
            assert item['id'] not in seen
            seen.append(item['id'])
        cursor=body['resume_cursor']
        if not body['has_more']: break
    baseline=(await client.get(f"{OPEN}/events",params={'limit':500},headers=headers)).json()
    assert set(seen)=={item['id'] for item in baseline['items']}
    caught=(await client.get(f"{OPEN}/events",params={'cursor':cursor},headers=headers)).json()
    assert caught['items']==[] and caught['resume_cursor']==cursor


async def test_tombstone_event_visible_but_detail_hidden(harness: Harness, client: httpx.AsyncClient):
    raw = await harness.seed_key(scopes=["catalog:read"])
    headers = make_key_scoped_headers(raw)
    page = (await client.get(f"{OPEN}/events", params={"event_type": "store_disappeared"}, headers=headers)).json()
    assert page["total"] == 1
    tombstone = page["items"][0]
    assert tombstone["id"] == harness.event_ids["tombstone"]
    # tombstone 内嵌 listing 摘要是该条目终态字段的唯一渠道。
    assert tombstone["listing"]["id"] == harness.listing_ids["tombstoned"]

    detail = await client.get(f"{OPEN}/listings/{harness.listing_ids['tombstoned']}", headers=headers)
    assert detail.status_code == 404
    assert detail.json()["detail"]["code"] == "listing_not_found"


# ---------------------------------------------------------------------------
# software 详情与跨源事件（6.6 / 6.7）
# ---------------------------------------------------------------------------


async def test_software_detail_and_cross_source_events(harness: Harness, client: httpx.AsyncClient):
    raw = await harness.seed_key(scopes=["catalog:read"])
    headers = make_key_scoped_headers(raw)
    entity_id = (
        await client.get(f"{OPEN}/software", params={"q": "腾讯会议"}, headers=headers)
    ).json()["items"][0]["id"]

    detail = await client.get(f"{OPEN}/software/{entity_id}", headers=headers)
    assert detail.status_code == 200
    body = detail.json()
    assert body["canonical_name"] == "腾讯会议"
    assert body["listing_count"] == 3
    assert {row["source"] for row in body["listings"]} == {"tencent", "lenovo"}

    events = (await client.get(f"{OPEN}/software/{entity_id}/events", headers=headers)).json()
    assert events["total"] == 5  # 含 tombstone，不含退役来源
    missing = await client.get(f"{OPEN}/software/{str(uuid4())}", headers=headers)
    assert missing.status_code == 404
    assert missing.json()["detail"]["code"] == "software_not_found"


# ---------------------------------------------------------------------------
# 增量游标（5.3）
# ---------------------------------------------------------------------------


async def test_cursor_increment_no_replay_no_skip_same_microsecond(harness: Harness, client: httpx.AsyncClient):
    raw = await harness.seed_key(scopes=["catalog:read"])
    headers = make_key_scoped_headers(raw)
    # 从"纪元前"合成游标起步，等价于从头全量拉取（cursor 模式严格大于谓词）。
    cursor = encode_event_cursor(datetime(1970, 1, 1, tzinfo=timezone.utc), "0" * 8 + "-0000-4000-8000-000000000000")
    all_ids: list[str] = []
    for _ in range(10):
        page = (await client.get(f"{OPEN}/events", params={"limit": 2, "cursor": cursor}, headers=headers)).json()
        all_ids.extend(item["id"] for item in page["items"])
        if not page["has_more"]:
            assert page["next_cursor"] is None
            break
        cursor = page["next_cursor"]
        assert cursor
    assert len(all_ids) == len(set(all_ids)), "游标翻页不得重放事件"
    # 退役来源的事件仍被排除；其余全部事件恰好各出现一次（同微秒两条都在）。
    assert set(all_ids) == set(harness.event_ids.values()) - {harness.event_ids["on_retired"]}
    assert harness.event_ids["same_a"] in all_ids and harness.event_ids["same_b"] in all_ids

    first = (
        await client.get(f"{OPEN}/events", params={"limit": 2, "cursor": encode_event_cursor(
            datetime(1970, 1, 1, tzinfo=timezone.utc), "0" * 8 + "-0000-4000-8000-000000000000"
        )}, headers=headers)
    ).json()
    assert first["total"] is None and first["offset"] is None, "cursor 模式不做大范围 count"
    assert first["latest_cursor"]
    ts, event_id = decode_event_cursor(first["latest_cursor"])
    assert event_id == harness.event_ids["on_lenovo"]  # 数据集当前末尾
    assert ts == T3

    bad = await client.get(f"{OPEN}/events", params={"cursor": "not-a-cursor"}, headers=headers)
    assert bad.status_code == 400
    assert bad.json()["detail"]["code"] == "invalid_cursor"


async def test_cursor_resume_strictly_after_bookmark(harness: Harness, client: httpx.AsyncClient):
    raw = await harness.seed_key(scopes=["catalog:read"])
    headers = make_key_scoped_headers(raw)

    # 场景 A：同微秒簇——恢复谓词在 id 上严格大于。从"小于一切 uuid"的
    # 游标恢复，应按 id 升序拿全 same_a/same_b/tie_break 三条且无重放。
    tie_break_id = "ffffffff-ffff-4fff-8fff-ffffffffffff"
    async with harness.maker() as session:
        session.add(
            DiscoveryEvent(
                id=tie_break_id,
                listing_id=harness.listing_ids["tencent_b"],
                event_type=EventType.STORE_VERSION_CHANGED,
                new_version="3.2.2",
                created_at=T_SAME,
            )
        )
        await session.commit()
    delta_a = (
        await client.get(
            f"{OPEN}/events",
            params={
                "cursor": encode_event_cursor(T_SAME, "0" * 8 + "-0000-4000-8000-000000000000"),
                "limit": 500,
            },
            headers=headers,
        )
    ).json()
    got_a = [item["id"] for item in delta_a["items"]]
    assert set(got_a[:3]) == {harness.event_ids["same_a"], harness.event_ids["same_b"], tie_break_id}
    assert got_a[2] == tie_break_id, "id 'ffff…' 必须排在同微秒簇最后（升序决胜）"
    assert got_a[:3] == sorted(got_a[:3]), "同微秒簇内必须按 id 升序"
    assert len(got_a) == 6  # 同微秒 3 条 + tombstone(T1) + later(T2) + on_lenovo(T3)

    # 场景 B：微秒严格大于——从数据集末尾（on_lenovo, T3）恢复，只拿到
    # T3+1µs 的新事件，游标事件本身不重放。
    later_id = str(uuid4())
    async with harness.maker() as session:
        session.add(
            DiscoveryEvent(
                id=later_id,
                listing_id=harness.listing_ids["tencent_b"],
                event_type=EventType.STORE_VERSION_CHANGED,
                new_version="3.3.0",
                created_at=T3 + timedelta(microseconds=1),
            )
        )
        await session.commit()
    delta_b = (
        await client.get(
            f"{OPEN}/events",
            params={"cursor": encode_event_cursor(T3, harness.event_ids["on_lenovo"]), "limit": 500},
            headers=headers,
        )
    ).json()
    assert [item["id"] for item in delta_b["items"]] == [later_id]


async def test_cursor_caught_up_keeps_latest_cursor_bookmark(harness: Harness, client: httpx.AsyncClient):
    """docs-0 回归：追平（零新事件）时 latest_cursor 仍必须给出数据集末尾
    游标——否则 §8.3 轮询配方断链、消费方退化为全量重拉。"""
    raw = await harness.seed_key(scopes=["catalog:read"])
    headers = make_key_scoped_headers(raw)

    first = (await client.get(f"{OPEN}/events", params={"limit": 500}, headers=headers)).json()
    bookmark = first["latest_cursor"]
    assert bookmark, "正常页面必须给出 latest_cursor"

    caught_up = (
        await client.get(f"{OPEN}/events", params={"cursor": bookmark, "limit": 50}, headers=headers)
    ).json()
    assert caught_up["items"] == []
    assert caught_up["next_cursor"] is None
    # 修复点：cursor 谓词不得并入记账查询，追平时 latest_cursor 不变 null。
    assert caught_up["latest_cursor"] == bookmark

    # 新事件到达后，同一轮询配方继续拿到增量且 latest_cursor 前移。
    new_id = str(uuid4())
    async with harness.maker() as session:
        session.add(
            DiscoveryEvent(
                id=new_id,
                listing_id=harness.listing_ids["tencent_b"],
                event_type=EventType.STORE_VERSION_CHANGED,
                old_version="3.3.0",
                new_version="3.4.0",
                created_at=T3 + timedelta(seconds=1),
            )
        )
        await session.commit()
    delta = (
        await client.get(f"{OPEN}/events", params={"cursor": bookmark, "limit": 50}, headers=headers)
    ).json()
    assert [item["id"] for item in delta["items"]] == [new_id]
    assert delta["latest_cursor"]
    assert delta["latest_cursor"] != bookmark


async def test_cursor_codec_microsecond_roundtrip():
    moment = datetime(2026, 10, 19, 7, 0, 0, 123456, tzinfo=timezone.utc)
    event_id = str(uuid4())
    encoded = encode_event_cursor(moment, event_id)
    assert base64.urlsafe_b64decode(encoded).startswith(b"v1:")
    ts, decoded_id = decode_event_cursor(encoded)
    assert ts == moment and decoded_id == event_id


async def test_listing_events_support_cursor(harness: Harness, client: httpx.AsyncClient):
    raw = await harness.seed_key(scopes=["catalog:read"])
    headers = make_key_scoped_headers(raw)
    listing_id = harness.listing_ids["tencent_a"]
    page = (
        await client.get(f"{OPEN}/listings/{listing_id}/events", params={"limit": 1}, headers=headers)
    ).json()
    assert page["total"] == 2
    assert page["items"][0]["id"] == harness.event_ids["later"]  # created_at 降序
    # 以较旧事件 (same_a) 合成游标恢复：只拿到它之后的 later，无重放。
    cursor = encode_event_cursor(T_SAME, harness.event_ids["same_a"])
    next_page = (
        await client.get(f"{OPEN}/listings/{listing_id}/events", params={"cursor": cursor}, headers=headers)
    ).json()
    assert [item["id"] for item in next_page["items"]] == [harness.event_ids["later"]]
    assert next_page["has_more"] is False


# ---------------------------------------------------------------------------
# ETag / 304 与限流补偿（5.5 / 4.1）
# ---------------------------------------------------------------------------


async def test_listing_detail_etag_and_rate_headers(harness: Harness, client: httpx.AsyncClient):
    harness.settings.open_api_rate_limit_per_hour = 5
    raw = await harness.seed_key(scopes=["catalog:read"], name="etag-key")
    headers = make_key_scoped_headers(raw)
    url = f"{OPEN}/listings/{harness.listing_ids['tencent_a']}"

    first = await client.get(url, headers=headers)
    assert first.status_code == 200
    etag = first.headers["ETag"]
    assert etag.startswith('"') and etag.endswith('"')
    assert first.headers["X-RateLimit-Limit"] == "5"
    assert first.headers["X-RateLimit-Remaining"] == "4"
    assert int(first.headers["X-RateLimit-Reset"]) > 0

    again = await client.get(url, headers={**headers, "If-None-Match": etag})
    assert again.status_code == 304
    assert again.headers["ETag"] == etag

    # 304 免计费：响应侧补偿扣减，计数回落到 1。
    async with harness.maker() as session:
        key_id = await session.scalar(select(ApiKey.id).where(ApiKey.name == "etag-key"))
        window = await session.get(ApiKeyRateWindow, key_id)
        assert window.request_count == 1

    refreshed = await client.get(url, headers={**headers, "If-None-Match": '"deadbeef"'})
    assert refreshed.status_code == 200


async def test_rate_limit_429_headers_envelope_and_retry_after(harness: Harness, client: httpx.AsyncClient):
    harness.settings.open_api_rate_limit_per_hour = 2
    raw = await harness.seed_key(scopes=["catalog:read"], name="quota-v2")
    headers = make_key_scoped_headers(raw)
    assert (await client.get(f"{OPEN}/meta", headers=headers)).status_code == 200
    assert (await client.get(f"{OPEN}/meta", headers=headers)).status_code == 200
    blocked = await client.get(f"{OPEN}/meta", headers=headers)
    assert blocked.status_code == 429
    assert blocked.headers["X-RateLimit-Limit"] == "2"
    assert blocked.headers["X-RateLimit-Remaining"] == "0"
    assert 1 <= int(blocked.headers["Retry-After"]) <= 3600
    assert blocked.json()["detail"]["code"] == "rate_limited"


# ---------------------------------------------------------------------------
# 证据端点（6.9）
# ---------------------------------------------------------------------------


async def test_evidence_metadata_whitelist_and_content_headers(harness: Harness, client: httpx.AsyncClient):
    raw = await harness.seed_key(scopes=["catalog:read"])
    headers = make_key_scoped_headers(raw)
    meta = await client.get(f"{OPEN}/evidence/{harness.evidence_id}", headers=headers)
    assert meta.status_code == 200
    body = meta.json()
    assert body["sha256"] == hashlib.sha256(harness.snapshot_body).hexdigest()
    assert body["size_bytes"] == len(harness.snapshot_body)
    assert body["event_id"] == harness.event_ids["later"]
    # 白名单红线：服务器路径与上游原始头永不输出。
    assert "storage_path" not in body and "response_headers" not in body
    assert body["available_until"].endswith("Z")

    content = await client.get(f"{OPEN}/evidence/{harness.evidence_id}/content", headers=headers)
    assert content.status_code == 200
    assert content.content == harness.snapshot_body
    assert content.headers["Cache-Control"] == "public, max-age=86400, immutable"
    assert content.headers["Content-Disposition"].startswith("attachment;")
    assert content.headers["Content-Security-Policy"] == "sandbox"
    assert content.headers["ETag"] == f'"{body["sha256"]}"'

    not_modified = await client.get(
        f"{OPEN}/evidence/{harness.evidence_id}", headers={**headers, "If-None-Match": content.headers["ETag"]}
    )
    assert not_modified.status_code == 304


async def test_evidence_gone_vs_not_found(harness: Harness, tmp_path, client: httpx.AsyncClient):
    raw = await harness.seed_key(scopes=["catalog:read"])
    headers = make_key_scoped_headers(raw)
    missing = await client.get(f"{OPEN}/evidence/{str(uuid4())}", headers=headers)
    assert missing.status_code == 404
    assert missing.json()["detail"]["code"] == "evidence_not_found"

    # 行在、文件被保留期清理 → 410；元数据端点仍 200。
    for path in (harness.settings.snapshot_dir / "tencent" / "2026" / "10" / "19").iterdir():
        path.unlink()
    gone = await client.get(f"{OPEN}/evidence/{harness.evidence_id}/content", headers=headers)
    assert gone.status_code == 410
    assert gone.json()["detail"]["code"] == "evidence_expired"
    still_meta = await client.get(f"{OPEN}/evidence/{harness.evidence_id}", headers=headers)
    assert still_meta.status_code == 200


async def test_subscription_url_resolving_to_private_network_rejected(
    harness: Harness, client: httpx.AsyncClient, monkeypatch
):
    """DNS 阶段复核：解析到私网地址的域名必须在创建期被拒（防 rebinding 首跳）。"""
    raw = await harness.seed_key(scopes=["catalog:webhook"], name="webhook-dns")

    async def fake_getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.1.2.3", port or 0))]

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "getaddrinfo", fake_getaddrinfo)
    # 恢复真实 ensure_safe_source_url（harness 里的离线桩只跳过 DNS）。
    from app import external_api
    from app.services.url_safety import ensure_safe_source_url as real_ensure

    monkeypatch.setattr(external_api, "ensure_safe_source_url", real_ensure)
    response = await create_subscription(
        client, raw, name="dns-private", url="http://ads.example-cdn.com/hook"
    )
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "unsafe_webhook_url"
    assert "10.1.2.3" in response.json()["detail"]["message"]


# ---------------------------------------------------------------------------
# 订阅（7）
# ---------------------------------------------------------------------------


async def create_subscription(client: httpx.AsyncClient, raw_key: str, **overrides) -> httpx.Response:
    payload = {
        "name": overrides.pop("name", "外部下载站订阅"),
        "url": overrides.pop("url", "https://hooks.example.com/radar"),
        **overrides,
    }
    return await client.post(f"{OPEN}/subscriptions", json=payload, headers=make_key_scoped_headers(raw_key))


async def test_subscription_create_list_delete_roundtrip(harness: Harness, client: httpx.AsyncClient):
    raw = await harness.seed_key(scopes=["catalog:webhook"], name="webhook-key")
    headers = make_key_scoped_headers(raw)
    created = await create_subscription(
        client, raw, event_types=["store_version_changed"], sources=["tencent"], keywords=["会议"]
    )
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["signing_secret"] and body["enabled"] is True
    # URL 脱敏：只回 scheme+host，不带路径。
    assert body["url"] == "https://hooks.example.com/***"

    listed = (await client.get(f"{OPEN}/subscriptions", headers=headers)).json()
    assert len(listed) == 1
    assert listed[0]["id"] == body["id"]
    assert listed[0]["url"] == "https://hooks.example.com/***"
    assert "signing_secret" not in listed[0], "signing_secret 只在创建响应中出现一次"

    # 落库形状：rule + channel 都归属该 Key。
    async with harness.maker() as session:
        rule = await session.get(WatchRule, body["id"])
        assert rule is not None and rule.created_by_api_key_id is not None
        assert rule.event_types == ["store_version_changed"]
        channel = await session.get(NotificationChannel, rule.channel_ids[0])
        assert channel is not None and channel.created_by_api_key_id == rule.created_by_api_key_id
        audit = await session.scalar(
            select(AuditLog).where(AuditLog.action == "subscription.created").order_by(AuditLog.created_at.desc())
        )
        assert audit is not None and audit.metadata_json.get("name") == "外部下载站订阅"

    deleted = await client.delete(f"{OPEN}/subscriptions/{body['id']}", headers=headers)
    assert deleted.status_code == 200
    async with harness.maker() as session:
        rule = await session.get(WatchRule, body["id"])
        assert rule.is_enabled is False
        channel = await session.get(NotificationChannel, rule.channel_ids[0])
        assert channel.is_enabled is False
    again = await client.delete(f"{OPEN}/subscriptions/{body['id']}", headers=headers)
    assert again.status_code == 404
    assert again.json()["detail"]["code"] == "subscription_not_found"


async def test_subscription_scope_limit_duplicates_and_ssrf(harness: Harness, client: httpx.AsyncClient):
    harness.settings.open_api_max_subscriptions_per_key = 2
    read_only = await harness.seed_key(scopes=["catalog:read"], name="read-only")
    forbidden = await create_subscription(client, read_only)
    assert forbidden.status_code == 403
    assert forbidden.json()["detail"]["code"] == "forbidden"
    # catalog:read 可以读事件流，但没有订阅管理权限。
    assert (await client.get(f"{OPEN}/events", headers=make_key_scoped_headers(read_only))).status_code == 200

    raw = await harness.seed_key(scopes=["catalog:webhook"], name="webhook-quota")
    assert (await create_subscription(client, raw, name="sub-1")).status_code == 200
    assert (await create_subscription(client, raw, name="sub-2")).status_code == 200
    limit = await create_subscription(client, raw, name="sub-3")
    assert limit.status_code == 409
    assert limit.json()["detail"]["code"] == "subscription_limit_reached"

    # 重名按工作区判定：换一个未达上限的 Key 建同名订阅仍应 409。
    second = await harness.seed_key(scopes=["catalog:webhook"], name="webhook-second")
    duplicate = await create_subscription(client, second, name="sub-1")
    assert duplicate.status_code == 409
    assert duplicate.json()["detail"]["code"] == "duplicate_name"

    for url in (
        "http://localhost/deliver",
        "http://api.localhost/deliver",
        "http://printer.local/deliver",
        "ftp://hooks.example.com/deliver",
        "http://127.0.0.1:8080/deliver",
        "http://[::1]/deliver",
        "http://169.254.169.254/latest/meta-data",
        "http://10.0.0.1/deliver",
        "http://192.168.1.10/deliver",
        "https://user:pass@hooks.example.com/deliver",
        # 组播/保留段：Python 3.12 的 is_global 对其返回 True，必须显式拦截
        # （SSDP 239.255.255.250、全节点 ff02::1、NAT64 合成环回 64:ff9b::/96、
        # IPv4-mapped 组播 ::ffff:224.0.0.1）。
        "http://224.0.0.1/deliver",
        "http://239.255.255.250/deliver",
        "http://[ff02::1]/deliver",
        "http://[64:ff9b::7f00:1]/deliver",
        "http://[::ffff:224.0.0.1]/deliver",
    ):
        response = await create_subscription(client, second, name="ssrf-" + secrets.token_hex(4), url=url)
        assert response.status_code == 400, url
        assert response.json()["detail"]["code"] == "unsafe_webhook_url", url

    unknown_source = await create_subscription(client, second, name="bad-source", sources=["microsoft"])
    assert unknown_source.status_code == 400
    assert unknown_source.json()["detail"]["code"] == "unknown_source"


async def test_subscription_delete_releases_quota(harness: Harness, client: httpx.AsyncClient):
    """软删即对归属 Key 不存在：DELETE 后额度必须释放（上限是活跃订阅数，
    不是终身创建数）。"""
    harness.settings.open_api_max_subscriptions_per_key = 2
    raw = await harness.seed_key(scopes=["catalog:webhook"], name="webhook-quota-release")
    first = await create_subscription(client, raw, name="quota-a")
    second = await create_subscription(client, raw, name="quota-b")
    assert first.status_code == 200 and second.status_code == 200
    full = await create_subscription(client, raw, name="quota-c")
    assert full.status_code == 409
    assert full.json()["detail"]["code"] == "subscription_limit_reached"

    deleted = await client.delete(f"{OPEN}/subscriptions/{first.json()['id']}", headers=make_key_scoped_headers(raw))
    assert deleted.status_code == 200

    # 软删不占额度：只差一个名额也能立刻再建。
    recreated = await create_subscription(client, raw, name="quota-c")
    assert recreated.status_code == 200, recreated.text
    listed = (await client.get(f"{OPEN}/subscriptions", headers=make_key_scoped_headers(raw))).json()
    # 软删行仍出现在列表（enabled=false 标识终态），活跃 2 条在上限内。
    assert {row["enabled"] for row in listed} == {True, False}


async def test_subscription_create_race_on_channel_unique_maps_to_409(
    harness: Harness, client: httpx.AsyncClient, monkeypatch
):
    """并发重名竞态：预检通过后、INSERT 落库前，同名 notification_channels 行
    抢先提交——UNIQUE 冲突必须转 409 duplicate_name，绝不裸 500（§7.1）。"""
    from sqlalchemy import event, text
    from sqlalchemy.orm import Session as SyncSession
    from sqlalchemy import create_engine as create_sync_engine

    raw = await harness.seed_key(scopes=["catalog:webhook"], name="webhook-race")
    async with harness.maker() as session:
        workspace_id = await session.scalar(
            select(Workspace.id).where(Workspace.slug == "open-api-v2")
        )
    sync_url = harness.settings.database_url.replace("sqlite+aiosqlite:///", "sqlite:///")
    sync_engine = create_sync_engine(sync_url)
    injected = False

    def inject_conflicting_channel(session, flush_context, instances):
        nonlocal injected
        if injected:
            return
        targets = list(instances) if instances is not None else list(session.new)
        channels = [obj for obj in targets if isinstance(obj, NotificationChannel)]
        if not channels:
            return  # 鉴权链的 last_used_at flush 等无关事务不注入
        injected = True
        with sync_engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO notification_channels (id, workspace_id, name, channel_type,"
                    " is_enabled, config_encrypted, created_at, updated_at)"
                    " VALUES (:id, :ws, :name, 'WEBHOOK', 1, 'x', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                ),
                {"id": str(uuid4()) + "-race", "ws": workspace_id, "name": channels[0].name},
            )

    event.listen(SyncSession, "before_flush", inject_conflicting_channel)
    try:
        response = await create_subscription(client, raw, name="raced-name")
    finally:
        event.remove(SyncSession, "before_flush", inject_conflicting_channel)
        sync_engine.dispose()
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "duplicate_name"


async def test_event_items_carry_evidence_id(harness: Harness, client: httpx.AsyncClient):
    raw = await harness.seed_key(scopes=["catalog:read"])
    headers = make_key_scoped_headers(raw)
    page = (
        await client.get(
            f"{OPEN}/events", params={"event_type": "store_version_changed"}, headers=headers
        )
    ).json()
    by_id = {item["id"]: item for item in page["items"]}
    # 设计 §6.8：事件 item 携带 evidence_id，取证链路从事件进入证据。
    assert by_id[harness.event_ids["later"]]["evidence_id"] == harness.evidence_id
    assert by_id[harness.event_ids["on_lenovo"]]["evidence_id"] is None
    listing_page = (
        await client.get(
            f"{OPEN}/listings/{harness.listing_ids['tencent_a']}/events", headers=headers
        )
    ).json()
    assert listing_page["items"][0]["evidence_id"] == harness.evidence_id


async def test_subscription_test_endpoint_reports_delivery_failure_offline(
    harness: Harness, client: httpx.AsyncClient
):
    raw = await harness.seed_key(scopes=["catalog:webhook"], name="webhook-test")
    created = await create_subscription(client, raw, name="probe")
    assert created.status_code == 200
    # 测试环境禁网：出站投递失败必须如实返回 failed，而不是伪装成功。
    result = await client.post(
        f"{OPEN}/subscriptions/{created.json()['id']}/test", headers=make_key_scoped_headers(raw)
    )
    assert result.status_code == 200
    assert result.json()["status"] == "failed"
    assert result.json()["error"]


async def test_subscriptions_disabled_returns_404(harness: Harness, client: httpx.AsyncClient):
    harness.settings.open_api_subscriptions_enabled = False
    raw = await harness.seed_key(scopes=["catalog:webhook"], name="webhook-disabled")
    listed = await client.get(f"{OPEN}/subscriptions", headers=make_key_scoped_headers(raw))
    assert listed.status_code == 404
    created = await create_subscription(client, raw)
    assert created.status_code == 404


async def test_internal_panel_cannot_mutate_subscription_rows(harness: Harness, client: httpx.AsyncClient):
    raw = await harness.seed_key(scopes=["catalog:webhook"], name="webhook-owned")
    created = await create_subscription(client, raw, name="owned-sub")
    assert created.status_code == 200
    async with harness.maker() as session:
        rule = await session.get(WatchRule, created.json()["id"])
        channel_id = rule.channel_ids[0]
        key_name = rule.name

    csrf = await harness.login_owner(client)
    headers = {"X-CSRF-Token": csrf}
    rule_delete = await client.delete(f"{PREFIX}/watch-rules/{created.json()['id']}", headers=headers)
    assert rule_delete.status_code == 409
    assert "外部订阅持有" in rule_delete.json()["detail"]
    rule_patch = await client.patch(
        f"{PREFIX}/watch-rules/{created.json()['id']}", json={"is_enabled": False}, headers=headers
    )
    assert rule_patch.status_code == 409
    channel_delete = await client.delete(f"{PREFIX}/channels/{channel_id}", headers=headers)
    assert channel_delete.status_code == 409
    channel_patch = await client.patch(
        f"{PREFIX}/channels/{channel_id}", json={"is_enabled": False}, headers=headers
    )
    assert channel_patch.status_code == 409
    # 内部自己的渠道不受影响。
    own = await client.post(
        f"{PREFIX}/channels",
        json={"name": "内部渠道-" + key_name, "channel_type": "webhook", "config": {"url": "https://hooks.example.com/own"}},
        headers=headers,
    )
    assert own.status_code == 200, own.text
    assert (await client.delete(f"{PREFIX}/channels/{own.json()['id']}", headers=headers)).status_code == 200


# ---------------------------------------------------------------------------
# scope 三态自洽（3.3）与内部签发面
# ---------------------------------------------------------------------------


async def test_catalog_webhook_key_can_read_manage_but_not_internal(
    harness: Harness, client: httpx.AsyncClient
):
    csrf = await harness.login_owner(client)
    created = await client.post(
        f"{PREFIX}/api-keys", json={"name": "完整订阅方", "scope": "catalog:webhook"}, headers={"X-CSRF-Token": csrf}
    )
    assert created.status_code == 200, created.text
    assert created.json()["scope"] == "catalog:webhook"
    raw = created.json()["key"]
    headers = make_key_scoped_headers(raw)

    assert (await client.get(f"{OPEN}/events", headers=headers)).status_code == 200
    assert (await create_subscription(client, raw, name="subscribed")).status_code == 200
    internal = await client.get(f"{PREFIX}/channels", headers=headers)
    assert internal.status_code == 403
    assert "开放数据接口" in internal.json()["detail"]


async def test_full_key_still_superset_and_scope_literal_rejects_unknown(
    harness: Harness, client: httpx.AsyncClient
):
    csrf = await harness.login_owner(client)
    bad = await client.post(
        f"{PREFIX}/api-keys", json={"name": "bad", "scope": "catalog:admin"}, headers={"X-CSRF-Token": csrf}
    )
    assert bad.status_code == 422
    full = await client.post(
        f"{PREFIX}/api-keys", json={"name": "full-legacy"}, headers={"X-CSRF-Token": csrf}
    )
    assert full.json()["scope"] == "full"
    assert (
        await client.get(f"{OPEN}/events", headers=make_key_scoped_headers(full.json()["key"]))
    ).status_code == 200


async def test_enable_endpoint_reactivates_revoked_key(harness: Harness, client: httpx.AsyncClient):
    csrf = await harness.login_owner(client)
    created = await client.post(
        f"{PREFIX}/api-keys", json={"name": "toggle-me", "scope": "catalog:read"}, headers={"X-CSRF-Token": csrf}
    )
    key_id, raw = created.json()["id"], created.json()["key"]
    headers = make_key_scoped_headers(raw)
    assert (await client.delete(f"{PREFIX}/api-keys/{key_id}", headers={"X-CSRF-Token": csrf})).status_code == 200
    assert (await client.get(f"{OPEN}/meta", headers=headers)).status_code == 401
    enabled = await client.post(f"{PREFIX}/api-keys/{key_id}/enable", headers={"X-CSRF-Token": csrf})
    assert enabled.status_code == 200 and enabled.json() == {"status": "enabled"}
    assert (await client.get(f"{OPEN}/meta", headers=headers)).status_code == 200
    async with harness.maker() as session:
        audit = await session.scalar(
            select(AuditLog).where(AuditLog.action == "api_key.enabled").order_by(AuditLog.created_at.desc())
        )
        assert audit is not None


# ---------------------------------------------------------------------------
# OpenAPI schema 裁剪与 /docs（8 / 6.0）
# ---------------------------------------------------------------------------


async def test_openapi_schema_trimmed_to_open_surface(client: httpx.AsyncClient):
    schema = (await client.get("/openapi.json")).json()
    paths = set(schema["paths"])
    assert paths, "schema 不得为空"
    assert any(path.startswith("/api/v1/open") for path in paths)
    assert "/api/v1/ping" in paths
    assert all(path.startswith(("/api/v1/open", "/api/v1/ping")) for path in paths), sorted(paths)
    assert "/api/v1/api-keys" not in paths and "/channels" not in paths and "/crawl/tencent" not in paths
    assert schema["components"]["securitySchemes"]["APIKeyHeader"]["type"] == "apiKey"


async def test_docs_page_served_from_vendored_assets(client: httpx.AsyncClient):
    response = await client.get("/docs")
    assert response.status_code == 200
    assert "/static/vendor/swagger-ui/swagger-ui-bundle.js" in response.text
    from bs4 import BeautifulSoup
    scripts=BeautifulSoup(response.text,"html.parser").find_all("script")
    assert scripts and all(script.get("src") for script in scripts), "No inline script may bypass script-src self"
    assert '/static/swagger-init.js' in response.text
    initializer=await client.get('/static/swagger-init.js')
    assert initializer.status_code==200 and 'SwaggerUIBundle' in initializer.text
    assert "unpkg.com" not in response.text and "cdn" not in response.text.lower()
    asset = await client.get("/static/vendor/swagger-ui/swagger-ui-bundle.js")
    assert asset.status_code == 200
