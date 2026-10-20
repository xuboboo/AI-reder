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
