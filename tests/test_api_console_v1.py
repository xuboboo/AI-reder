"""开放 API 管控面板回归（api_request_logs + /api-keys/usage + /api-request-logs）。

真实 router + 真实鉴权链 + external_api.setup_external_api 完整装配 + 临时
SQLite；不导入 app.main、不读 .env、不触网。签名密钥与口令均在导入期随机
生成：测试只关心契约本身，绝不落真实凭据。

覆盖：open 面 200/401 请求落访问日志（keyed 行 + 匿名行）、ping 豁免不落库、
usage 端点的小时窗口 / 24h 调用 / 活跃订阅计数（停用订阅不计）、日志端点的
key / anonymous / status_class 过滤与分页、OWNER 之外 403、未登录 401、
maintenance 按保留期清理 api_request_logs。
"""
from __future__ import annotations

import secrets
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
from app.models import (
    ApiKey,
    ApiKeyRateWindow,
    ApiRequestLog,
    Base,
    User,
    UserRole,
    WatchRule,
    Workspace,
)

PREFIX = "/api/v1"
OPEN = f"{PREFIX}/open"
OWNER_EMAIL = "owner@example.com"
VIEWER_EMAIL = "viewer@example.com"
OWNER_PASSWORD = secrets.token_urlsafe(18) + "-Aa1!"
VIEWER_PASSWORD = secrets.token_urlsafe(18) + "-Bb2!"
SIGNING_KEY = "test-console-" + secrets.token_urlsafe(32)
FIELD_KEY = secrets.token_urlsafe(24) + secrets.token_urlsafe(24)


def _forbid_external_io(*_args, **_kwargs):
    raise AssertionError("管控面板回归测试禁止访问真实数据库、采集器、外网或 NATS")


async def _forbid_external_async_io(*_args, **_kwargs):
    _forbid_external_io()


@dataclass
class Harness:
    application: FastAPI
    api: ModuleType
    maintenance: ModuleType
    maker: async_sessionmaker[AsyncSession]
    settings: Settings
    workspace_id: str

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.application, client=("203.0.113.9", 54321)),
            base_url="https://api-console.test",
        )

    async def seed_key(self, *, scopes: list[str] | None, name: str = "console-key") -> tuple[str, str]:
        """签发一把测试 Key，返回 (明文, key_id)。"""
        raw = "psr_" + secrets.token_urlsafe(36)
        key_id = str(uuid4())
        async with self.maker() as session:
            session.add(
                ApiKey(
                    id=key_id,
                    workspace_id=self.workspace_id,
                    name=name,
                    prefix=raw[:12],
                    key_hash=security.hash_api_key(raw),
                    is_active=True,
                    scopes=scopes,
                )
            )
            await session.commit()
        return raw, key_id

    async def login(self, client: httpx.AsyncClient, email: str, password: str) -> str:
        response = await client.post(f"{PREFIX}/auth/login", json={"email": email, "password": password})
        assert response.status_code == 200, response.text
        return response.json()["csrf_token"]


@pytest.fixture()
async def harness(tmp_path, monkeypatch) -> AsyncIterator[Harness]:
    settings = Settings.model_construct(
        environment="test",
        app_secret_key=SIGNING_KEY,
        field_encryption_key=FIELD_KEY,
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'api-console.sqlite3').as_posix()}",
        snapshot_dir=tmp_path / "snapshots",
        import_dir=tmp_path / "imports",
        artifact_dir=tmp_path / "artifacts",
        report_dir=tmp_path / "reports",
        access_token_minutes=60,
        open_api_rate_limit_per_hour=50,
        open_api_max_subscriptions_per_key=2,
        open_api_log_retention_days=30,
        bootstrap_workspace_slug="api-console",
        notifications_enabled=False,
    )
    monkeypatch.setattr(Settings, "model_config", {**Settings.model_config, "env_file": None})

    def isolated_sources(_cls, _settings_cls, **_sources):
        return (lambda: settings.model_dump(),)

    monkeypatch.setattr(Settings, "settings_customise_sources", classmethod(isolated_sources))
    config.get_settings.cache_clear()
    engine = create_async_engine(settings.database_url)

    @event.listens_for(engine.sync_engine, "connect")
    def enable_foreign_keys(connection, _record):
        cursor = connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    application = FastAPI(docs_url=None, redoc_url=None)
    try:
        from app import api, db, external_api, messaging, open_api
        from app.services import collector_runner
        from app.workers import maintenance

        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

        monkeypatch.setattr(db, "SessionLocal", maker)
        monkeypatch.setattr(maintenance, "SessionLocal", maker)
        monkeypatch.setattr(maintenance, "get_settings", lambda: settings)
        monkeypatch.setattr(collector_runner, "SessionLocal", _forbid_external_io)
        monkeypatch.setattr(api, "run_collector", _forbid_external_async_io)
        monkeypatch.setattr(api, "make_lease_owner", _forbid_external_io)
        monkeypatch.setattr(messaging, "connect_nats", _forbid_external_async_io)
        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _forbid_external_async_io)
        monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _forbid_external_io)

        async def request_session():
            async with maker() as session:
                yield session

        application.include_router(api.router)
        application.include_router(open_api.router)
        external_api.setup_external_api(application, settings)
        application.dependency_overrides[db.get_session] = request_session
        application.dependency_overrides[config.get_settings] = lambda: settings

        workspace_id, owner_id, viewer_id = str(uuid4()), str(uuid4()), str(uuid4())
        async with maker() as session:
            session.add(
                Workspace(id=workspace_id, name="Console workspace", slug="api-console", is_active=True)
            )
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
                User(
                    id=viewer_id,
                    workspace_id=workspace_id,
                    email=VIEWER_EMAIL,
                    display_name="viewer",
                    password_hash=security.hash_password(VIEWER_PASSWORD),
                    role=UserRole.VIEWER,
                    is_active=True,
                    token_version=0,
                )
            )
            await session.commit()

        harness = Harness(
            application=application,
            api=api,
            maintenance=maintenance,
            maker=maker,
            settings=settings,
            workspace_id=workspace_id,
        )
        yield harness
    finally:
        await engine.dispose()


async def _all_log_rows(harness: Harness) -> list[ApiRequestLog]:
    async with harness.maker() as session:
        return list((await session.execute(select(ApiRequestLog))).scalars().all())


@pytest.mark.asyncio
async def test_keyed_and_anonymous_requests_are_logged(harness: Harness) -> None:
    raw, key_id = await harness.seed_key(scopes=["catalog:read"])
    async with harness.client() as client:
        keyed = await client.get(f"{OPEN}/meta", headers={"X-API-Key": raw})
        assert keyed.status_code == 200
        anonymous = await client.get(f"{OPEN}/listings?limit=1")
        assert anonymous.status_code == 401

    rows = await _all_log_rows(harness)
    keyed_rows = [row for row in rows if row.api_key_id is not None]
    anon_rows = [row for row in rows if row.api_key_id is None]
    assert len(keyed_rows) == 1 and len(anon_rows) == 1
    keyed_row, anon_row = keyed_rows[0], anon_rows[0]
    assert keyed_row.api_key_id == key_id
    assert keyed_row.status_code == 200
    assert keyed_row.method == "GET"
    assert keyed_row.path == f"{OPEN}/meta"
    assert keyed_row.client_ip == "203.0.113.9"
    assert anon_row.status_code == 401
    assert anon_row.path == f"{OPEN}/listings"


@pytest.mark.asyncio
async def test_ping_is_exempt_from_access_log(harness: Harness) -> None:
    async with harness.client() as client:
        response = await client.get(f"{PREFIX}/ping")
        assert response.status_code == 200
    assert await _all_log_rows(harness) == []


@pytest.mark.asyncio
async def test_usage_endpoint_counts_window_logs_and_active_subscriptions(harness: Harness) -> None:
    raw, key_id = await harness.seed_key(scopes=["catalog:read"])
    async with harness.client() as client:
        assert (await client.get(f"{OPEN}/meta", headers={"X-API-Key": raw})).status_code == 200

    async with harness.maker() as session:
        session.add(
            WatchRule(
                id=str(uuid4()),
                workspace_id=harness.workspace_id,
                name="active-sub",
                event_types=["store_version_changed"],
                is_enabled=True,
                created_by_api_key_id=key_id,
            )
        )
        session.add(
            WatchRule(
                id=str(uuid4()),
                workspace_id=harness.workspace_id,
                name="disabled-sub",
                event_types=["store_version_changed"],
                is_enabled=False,
                created_by_api_key_id=key_id,
            )
        )
        await session.commit()

    async with harness.client() as client:
        csrf = await harness.login(client, OWNER_EMAIL, OWNER_PASSWORD)
        response = await client.get(
            f"{PREFIX}/api-keys/usage", headers={"X-CSRF-Token": csrf}
        )
        assert response.status_code == 200, response.text
        rows = response.json()
    assert len(rows) == 1
    row = rows[0]
    assert row["prefix"] == raw[:12]
    # keyed /open/meta 请求本身：窗口计数 +1，访问日志 +1。
    assert row["requests_this_hour"] == 1
    assert row["requests_24h"] == 1
    assert row["rate_limit_per_hour"] == harness.settings.open_api_rate_limit_per_hour
    # 停用的订阅不计入活跃配额。
    assert row["active_subscriptions"] == 1
    assert row["subscription_limit"] == harness.settings.open_api_max_subscriptions_per_key


@pytest.mark.asyncio
async def test_usage_endpoint_reports_zero_window_for_stale_row(harness: Harness) -> None:
    raw, key_id = await harness.seed_key(scopes=["catalog:read"])
    stale = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) - timedelta(hours=2)
    async with harness.maker() as session:
        session.add(
            ApiKeyRateWindow(
                api_key_id=key_id, window_started_at=stale, request_count=999
            )
        )
        await session.commit()
    async with harness.client() as client:
        csrf = await harness.login(client, OWNER_EMAIL, OWNER_PASSWORD)
        response = await client.get(f"{PREFIX}/api-keys/usage", headers={"X-CSRF-Token": csrf})
        assert response.status_code == 200
        rows = response.json()
    assert rows[0]["requests_this_hour"] == 0
    assert rows[0]["requests_24h"] == 0


@pytest.mark.asyncio
async def test_logs_endpoint_filters_pagination_and_guards(harness: Harness) -> None:
    raw, key_id = await harness.seed_key(scopes=["catalog:read"])
    async with harness.client() as client:
        assert (await client.get(f"{OPEN}/meta", headers={"X-API-Key": raw})).status_code == 200
        assert (await client.get(f"{OPEN}/listings?limit=1")).status_code == 401

        csrf = await harness.login(client, OWNER_EMAIL, OWNER_PASSWORD)
        headers = {"X-CSRF-Token": csrf}

        page = (await client.get(f"{PREFIX}/api-request-logs", headers=headers)).json()
        assert page["total"] == 2 and len(page["items"]) == 2

        only_4xx = (await client.get(f"{PREFIX}/api-request-logs?status_class=4xx", headers=headers)).json()
        assert only_4xx["total"] == 1 and only_4xx["items"][0]["status_code"] == 401

        anon = (await client.get(f"{PREFIX}/api-request-logs?api_key_id=anonymous", headers=headers)).json()
        assert anon["total"] == 1 and anon["items"][0]["api_key_id"] is None

        keyed = (await client.get(f"{PREFIX}/api-request-logs?api_key_id={key_id}", headers=headers)).json()
        assert keyed["total"] == 1 and keyed["items"][0]["key_name"] == "console-key"
        assert keyed["items"][0]["key_prefix"] == raw[:12]

        first = (await client.get(f"{PREFIX}/api-request-logs?limit=1", headers=headers)).json()
        assert len(first["items"]) == 1 and first["total"] == 2
        shifted = (
            await client.get(f"{PREFIX}/api-request-logs?limit=1&offset=1", headers=headers)
        ).json()
        assert len(shifted["items"]) == 1 and shifted["items"][0]["id"] != first["items"][0]["id"]

        # 未登录（全新 cookie jar）→ 401。
        async with harness.client() as fresh:
            assert (await fresh.get(f"{PREFIX}/api-request-logs")).status_code == 401

    # Viewer 无管理权限。
    async with harness.client() as client:
        viewer_csrf = await harness.login(client, VIEWER_EMAIL, VIEWER_PASSWORD)
        denied = await client.get(
            f"{PREFIX}/api-request-logs", headers={"X-CSRF-Token": viewer_csrf}
        )
        assert denied.status_code == 403
        denied_usage = await client.get(f"{PREFIX}/api-keys/usage", headers={"X-CSRF-Token": viewer_csrf})
        assert denied_usage.status_code == 403


@pytest.mark.asyncio
async def test_maintenance_prunes_api_request_logs_by_retention(harness: Harness) -> None:
    now = datetime.now(timezone.utc)
    key_id = str(uuid4())
    async with harness.maker() as session:
        session.add(
            ApiKey(
                id=key_id,
                workspace_id=harness.workspace_id,
                name="prune-key",
                prefix="psr_prunetst",
                key_hash="stale-hash",
                is_active=True,
                scopes=["catalog:read"],
            )
        )
        session.add(
            ApiRequestLog(
                api_key_id=key_id,
                method="GET",
                path=f"{OPEN}/meta",
                status_code=200,
                duration_ms=5,
                created_at=now - timedelta(days=45),
            )
        )
        fresh = ApiRequestLog(
            api_key_id=key_id,
            method="GET",
            path=f"{OPEN}/meta",
            status_code=200,
            duration_ms=5,
        )
        session.add(fresh)
        await session.commit()
        fresh_id = fresh.id

    result = await harness.maintenance.cleanup_history()
    assert result["api_request_logs"] == 1
    rows = await _all_log_rows(harness)
    assert [row.id for row in rows] == [fresh_id]


async def seed_console_logs(harness, key_id, *, age_days=0, count=1, status=200, duration=5):
    async with harness.maker() as session:
        rows=[ApiRequestLog(api_key_id=key_id, method="GET", path=f"{OPEN}/meta",
               status_code=status, duration_ms=duration, request_id=f"request-{uuid4().hex}",
               created_at=datetime.now(timezone.utc)-timedelta(days=age_days)) for _ in range(count)]
        session.add_all(rows)
        await session.commit()
        return [row.id for row in rows]


@pytest.mark.asyncio
async def test_manual_cleanup_filters_is_bounded_scoped_and_audited(harness, monkeypatch):
    from app import api_governance
    from app.models import AuditLog
    monkeypatch.setattr(api_governance, "LOG_CLEANUP_BATCH", 2)
    raw, key_id = await harness.seed_key(scopes=["catalog:read"])
    async with harness.maker() as session:
        other = Workspace(name="Other", slug="manual-clean-other")
        session.add(other)
        await session.flush()
        foreign_key = ApiKey(workspace_id=other.id, name="other", prefix="other", key_hash=uuid4().hex)
        session.add(foreign_key)
        await session.commit()
        foreign_id = foreign_key.id
    old = await seed_console_logs(harness, key_id, status=429, count=3)
    keep = await seed_console_logs(harness, key_id, status=200)
    foreign = await seed_console_logs(harness, foreign_id, status=429)
    anonymous = await seed_console_logs(harness, None, status=429)
    async with harness.client() as client:
        assert (await client.get(f"{OPEN}/meta", headers={"X-API-Key": raw})).status_code == 200
        csrf = await harness.login(client, OWNER_EMAIL, OWNER_PASSWORD)
        headers = {"X-CSRF-Token": csrf}
        quota_before = (await client.get(f"{PREFIX}/api-keys/usage")).json()[0]["requests_this_hour"]
        filters = {"api_key_id": key_id, "status_code": 429}
        list_page = (await client.get(f"{PREFIX}/api-request-logs", params=filters)).json()
        preview = (await client.post(f"{PREFIX}/api-governance/logs/manual-cleanup", headers=headers, json=filters)).json()
        assert list_page["total"] == preview["matched"] == 3
        newer = await seed_console_logs(harness, key_id, status=429)
        result = await client.post(f"{PREFIX}/api-governance/logs/manual-cleanup", headers=headers,
                                   json={**filters, "snapshot_at": preview["snapshot_at"], "dry_run": False})
        assert result.status_code == 200, result.text
        assert result.json()["deleted"] == 2 and result.json()["remaining"] == 1
        ids = {row.id for row in await _all_log_rows(harness)}
        assert len(set(old) & ids) == 1
        assert set(keep + foreign + anonymous + newer) <= ids
        next_batch = await client.post(f"{PREFIX}/api-governance/logs/manual-cleanup", headers=headers,
                                       json={**filters, "snapshot_at": preview["snapshot_at"], "dry_run": False, "max_rows": 1})
        assert next_batch.json()["deleted"] == 1 and next_batch.json()["remaining"] == 0
        assert newer[0] in {row.id for row in await _all_log_rows(harness)}
        assert (await client.post(f"{PREFIX}/api-governance/logs/manual-cleanup", headers=headers,
                                  json={"dry_run": False})).status_code == 422
        anon_preview = (await client.post(f"{PREFIX}/api-governance/logs/manual-cleanup", headers=headers,
                                          json={"api_key_id": "anonymous"})).json()
        assert anon_preview["matched"] == 1 and anon_preview["includes_anonymous"]
        anon_result = await client.post(f"{PREFIX}/api-governance/logs/manual-cleanup", headers=headers,
                                        json={"api_key_id": "anonymous", "snapshot_at": anon_preview["snapshot_at"], "dry_run": False})
        assert anon_result.json()["deleted"] == 1
        single_preview = (await client.post(f"{PREFIX}/api-governance/logs/manual-cleanup", headers=headers,
                                            json={"log_id": keep[0]})).json()
        single = await client.post(f"{PREFIX}/api-governance/logs/manual-cleanup", headers=headers,
                                   json={"log_id": keep[0], "snapshot_at": single_preview["snapshot_at"], "dry_run": False})
        assert single.json()["deleted"] == 1
        assert (await client.get(f"{PREFIX}/api-keys/usage")).json()[0]["requests_this_hour"] == quota_before
    async with harness.maker() as session:
        audits = (await session.scalars(select(AuditLog).where(AuditLog.action == "api_logs.manual_cleaned"))).all()
        assert sorted(a.metadata_json["deleted"] for a in audits) == [1, 1, 1, 2]
        assert not (await session.get(ApiRequestLog, anonymous[0]))
        assert await session.get(ApiRequestLog, foreign[0])


@pytest.mark.asyncio
async def test_manual_cleanup_checks_role_csrf_and_anonymous_permission(harness):
    async with harness.client() as client:
        csrf = await harness.login(client, VIEWER_EMAIL, VIEWER_PASSWORD)
        assert (await client.post(f"{PREFIX}/api-governance/logs/manual-cleanup", headers={"X-CSRF-Token": csrf}, json={})).status_code == 403
        csrf = await harness.login(client, OWNER_EMAIL, OWNER_PASSWORD)
        assert (await client.post(f"{PREFIX}/api-governance/logs/manual-cleanup", json={})).status_code == 403
        harness.settings.bootstrap_workspace_slug = "another-workspace"
        assert (await client.post(f"{PREFIX}/api-governance/logs/manual-cleanup", headers={"X-CSRF-Token": csrf}, json={"api_key_id":"anonymous"})).status_code == 403


@pytest.mark.asyncio
async def test_governance_policy_cleanup_is_scoped_and_preserves_quota(harness):
    from app.models import AuditLog
    raw, key_id=await harness.seed_key(scopes=["catalog:read"])
    async with harness.maker() as session:
        other=Workspace(name="Other",slug="other")
        session.add(other); await session.flush()
        other_key=ApiKey(workspace_id=other.id,name="other",prefix="other",key_hash=uuid4().hex)
        session.add(other_key);await session.commit();other_id=other_key.id
    await seed_console_logs(harness,key_id,age_days=15,count=2)
    keep=await seed_console_logs(harness,key_id,age_days=1)
    foreign=await seed_console_logs(harness,other_id,age_days=40)
    anonymous=await seed_console_logs(harness,None,age_days=40)
    async with harness.client() as client:
        await client.get(f"{OPEN}/meta",headers={"X-API-Key":raw})
        await harness.login(client,OWNER_EMAIL,OWNER_PASSWORD)
        saved=await client.put(f"{PREFIX}/api-governance/log-policy",json={"retention_days":7},headers={"X-CSRF-Token":security.generate_csrf_token()})
        # A forged token must fail without a write.
        assert saved.status_code==403
        csrf=await harness.login(client,OWNER_EMAIL,OWNER_PASSWORD)
        headers={"X-CSRF-Token":csrf}
        assert (await client.put(f"{PREFIX}/api-governance/log-policy",json={"retention_days":7},headers=headers)).status_code==200
        overview=(await client.get(f"{PREFIX}/api-governance/overview")).json()
        assert overview["retention_days"]==7 and overview["cleanup_eligible"]==2
        preview=(await client.post(f"{PREFIX}/api-governance/log-cleanup",json={"older_than_days":7},headers=headers)).json()
        assert preview["matched"]==2 and preview["deleted"]==0
        result=(await client.post(f"{PREFIX}/api-governance/log-cleanup",json={"older_than_days":7,"cutoff":preview["cutoff"],"dry_run":False},headers=headers)).json()
        assert result["deleted"]==2 and result["remaining"]==0
        usage=(await client.get(f"{PREFIX}/api-keys/usage")).json()[0]
        assert usage["requests_this_hour"]==1
    ids={row.id for row in await _all_log_rows(harness)}
    assert set(keep+foreign+anonymous)<=ids
    async with harness.maker() as session:
        audits=(await session.scalars(select(AuditLog))).all()
        assert any(a.action=="api_logs.cleaned" and a.metadata_json["deleted"]==2 for a in audits)
        assert raw not in str([a.metadata_json for a in audits])


@pytest.mark.asyncio
async def test_maintenance_respects_workspace_policy_and_anonymous_default(harness):
    _,key_id=await harness.seed_key(scopes=["catalog:read"])
    old=await seed_console_logs(harness,key_id,age_days=15)
    keep=await seed_console_logs(harness,key_id,age_days=1)
    anon_keep=await seed_console_logs(harness,None,age_days=15)
    await seed_console_logs(harness,None,age_days=40)
    async with harness.maker() as session:
        workspace=await session.get(Workspace,harness.workspace_id)
        workspace.api_log_retention_days=7;await session.commit()
    result=await harness.maintenance.cleanup_history()
    assert result["api_request_logs"]==2
    assert {r.id for r in await _all_log_rows(harness)}==set(keep+anon_keep)
    assert not set(old)&{r.id for r in await _all_log_rows(harness)}


@pytest.mark.asyncio
async def test_cleanup_is_bounded_and_rejects_future_cutoff(harness,monkeypatch):
    from app import api_governance
    from app.services.api_log_cleanup import prune_api_logs
    _,key_id=await harness.seed_key(scopes=["catalog:read"])
    await seed_console_logs(harness,key_id,age_days=40,count=4)
    async with harness.maker() as session:
        assert await prune_api_logs(session,datetime.now(timezone.utc)-timedelta(days=30),workspace_id=harness.workspace_id,batch_size=2)==2
        await session.commit()
    async with harness.client() as client:
        csrf=await harness.login(client,OWNER_EMAIL,OWNER_PASSWORD)
        response=await client.post(f"{PREFIX}/api-governance/log-cleanup",headers={"X-CSRF-Token":csrf},json={"older_than_days":30,"dry_run":False,"cutoff":datetime.now(timezone.utc).isoformat()})
        assert response.status_code==422
    assert len(await _all_log_rows(harness))==2


@pytest.mark.asyncio
async def test_edit_key_override_enforced_and_rotation_preserves_identity(harness):
    from app.models import AuditLog
    raw,key_id=await harness.seed_key(scopes=["catalog:read"])
    async with harness.client() as client:
        csrf=await harness.login(client,OWNER_EMAIL,OWNER_PASSWORD);headers={"X-CSRF-Token":csrf}
        edited=await client.patch(f"{PREFIX}/api-keys/{key_id}",headers=headers,json={"name":"  partner  ","description":"Owner: Alice","rate_limit_per_hour":2,"expires_in_days":30})
        assert edited.status_code==200,edited.text
        assert edited.json()["name"]=="partner"
        assert (await client.get(f"{OPEN}/meta",headers={"X-API-Key":raw})).status_code==200
        rotated=await client.post(f"{PREFIX}/api-keys/{key_id}/rotate",headers=headers)
        assert rotated.status_code==200,rotated.text
        assert rotated.headers["Cache-Control"]=="no-store"
        new=rotated.json()["key"];assert new!=raw and rotated.json()["id"]==key_id
        assert (await client.get(f"{OPEN}/meta",headers={"X-API-Key":raw})).status_code==401
        assert (await client.get(f"{OPEN}/meta",headers={"X-API-Key":new})).status_code==200
        blocked=await client.get(f"{OPEN}/meta",headers={"X-API-Key":new})
        assert blocked.status_code==429 and int(blocked.headers["Retry-After"])>0
        usage=(await client.get(f"{PREFIX}/api-keys/usage")).json()[0]
        assert usage["rate_limit_per_hour"]==2 and usage["rate_limit_override"]==2 and usage["rotated_at"]
        assert (await client.patch(f"{PREFIX}/api-keys/{key_id}",headers=headers,json={"rate_limit_per_hour":None})).status_code==200
        assert (await client.get(f"{OPEN}/meta",headers={"X-API-Key":new})).status_code==200
        keys=(await client.get(f"{PREFIX}/api-keys")).text
        assert raw not in keys and new not in keys and "key_hash" not in keys
    async with harness.maker() as session:
        metadata=str([a.metadata_json for a in (await session.scalars(select(AuditLog))).all()])
        assert raw not in metadata and new not in metadata


@pytest.mark.asyncio
async def test_expired_key_cannot_enable_or_rotate_until_renewed(harness):
    _,key_id=await harness.seed_key(scopes=["catalog:read"])
    async with harness.maker() as session:
        key=await session.get(ApiKey,key_id);key.expires_at=datetime.now(timezone.utc)-timedelta(days=1);key.is_active=False;await session.commit()
    async with harness.client() as client:
        csrf=await harness.login(client,OWNER_EMAIL,OWNER_PASSWORD);headers={"X-CSRF-Token":csrf}
        for suffix in ["enable","rotate"]:
            assert (await client.post(f"{PREFIX}/api-keys/{key_id}/{suffix}",headers=headers)).status_code==409
        assert (await client.patch(f"{PREFIX}/api-keys/{key_id}",headers=headers,json={"expires_in_days":30})).status_code==200
        assert (await client.post(f"{PREFIX}/api-keys/{key_id}/enable",headers=headers)).status_code==200


@pytest.mark.asyncio
async def test_log_filter_stats_request_id_export_and_csv_safety(harness):
    raw,key_id=await harness.seed_key(scopes=["catalog:read"],name="\t=HYPERLINK(test)")
    await seed_console_logs(harness,key_id,age_days=2,status=500)
    await seed_console_logs(harness,key_id,status=429,duration=1500)
    async with harness.client() as client:
        response=await client.get(f"{OPEN}/meta?api_key=DO_NOT_LOG",headers={"X-API-Key":raw,"X-Request-ID":"untrusted-secret"})
        assert response.status_code==200
        request_id=response.headers["X-Request-ID"]
        assert request_id!="untrusted-secret"
        await harness.login(client,OWNER_EMAIL,OWNER_PASSWORD)
        overview=(await client.get(f"{PREFIX}/api-governance/overview")).json()
        assert overview["requests_24h"]==2 and overview["errors_24h"]==1
        assert overview["rate_limited_24h"]==1 and overview["slow_requests_24h"]==1
        page=(await client.get(f"{PREFIX}/api-request-logs",params={"request_id":request_id})).json()
        assert page["total"]==1 and page["items"][0]["request_id"]==request_id
        page=(await client.get(f"{PREFIX}/api-request-logs",params={"status_code":429,"min_duration_ms":1000})).json()
        assert page["total"]==1
        assert all("DO_NOT_LOG" not in row.path for row in await _all_log_rows(harness))
        export=await client.get(f"{PREFIX}/api-governance/log-export",params={"status_code":429,"min_duration_ms":1000})
        assert export.status_code==200,export.text
        assert export.headers["X-Export-Total"]=="1" and "'\t=HYPERLINK" in export.text
        assert export.headers["Cache-Control"]=="no-store"
        assert (await client.get(f"{PREFIX}/api-governance/log-export?limit=501")).status_code==422
        assert (await client.get(f"{PREFIX}/api-request-logs",params={"since":"2026-10-26T00:00:00Z","until":"2026-10-25T00:00:00Z"})).status_code==422


@pytest.mark.asyncio
@pytest.mark.parametrize("path,method,payload",[
    ("/api-governance/overview","GET",None),
    ("/api-governance/log-policy","PUT",{"retention_days":7}),
    ("/api-governance/log-cleanup","POST",{"older_than_days":30,"dry_run":False}),
    ("/api-governance/log-export","GET",None),
    ("/api-keys/{id}","PATCH",{"name":"changed"}),
    ("/api-keys/{id}/rotate","POST",None),
])
async def test_governance_viewer_and_anonymous_denied(harness,path,method,payload):
    _,key_id=await harness.seed_key(scopes=["catalog:read"])
    path=path.replace("{id}",key_id)
    kwargs={"json":payload} if payload is not None else {}
    async with harness.client() as client:
        assert (await client.request(method,f"{PREFIX}{path}",**kwargs)).status_code==401
        csrf=await harness.login(client,VIEWER_EMAIL,VIEWER_PASSWORD)
        assert (await client.request(method,f"{PREFIX}{path}",headers={"X-CSRF-Token":csrf},**kwargs)).status_code==403


@pytest.mark.asyncio
@pytest.mark.parametrize("payload",[{"name":" "},{"name":None},{"scope":None},{"rate_limit_per_hour":0},{"expires_in_days":0},{"unknown":True}])
async def test_key_edit_rejects_invalid_configuration(harness,payload):
    _,key_id=await harness.seed_key(scopes=["catalog:read"])
    async with harness.client() as client:
        csrf=await harness.login(client,OWNER_EMAIL,OWNER_PASSWORD)
        response=await client.patch(f"{PREFIX}/api-keys/{key_id}",json=payload,headers={"X-CSRF-Token":csrf})
        assert response.status_code==422,response.text


@pytest.mark.asyncio
async def test_key_edit_and_rotation_do_not_cross_workspace(harness):
    async with harness.maker() as session:
        workspace=Workspace(name="Other",slug="foreign");session.add(workspace);await session.flush()
        key=ApiKey(workspace_id=workspace.id,name="private",prefix="private",key_hash=uuid4().hex)
        session.add(key);await session.commit();key_id=key.id
    async with harness.client() as client:
        csrf=await harness.login(client,OWNER_EMAIL,OWNER_PASSWORD);headers={"X-CSRF-Token":csrf}
        assert (await client.patch(f"{PREFIX}/api-keys/{key_id}",json={"name":"bad"},headers=headers)).status_code==404
        assert (await client.post(f"{PREFIX}/api-keys/{key_id}/rotate",headers=headers)).status_code==404


@pytest.mark.asyncio
async def test_scope_downgrade_requires_stopping_subscriptions(harness):
    _,key_id=await harness.seed_key(scopes=["full"])
    async with harness.maker() as session:
        session.add(WatchRule(workspace_id=harness.workspace_id,name="existing",event_types=["store_version_changed"],is_enabled=True,created_by_api_key_id=key_id))
        await session.commit()
    async with harness.client() as client:
        csrf=await harness.login(client,OWNER_EMAIL,OWNER_PASSWORD)
        response=await client.patch(f"{PREFIX}/api-keys/{key_id}",json={"scope":"catalog:read"},headers={"X-CSRF-Token":csrf})
        assert response.status_code==409


@pytest.mark.asyncio
async def test_legacy_key_scopes_can_be_edited(harness):
    _,key_id=await harness.seed_key(scopes=None)
    async with harness.client() as client:
        csrf=await harness.login(client,OWNER_EMAIL,OWNER_PASSWORD)
        response=await client.patch(f"{PREFIX}/api-keys/{key_id}",json={"description":"legacy key"},headers={"X-CSRF-Token":csrf})
        assert response.status_code==200 and response.json()["scopes"]==["full"]


@pytest.mark.asyncio
@pytest.mark.parametrize("days",[0,-1,3651,"invalid"])
async def test_log_policy_rejects_invalid_retention(harness,days):
    async with harness.client() as client:
        csrf=await harness.login(client,OWNER_EMAIL,OWNER_PASSWORD)
        response=await client.put(f"{PREFIX}/api-governance/log-policy",json={"retention_days":days},headers={"X-CSRF-Token":csrf})
        assert response.status_code==422


@pytest.mark.asyncio
async def test_longer_workspace_retention_is_not_overridden_by_global_cleanup(harness):
    _,key_id=await harness.seed_key(scopes=["catalog:read"])
    keep=await seed_console_logs(harness,key_id,age_days=45)
    await seed_console_logs(harness,None,age_days=45)
    async with harness.maker() as session:
        workspace=await session.get(Workspace,harness.workspace_id)
        workspace.api_log_retention_days=90;await session.commit()
    result=await harness.maintenance.cleanup_history()
    assert result["api_request_logs"]==1
    assert [r.id for r in await _all_log_rows(harness)]==keep


@pytest.mark.asyncio
@pytest.mark.parametrize("mode",["tenant_owner","bootstrap_admin"])
async def test_audit20_anonymous_logs_restricted_to_deployment_owner(harness,mode):
    async with harness.client() as client:
        await client.get(f"{OPEN}/meta")
        await harness.login(client,OWNER_EMAIL,OWNER_PASSWORD)
        async with harness.maker() as session:
            if mode=="tenant_owner":
                workspace=await session.get(Workspace,harness.workspace_id);workspace.slug="tenant"
            else:
                user=await session.scalar(select(User).where(User.email==OWNER_EMAIL));user.role=UserRole.ADMIN
            await session.commit()
        assert (await client.get(f"{PREFIX}/api-request-logs?api_key_id=anonymous")).status_code==403
        assert (await client.get(f"{PREFIX}/api-governance/log-export?api_key_id=anonymous")).status_code==403
        assert (await client.get(f"{PREFIX}/api-request-logs")).json()["total"]==0
        overview=(await client.get(f"{PREFIX}/api-governance/overview")).json()
        assert not overview["can_view_anonymous_logs"] and overview["anonymous_24h"]==0


@pytest.mark.asyncio
@pytest.mark.parametrize("name",["", "   ", "\t", "\n"])
async def test_audit20_subscription_name_rejected_before_dns(harness,name):
    raw,_=await harness.seed_key(scopes=["catalog:webhook"])
    async with harness.client() as client:
        response=await client.post(f"{OPEN}/subscriptions",headers={"X-API-Key":raw},json={"name":name,"url":"https://example.com/"})
        assert response.status_code==422


@pytest.mark.asyncio
async def test_audit20_quota_storage_failure_fails_closed(harness,monkeypatch):
    from app import security
    raw,key_id=await harness.seed_key(scopes=["catalog:read"])
    async def broken_counter(*args,**kwargs):
        raise RuntimeError("private storage diagnostic")
    monkeypatch.setattr(security,"_consume_rate_window",broken_counter)
    async with harness.client() as client:
        response=await client.get(f"{OPEN}/meta",headers={"X-API-Key":raw})
        assert response.status_code==503 and response.headers["Retry-After"]=="1"
        assert response.json()["detail"]["code"]=="service_unavailable"
        assert "private storage diagnostic" not in response.text
    rows=await _all_log_rows(harness)
    assert len(rows)==1 and rows[0].api_key_id==key_id and rows[0].status_code==503


@pytest.mark.asyncio
async def test_audit20_internal_rule_cannot_bind_foreign_or_api_owned_channel(harness):
    from app.models import NotificationChannel,ChannelType
    _,key_id=await harness.seed_key(scopes=["catalog:webhook"])
    async with harness.maker() as session:
        other=Workspace(name="Other",slug="channel-foreign");session.add(other);await session.flush()
        channels=[NotificationChannel(workspace_id=other.id,name="foreign",channel_type=ChannelType.WEBHOOK,config_encrypted="unused"),NotificationChannel(workspace_id=harness.workspace_id,name="external",channel_type=ChannelType.WEBHOOK,config_encrypted="unused",created_by_api_key_id=key_id)]
        session.add_all(channels);await session.commit();ids=[c.id for c in channels]
    async with harness.client() as client:
        csrf=await harness.login(client,OWNER_EMAIL,OWNER_PASSWORD)
        for i,channel_id in enumerate(ids):
            response=await client.post(f"{PREFIX}/watch-rules",headers={"X-CSRF-Token":csrf},json={"name":f"invalid-{i}","channel_ids":[channel_id]})
            assert response.status_code==422,response.text


@pytest.mark.asyncio
async def test_audit20_revocation_stops_orphan_channel(harness):
    from app.models import NotificationChannel,ChannelType
    _,key_id=await harness.seed_key(scopes=["catalog:webhook"])
    async with harness.maker() as session:
        channel=NotificationChannel(workspace_id=harness.workspace_id,name="orphan",channel_type=ChannelType.WEBHOOK,is_enabled=True,config_encrypted="unused",created_by_api_key_id=key_id)
        session.add(channel);await session.commit();channel_id=channel.id
    async with harness.client() as client:
        csrf=await harness.login(client,OWNER_EMAIL,OWNER_PASSWORD)
        assert (await client.delete(f"{PREFIX}/api-keys/{key_id}",headers={"X-CSRF-Token":csrf})).status_code==200
    async with harness.maker() as session:
        assert not (await session.get(NotificationChannel,channel_id)).is_enabled
