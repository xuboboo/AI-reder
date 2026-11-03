"""开放数据 API（/api/v1/open/*）的离线 HTTP 回归。

真实 router + 真实 API Key 鉴权链 + 临时 SQLite；不导入 app.main、不读 .env、
不触网。覆盖：scope 语义（catalog:read / full / 遗留 NULL）、内部端点对
scoped key 的拒绝、分页 envelope、过滤与下架/退役来源排除、错误码结构、
Bearer psr_ 认证、按 Key 限流（429 + Retry-After + 窗口重置）。

签名密钥与口令均在导入期随机生成：测试只关心鉴权链路本身，绝不落真实凭据。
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
    AuditLog,
    Base,
    DiscoveryEvent,
    EventType,
    SoftwareEntity,
    StoreListing,
    User,
    UserRole,
    Workspace,
)
from app.source_registry import ACTIVE_SOURCE_KEYS

PREFIX = "/api/v1"
OPEN = f"{PREFIX}/open"
OWNER_EMAIL = "owner@example.com"
# 随机测试口令 / 随机签名键：JWT 编解码在同一 settings 对象内自洽。
OWNER_PASSWORD = secrets.token_urlsafe(18) + "-Aa1!"
SIGNING_KEY = "test-signing-" + secrets.token_urlsafe(32)

T1 = datetime(2026, 10, 18, 8, 0, tzinfo=timezone.utc)
T2 = datetime(2026, 10, 18, 12, 0, tzinfo=timezone.utc)
T3 = datetime(2026, 10, 18, 16, 0, tzinfo=timezone.utc)
T4 = datetime(2026, 10, 18, 20, 0, tzinfo=timezone.utc)


def _forbid_external_io(*_args, **_kwargs):
    raise AssertionError("开放 API 回归测试禁止访问真实数据库、采集器、外网或 NATS")


async def _forbid_external_async_io(*_args, **_kwargs):
    _forbid_external_io()


@dataclass
class OpenApiHarness:
    application: FastAPI
    api: ModuleType
    maker: async_sessionmaker[AsyncSession]
    settings: Settings
    workspace_id: str
    owner_id: str
    listing_ids: dict[str, str]

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.application, client=("203.0.113.9", 54321)),
            base_url="https://open-api.test",
        )

    async def login_owner(self, client: httpx.AsyncClient) -> str:
        response = await client.post(
            f"{PREFIX}/auth/login", json={"email": OWNER_EMAIL, "password": OWNER_PASSWORD}
        )
        assert response.status_code == 200, response.text
        return response.json()["csrf_token"]

    async def create_key_via_api(
        self, client: httpx.AsyncClient, csrf: str, *, name: str, scope: str | None = None
    ) -> dict:
        payload: dict = {"name": name}
        if scope is not None:
            payload["scope"] = scope
        response = await client.post(
            f"{PREFIX}/api-keys", json=payload, headers={"X-CSRF-Token": csrf}
        )
        assert response.status_code == 200, response.text
        return response.json()

    async def seed_key(
        self,
        *,
        scopes: list[str] | None,
        name: str = "direct-key",
        expires_at: datetime | None = None,
    ) -> str:
        raw = "psr_" + secrets.token_urlsafe(36)
        async with self.maker() as session:
            session.add(
                ApiKey(
                    workspace_id=self.workspace_id,
                    name=name,
                    prefix=raw[:12],
                    key_hash=security.hash_api_key(raw),
                    is_active=True,
                    scopes=scopes,
                    expires_at=expires_at,
                )
            )
            await session.commit()
        return raw


@pytest.fixture()
async def harness(tmp_path, monkeypatch) -> AsyncIterator[OpenApiHarness]:
    settings = Settings.model_construct(
        environment="test",
        app_secret_key=SIGNING_KEY,
        field_encryption_key="",
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'open-api.sqlite3').as_posix()}",
        snapshot_dir=tmp_path / "snapshots",
        import_dir=tmp_path / "imports",
        artifact_dir=tmp_path / "artifacts",
        report_dir=tmp_path / "reports",
        access_token_minutes=60,
        open_api_rate_limit_per_hour=10000,
        api_docs_enabled=True,
        notifications_enabled=False,
    )
    monkeypatch.setattr(Settings, "model_config", {**Settings.model_config, "env_file": None})

    def isolated_sources(_cls, _settings_cls, **_sources):
        return (lambda: settings.model_dump(),)

    monkeypatch.setattr(Settings, "settings_customise_sources", classmethod(isolated_sources))
    config.get_settings.cache_clear()
    engine = create_async_engine(settings.database_url)
    application = FastAPI()
    try:
        from app import api, db, messaging, open_api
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

        async def request_session():
            async with maker() as session:
                yield session

        application.include_router(api.router)
        application.include_router(open_api.router)
        application.dependency_overrides[db.get_session] = request_session
        application.dependency_overrides[config.get_settings] = lambda: settings

        workspace_id, owner_id = str(uuid4()), str(uuid4())
        listing_ids = {
            "tencent_a": str(uuid4()),
            "tencent_b": str(uuid4()),
            "lenovo_a": str(uuid4()),
            "retired": str(uuid4()),
            "inactive": str(uuid4()),
        }
        entity_id = str(uuid4())
        event_ids = {
            "version_changed": str(uuid4()),
            "metadata": str(uuid4()),
            "first_seen": str(uuid4()),
            "on_retired": str(uuid4()),
        }
        async with maker() as session:
            session.add(
                Workspace(id=workspace_id, name="Open workspace", slug="open-api", is_active=True)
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
                    store_item_id="100001",
                    name="腾讯会议",
                    normalized_name="腾讯会议",
                    publisher_claimed="腾讯",
                    version_claimed="3.2.1",
                    category="办公",
                    description="视频会议软件",
                    content_fingerprint="a" * 64,
                    is_active=True,
                    first_seen_at=T1,
                    last_seen_at=T2,
                ),
                StoreListing(
                    id=listing_ids["tencent_b"],
                    software_id=entity_id,
                    source="tencent",
                    store_item_id="100002",
                    name="QQ 浏览器",
                    normalized_name="qq 浏览器",
                    publisher_claimed="腾讯",
                    version_claimed="12.0",
                    content_fingerprint="b" * 64,
                    is_active=True,
                    first_seen_at=T1,
                    last_seen_at=T3,
                ),
                StoreListing(
                    id=listing_ids["lenovo_a"],
                    software_id=entity_id,
                    source="lenovo",
                    store_item_id="len-001",
                    name="联想应用商店演示软件",
                    normalized_name="联想应用商店演示软件",
                    content_fingerprint="c" * 64,
                    is_active=True,
                    first_seen_at=T1,
                    last_seen_at=T4,
                ),
                # 退役来源 + 已下架条目：开放 API 的任何列表都不得返回。
                StoreListing(
                    id=listing_ids["retired"],
                    source="microsoft",
                    store_item_id="9NX0",
                    name="Retired source listing",
                    normalized_name="retired source listing",
                    content_fingerprint="d" * 64,
                    is_active=True,
                    first_seen_at=T1,
                    last_seen_at=T4,
                ),
                StoreListing(
                    id=listing_ids["inactive"],
                    source="tencent",
                    store_item_id="100003",
                    name="已下架副本",
                    normalized_name="已下架副本",
                    content_fingerprint="e" * 64,
                    is_active=False,
                    first_seen_at=T1,
                    last_seen_at=T4,
                ),
            ])
            session.add_all([
                DiscoveryEvent(
                    id=event_ids["version_changed"],
                    listing_id=listing_ids["tencent_a"],
                    event_type=EventType.STORE_VERSION_CHANGED,
                    old_version="3.1.0",
                    new_version="3.2.1",
                    created_at=T3,
                ),
                DiscoveryEvent(
                    id=event_ids["metadata"],
                    listing_id=listing_ids["tencent_a"],
                    event_type=EventType.STORE_METADATA_CHANGED,
                    created_at=T2,
                ),
                DiscoveryEvent(
                    id=event_ids["first_seen"],
                    listing_id=listing_ids["tencent_b"],
                    event_type=EventType.STORE_FIRST_SEEN,
                    created_at=T1,
                ),
                DiscoveryEvent(
                    id=event_ids["on_retired"],
                    listing_id=listing_ids["retired"],
                    event_type=EventType.STORE_VERSION_CHANGED,
                    created_at=T4,
                ),
            ])
            await session.commit()

        yield OpenApiHarness(
            application=application,
            api=api,
            maker=maker,
            settings=settings,
            workspace_id=workspace_id,
            owner_id=owner_id,
            listing_ids=listing_ids,
        )
    finally:
        application.dependency_overrides.clear()
        await engine.dispose()
        config.get_settings.cache_clear()


@pytest.fixture()
async def client(harness) -> AsyncIterator[httpx.AsyncClient]:
    async with harness.client() as http:
        yield http


def auth_header(raw_key: str) -> dict[str, str]:
    return {"X-API-Key": raw_key}


async def test_meta_requires_api_key(client: httpx.AsyncClient):
    response = await client.get(f"{OPEN}/meta")
    assert response.status_code == 401
    assert response.headers.get("WWW-Authenticate") == "ApiKey"


async def test_invalid_and_expired_keys_rejected(harness: OpenApiHarness, client: httpx.AsyncClient):
    valid = await harness.seed_key(scopes=["catalog:read"])
    assert valid.startswith("psr_")
    response = await client.get(f"{OPEN}/meta", headers=auth_header("psr_wrong"))
    assert response.status_code == 401
    expired = await harness.seed_key(
        scopes=["catalog:read"], expires_at=datetime.now(timezone.utc) - timedelta(hours=1)
    )
    response = await client.get(f"{OPEN}/meta", headers=auth_header(expired))
    assert response.status_code == 401


async def test_catalog_read_key_reads_open_api_and_is_blocked_inside(
    harness: OpenApiHarness, client: httpx.AsyncClient
):
    created = await harness.create_key_via_api(
        client, await harness.login_owner(client), name="外部下载站", scope="catalog:read"
    )
    raw = created["key"]
    meta = await client.get(f"{OPEN}/meta", headers=auth_header(raw))
    assert meta.status_code == 200, meta.text
    body = meta.json()
    assert body["rate_limit_per_hour"] == 10000
    assert any(path.endswith("/open/listings") for path in body["endpoints"])
    # Scoped key 是目录只读身份，不得再作为用户访问任何内部端点。
    inside = await client.get(f"{PREFIX}/software", headers=auth_header(raw))
    assert inside.status_code == 403
    assert "开放数据接口" in inside.json()["detail"]
    # last_used_at 被成功调用刷新。
    async with harness.maker() as session:
        row = await session.scalar(select(ApiKey).where(ApiKey.name == "外部下载站"))
        assert row is not None and row.last_used_at is not None


async def test_full_key_works_on_open_and_internal(harness: OpenApiHarness, client: httpx.AsyncClient):
    raw = await harness.create_key_via_api(client, await harness.login_owner(client), name="full-key")
    assert raw["scope"] == "full"
    response = await client.get(f"{OPEN}/listings", headers=auth_header(raw["key"]))
    assert response.status_code == 200
    internal = await client.get(f"{PREFIX}/sources", headers=auth_header(raw["key"]))
    assert internal.status_code == 200


async def test_legacy_null_scopes_key_keeps_full_access(harness: OpenApiHarness, client: httpx.AsyncClient):
    raw = await harness.seed_key(scopes=None, name="legacy-key")
    assert (await client.get(f"{OPEN}/meta", headers=auth_header(raw))).status_code == 200
    assert (await client.get(f"{PREFIX}/sources", headers=auth_header(raw))).status_code == 200


async def test_bearer_psr_key_accepted(harness: OpenApiHarness, client: httpx.AsyncClient):
    raw = await harness.seed_key(scopes=["catalog:read"])
    response = await client.get(
        f"{OPEN}/meta", headers={"Authorization": f"Bearer {raw}"}
    )
    assert response.status_code == 200
    # JWT 风格的 Bearer 不能冒充 API Key。
    jwt_like = await client.get(f"{OPEN}/meta", headers={"Authorization": "Bearer eyJhbGciOi.eyJzdWIi.x"})
    assert jwt_like.status_code == 401


async def test_listings_envelope_filters_and_exclusions(
    harness: OpenApiHarness, client: httpx.AsyncClient
):
    raw = await harness.seed_key(scopes=["catalog:read"])
    page = (await client.get(f"{OPEN}/listings", headers=auth_header(raw))).json()
    assert page["total"] == 3 and page["limit"] == 50 and page["offset"] == 0
    assert len(page["items"]) == 3
    # 退役来源与已下架条目永不外露。
    returned_ids = {item["id"] for item in page["items"]}
    assert harness.listing_ids["retired"] not in returned_ids
    assert harness.listing_ids["inactive"] not in returned_ids
    # last_seen_at desc：lenovo(T4) 在前。
    assert page["items"][0]["id"] == harness.listing_ids["lenovo_a"]

    filtered = (
        await client.get(f"{OPEN}/listings", params={"source": "tencent"}, headers=auth_header(raw))
    ).json()
    assert filtered["total"] == 2

    paged = (
        await client.get(
            f"{OPEN}/listings", params={"limit": 1, "offset": 1}, headers=auth_header(raw)
        )
    ).json()
    assert paged["total"] == 3 and len(paged["items"]) == 1

    by_name = (
        await client.get(f"{OPEN}/listings", params={"q": "腾讯会议"}, headers=auth_header(raw))
    ).json()
    assert by_name["total"] == 1 and by_name["items"][0]["version_claimed"] == "3.2.1"

    unknown = await client.get(
        f"{OPEN}/listings", params={"source": "microsoft"}, headers=auth_header(raw)
    )
    assert unknown.status_code == 400
    assert unknown.json()["detail"]["code"] == "unknown_source"


async def test_listing_detail_visible_and_hidden(
    harness: OpenApiHarness, client: httpx.AsyncClient
):
    raw = await harness.seed_key(scopes=["catalog:read"])
    detail = await client.get(
        f"{OPEN}/listings/{harness.listing_ids['tencent_a']}", headers=auth_header(raw)
    )
    assert detail.status_code == 200
    body = detail.json()
    assert body["description"] == "视频会议软件"
    assert body["os_claimed"] is None and "store_date" in body

    gone = await client.get(
        f"{OPEN}/listings/{harness.listing_ids['inactive']}", headers=auth_header(raw)
    )
    assert gone.status_code == 404
    assert gone.json()["detail"]["code"] == "listing_not_found"


async def test_listing_events_history(harness: OpenApiHarness, client: httpx.AsyncClient):
    raw = await harness.seed_key(scopes=["catalog:read"])
    listing_id = harness.listing_ids["tencent_a"]
    page = (await client.get(f"{OPEN}/listings/{listing_id}/events", headers=auth_header(raw))).json()
    assert page["total"] == 2
    assert [item["event_type"] for item in page["items"]] == [
        "store_version_changed",
        "store_metadata_changed",
    ]
    assert page["items"][0]["listing"]["id"] == listing_id

    only_updates = (
        await client.get(
            f"{OPEN}/listings/{listing_id}/events",
            params={"event_type": "store_version_changed"},
            headers=auth_header(raw),
        )
    ).json()
    assert only_updates["total"] == 1 and only_updates["items"][0]["new_version"] == "3.2.1"


async def test_global_events_stream(harness: OpenApiHarness, client: httpx.AsyncClient):
    raw = await harness.seed_key(scopes=["catalog:read"])
    page = (await client.get(f"{OPEN}/events", headers=auth_header(raw))).json()
    # 退役来源 listing 上的事件被排除。
    assert page["total"] == 3
    assert len({item["id"] for item in page["items"]}) == 3

    updates = (
        await client.get(
            f"{OPEN}/events", params={"event_type": "store_version_changed"}, headers=auth_header(raw)
        )
    ).json()
    assert updates["total"] == 1

    future = (
        await client.get(
            f"{OPEN}/events",
            params={"since": "2026-10-19T00:00:00Z"},
            headers=auth_header(raw),
        )
    ).json()
    assert future["total"] == 0

    invalid = await client.get(
        f"{OPEN}/events", params={"event_type": "not-a-type"}, headers=auth_header(raw)
    )
    assert invalid.status_code == 422


async def test_sources_endpoint_lists_active_only(
    harness: OpenApiHarness, client: httpx.AsyncClient
):
    raw = await harness.seed_key(scopes=["catalog:read"])
    response = await client.get(f"{OPEN}/sources", headers=auth_header(raw))
    assert response.status_code == 200
    sources = {row["source"]: row for row in response.json()}
    assert set(sources) == set(ACTIVE_SOURCE_KEYS)
    assert "microsoft" not in sources
    for row in sources.values():
        assert row["health_status"] is None
        assert row["consecutive_failures"] == 0


async def test_software_endpoint_with_listing_count(
    harness: OpenApiHarness, client: httpx.AsyncClient
):
    raw = await harness.seed_key(scopes=["catalog:read"])
    page = (await client.get(f"{OPEN}/software", headers=auth_header(raw))).json()
    assert page["total"] == 1
    entity = page["items"][0]
    assert entity["canonical_name"] == "腾讯会议"
    assert entity["listing_count"] == 3

    verified = (
        await client.get(
            f"{OPEN}/software", params={"verification_status": "verified"}, headers=auth_header(raw)
        )
    ).json()
    assert verified["total"] == 0

    by_name = (
        await client.get(f"{OPEN}/software", params={"q": "会议"}, headers=auth_header(raw))
    ).json()
    assert by_name["total"] == 1


async def test_rate_limit_429_retry_after_and_window_reset(
    harness: OpenApiHarness, client: httpx.AsyncClient
):
    harness.settings.open_api_rate_limit_per_hour = 3
    raw = await harness.seed_key(scopes=["catalog:read"], name="quota-key")
    statuses = [
        (await client.get(f"{OPEN}/meta", headers=auth_header(raw))).status_code for _ in range(4)
    ]
    assert statuses == [200, 200, 200, 429]
    blocked = await client.get(f"{OPEN}/meta", headers=auth_header(raw))
    retry_after = int(blocked.headers["Retry-After"])
    assert 1 <= retry_after <= 3600

    # 被拒绝的请求同样计数（防刷语义）。
    async with harness.maker() as session:
        key_id = await session.scalar(select(ApiKey.id).where(ApiKey.name == "quota-key"))
        row = await session.get(ApiKeyRateWindow, key_id)
        assert row is not None and row.request_count >= 4

    # 窗口过期后恢复。
    async with harness.maker() as session:
        window = await session.get(ApiKeyRateWindow, key_id)
        window.window_started_at = datetime.now(timezone.utc) - timedelta(hours=2)
        await session.commit()
    again = await client.get(f"{OPEN}/meta", headers=auth_header(raw))
    assert again.status_code == 200

    # limit=0 表示不限流。
    harness.settings.open_api_rate_limit_per_hour = 0
    unlimited = await harness.seed_key(scopes=["catalog:read"], name="unlimited")
    for _ in range(5):
        assert (await client.get(f"{OPEN}/meta", headers=auth_header(unlimited))).status_code == 200


async def test_scoped_key_blocked_on_internal_surface(
    harness: OpenApiHarness, client: httpx.AsyncClient
):
    raw = await harness.seed_key(scopes=["catalog:read"])
    for path in (
        f"{PREFIX}/events",
        f"{PREFIX}/listings",
        f"{PREFIX}/dashboard/stats",
        f"{PREFIX}/channels",
    ):
        response = await client.get(path, headers=auth_header(raw))
        assert response.status_code == 403, path
    # 写端点同样拒绝（鉴权先于 CSRF）。
    response = await client.post(f"{PREFIX}/crawl/tencent", headers=auth_header(raw))
    assert response.status_code == 403


async def test_api_key_scope_visible_in_listing_and_audit(
    harness: OpenApiHarness, client: httpx.AsyncClient
):
    csrf = await harness.login_owner(client)
    created = await harness.create_key_via_api(client, csrf, name="scoped", scope="catalog:read")
    assert created["scope"] == "catalog:read"
    keys = (await client.get(f"{PREFIX}/api-keys")).json()
    scoped = next(key for key in keys if key["name"] == "scoped")
    assert scoped["scopes"] == ["catalog:read"]
    async with harness.maker() as session:
        row = await session.scalar(select(ApiKey).where(ApiKey.name == "scoped"))
        assert row.scopes == ["catalog:read"]
        audit = await session.scalar(
            select(AuditLog)
            .where(AuditLog.action == "api_key.created")
            .order_by(AuditLog.created_at.desc())
        )
        assert audit is not None and audit.metadata_json.get("scope") == "catalog:read"


async def test_huajun_mappings_in_listing_detail_and_event(harness, client):
    from app.models import TargetedWatchEntry, TargetedWatchMatch
    key = await harness.seed_key(scopes=["catalog:read"])
    async with harness.maker() as session:
        row = await session.get(StoreListing, harness.listing_ids["tencent_a"])
        row.source = "yingyongbao"
        row.raw_metadata = {"huajun_mappings": [
            {"huajun_id": "123", "huajun_name": "应用", "page_type": "安卓"},
            {"huajun_id": "456", "huajun_name": "应用电脑版", "page_type": "移动电脑版"},
        ]}
        listing_id = row.id
        entry = TargetedWatchEntry(workspace_id=harness.workspace_id, name="映射接口验证", canonical_name="mapping-api-test")
        session.add(entry)
        await session.flush()
        session.add(TargetedWatchMatch(entry_id=entry.id, listing_id=row.id, source=row.source,
                                     store_item_id=row.store_item_id, listing_name=row.name))
        await session.commit()
    detail = await client.get(f"{OPEN}/listings/{listing_id}", headers=auth_header(key))
    assert detail.status_code == 200
    assert [r["huajun_id"] for r in detail.json()["huajun_mappings"]] == ["123", "456"]
    result = await client.get(f"{OPEN}/listings", params={"source": "yingyongbao"}, headers=auth_header(key))
    item = next(row for row in result.json()["items"] if row["id"] == listing_id)
    assert item["huajun_mappings"] == detail.json()["huajun_mappings"]

    # 定向监控流保持可用（运营名单仍覆盖应用宝条目）
    response = await client.get(
        f"{OPEN}/targeted/updates",
        params={"source": "yingyongbao", "event_type": "store_version_changed"},
        headers=auth_header(key),
    )
    assert response.status_code == 200
    events = response.json()["items"]
    assert events
    assert all(e["listing"]["huajun_mappings"] == detail.json()["huajun_mappings"] for e in events)
    # 全站事件流不再含应用宝（2026-11-02 拆分）
    blocked = await client.get(
        f"{OPEN}/events", params={"source": "yingyongbao"}, headers=auth_header(key)
    )
    assert blocked.status_code == 400
    assert blocked.json()["detail"]["code"] == "source_not_in_catalog_stream"


async def test_catalog_events_stream_excludes_yingyongbao(harness, client):
    """全站事件流只含三个 PC 商店；应用宝数据完全走独立接口。"""
    raw = await harness.seed_key(scopes=["catalog:read"])
    async with harness.maker() as session:
        listing = StoreListing(
            id=str(uuid4()), source="yingyongbao", store_item_id="com.demo.yyb",
            name="应用宝应用", normalized_name="应用宝应用", content_fingerprint="yyb",
            is_active=True, first_seen_at=datetime.now(timezone.utc), last_seen_at=datetime.now(timezone.utc),
            raw_metadata={"monitor_mode": "manual_import"},
        )
        session.add(listing)
        await session.flush()
        session.add(DiscoveryEvent(
            id=str(uuid4()), listing_id=listing.id, event_type=EventType.STORE_VERSION_CHANGED,
            old_version="1.0", new_version="2.0", changed_fields=["version_claimed"],
            created_at=datetime.now(timezone.utc),
        ))
        await session.commit()
    page = (await client.get(
        f"{OPEN}/events", params={"event_type": "store_version_changed"}, headers=auth_header(raw),
    )).json()
    assert all(item["listing"]["source"] != "yingyongbao" for item in page["items"])
    assert {item["listing"]["source"] for item in page["items"]} <= set(ACTIVE_SOURCE_KEYS) - {"yingyongbao"}
    explicit = await client.get(f"{OPEN}/events", params={"source": "yingyongbao"}, headers=auth_header(raw))
    assert explicit.status_code == 400
    assert explicit.json()["detail"]["code"] == "source_not_in_catalog_stream"


async def test_workbench_probe_path_alias_on_events(harness, client):
    """工作台探测会把 /targeted/updates 拼进路径：必须与 /events 同效。"""
    raw = await harness.seed_key(scopes=["catalog:read"])
    ok = await client.get(
        f"{OPEN}/events/targeted/updates",
        params={"event_type": "store_version_changed", "limit": 1},
        headers=auth_header(raw),
    )
    assert ok.status_code == 200, ok.text
