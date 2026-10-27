"""定向监控版块回归（targeted_watch 服务 + /open/targeted/* + 管理端点）。

真实 router + 真实鉴权链 + setup_external_api 完整装配 + 临时 SQLite；不导入
app.main、不读 .env、不触网。口令/签名键导入期随机生成。

覆盖：名单导入（归一合并写法、exact 绑定、未匹配原因、幂等重导）、
/open/targeted/software 实时版本、/open/targeted/updates 默认只含版本变化+
疑似下架（显式 event_type 覆盖、since naive 按 UTC 解释）、summary 计数、
管理端点的导入/未匹配/删除与角色守卫。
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
    Base,
    DiscoveryEvent,
    EventType,
    SoftwareEntity,
    StoreListing,
    TargetedWatchEntry,
    TargetedWatchMatch,
    User,
    UserRole,
    Workspace,
)
from app.services.targeted_watch import import_targeted_names

PREFIX = "/api/v1"
OPEN = f"{PREFIX}/open"
OWNER_EMAIL = "owner@example.com"
VIEWER_EMAIL = "viewer@example.com"
OWNER_PASSWORD = secrets.token_urlsafe(18) + "-Aa1!"
VIEWER_PASSWORD = secrets.token_urlsafe(18) + "-Bb2!"
SIGNING_KEY = "test-targeted-" + secrets.token_urlsafe(32)
FIELD_KEY = secrets.token_urlsafe(24) + secrets.token_urlsafe(24)

T0 = datetime(2026, 10, 19, 6, 0, tzinfo=timezone.utc)
T_EVENT = datetime(2026, 10, 20, 2, 0, tzinfo=timezone.utc)


def _forbid_external_io(*_args, **_kwargs):
    raise AssertionError("定向监控回归测试禁止访问真实数据库、采集器、外网或 NATS")


async def _forbid_external_async_io(*_args, **_kwargs):
    _forbid_external_io()


@dataclass
class Harness:
    application: FastAPI
    maker: async_sessionmaker[AsyncSession]
    settings: Settings
    workspace_id: str
    listing_ids: dict[str, str]

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.application, client=("203.0.113.9", 54321)),
            base_url="https://targeted-watch.test",
        )

    async def seed_key(self, *, scopes: list[str] | None, workspace_id: str) -> str:
        raw = "psr_" + secrets.token_urlsafe(36)
        async with self.maker() as session:
            session.add(
                ApiKey(
                    workspace_id=workspace_id,
                    name="targeted-key",
                    prefix=raw[:12],
                    key_hash=security.hash_api_key(raw),
                    is_active=True,
                    scopes=scopes,
                )
            )
            await session.commit()
        return raw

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
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'targeted-watch.sqlite3').as_posix()}",
        snapshot_dir=tmp_path / "snapshots",
        import_dir=tmp_path / "imports",
        artifact_dir=tmp_path / "artifacts",
        report_dir=tmp_path / "reports",
        access_token_minutes=60,
        open_api_rate_limit_per_hour=10000,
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
        external_api.setup_external_api(application, settings)
        application.dependency_overrides[db.get_session] = request_session
        application.dependency_overrides[config.get_settings] = lambda: settings

        workspace_id, owner_id, viewer_id = str(uuid4()), str(uuid4()), str(uuid4())
        entity_id = str(uuid4())
        listing_ids = {
            "wechat": str(uuid4()),
            "chrome": str(uuid4()),
            "wechat_web": str(uuid4()),
        }
        async with maker() as session:
            session.add(Workspace(id=workspace_id, name="TW workspace", slug="targeted", is_active=True))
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
            session.add(
                SoftwareEntity(
                    id=entity_id,
                    canonical_name="微信",
                    normalized_name="微信",
                    publisher="腾讯",
                    confidence=0.9,
                )
            )
            for key, (source, sid, name, version) in {
                "wechat": ("tencent", "100001", "微信", "8.0.49"),
                "chrome": ("lenovo", "L200001", "谷歌浏览器", "120.0.6099.109"),
                "wechat_web": ("qihoo360", "300001", "微信网页版", "1.0.0"),
            }.items():
                session.add(
                    StoreListing(
                        id=listing_ids[key],
                        software_id=entity_id,
                        source=source,
                        store_item_id=sid,
                        name=name,
                        normalized_name=name,
                        version_claimed=version,
                        content_fingerprint="a" * 64,
                        is_active=True,
                    )
                )
            await session.commit()

        yield Harness(
            application=application,
            maker=maker,
            settings=settings,
            workspace_id=workspace_id,
            listing_ids=listing_ids,
        )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_import_merges_spellings_binds_and_reports_unmatched(harness: Harness) -> None:
    async with harness.maker() as session:
        report = await import_targeted_names(
            session,
            harness.workspace_id,
            ["微信", "微信电脑版客户端", "谷歌浏览器", " certainly-not-a-real-product "],
        )
        entries = list((await session.scalars(select(TargetedWatchEntry))).all())
        matches = list((await session.scalars(select(TargetedWatchMatch))).all())
    assert report.imported == 3, "未匹配名称也落库（零绑定条目），可被持续跟踪"
    assert report.merged == 1, "微信电脑版客户端 应按归一形并入 微信 条目"
    assert report.matched_names == 3, "微信两种写法各自命中同一绑定，谷歌浏览器命中一处"
    assert report.bindings == 2, "微信(两种写法)→tencent 微信；谷歌浏览器→lenovo 谷歌浏览器"
    assert [u["name"] for u in report.unmatched] == ["certainly-not-a-real-product"]
    assert report.unmatched[0]["reason"]
    assert len(entries) == 3 and len(matches) == 2
    wechat = next(e for e in entries if e.name == "微信")
    assert "微信电脑版客户端" in (wechat.aliases_json or [])

    # 幂等重导：不重复建行，仅维持现状。
    async with harness.maker() as session:
        again = await import_targeted_names(
            session, harness.workspace_id, ["微信", "谷歌浏览器"]
        )
    assert again.imported == 0 and again.merged == 0 and again.bindings == 0
    async with harness.maker() as session:
        assert len(list((await session.scalars(select(TargetedWatchEntry))).all())) == 3
        assert len(list((await session.scalars(select(TargetedWatchMatch))).all())) == 2


@pytest.mark.asyncio
async def test_open_targeted_software_shows_live_versions(harness: Harness) -> None:
    raw = await harness.seed_key(scopes=["catalog:read"], workspace_id=harness.workspace_id)
    async with harness.maker() as session:
        await import_targeted_names(session, harness.workspace_id, ["微信", "谷歌浏览器"])
    async with harness.client() as client:
        page = (await client.get(f"{OPEN}/targeted/software?limit=10", headers={"X-API-Key": raw})).json()
    assert page["total"] == 2
    wechat = next(i for i in page["items"] if i["name"] == "微信")
    assert wechat["aliases"] == []
    hit = wechat["matches"][0]
    assert hit["source"] == "tencent" and hit["version_claimed"] == "8.0.49"
    assert hit["detail_url"] is None and hit["match_type"] == "exact"
    assert hit["listing_id"] == harness.listing_ids["wechat"]
    assert "detail_verified_at" in hit


@pytest.mark.asyncio
async def test_bulk_targeted_ids_filter_versions_events_and_workspace(harness: Harness) -> None:
    raw = await harness.seed_key(scopes=["catalog:read"], workspace_id=harness.workspace_id)
    async with harness.maker() as session:
        await import_targeted_names(session, harness.workspace_id, ["微信", "谷歌浏览器", "未知软件"])
        entries = {e.name:e.id for e in (await session.scalars(select(TargetedWatchEntry))).all()}
        other_ws = str(uuid4())
        foreign_id = str(uuid4())
        session.add(Workspace(id=other_ws, name="Other", slug="other-bulk"))
        await session.flush()
        session.add(TargetedWatchEntry(id=foreign_id,workspace_id=other_ws,name="Private",canonical_name="private"))
        for lid in harness.listing_ids.values():
            session.add(DiscoveryEvent(listing_id=lid,event_type=EventType.STORE_VERSION_CHANGED,old_version="1",new_version="2",created_at=T_EVENT))
        await session.commit()
    headers = {"X-API-Key":raw}
    async with harness.client() as client:
        params=[("entry_ids",entries["微信"]),("entry_ids",entries["未知软件"]),("entry_ids",foreign_id)]
        result=await client.get(f"{OPEN}/targeted/software",params=params,headers=headers)
        assert result.status_code==200
        assert {r['id'] for r in result.json()['items']}=={entries['微信'],entries['未知软件']}
        assert next(r for r in result.json()['items'] if r['id']==entries['未知软件'])['matches']==[]
        events=(await client.get(f"{OPEN}/targeted/updates",params=params+[("cursor","start")],headers=headers)).json()
        assert {r['listing']['id'] for r in events['items']}=={harness.listing_ids['wechat']}
        assert events['resume_cursor']
        empty=(await client.get(f"{OPEN}/targeted/updates",params=[('entry_ids',foreign_id),('cursor','start')],headers=headers)).json()
        assert empty['items']==[] and empty['resume_cursor']=='start' and empty['offset'] is None
        invalid=await client.get(f"{OPEN}/targeted/updates",params=[('entry_ids',foreign_id),('cursor','broken')],headers=headers)
        assert invalid.status_code==400
        for params in [[('entry_ids','not-a-uuid')],[('entry_ids',entries['微信'])]*101]:
            assert (await client.get(f"{OPEN}/targeted/software",params=params,headers=headers)).status_code==422


@pytest.mark.asyncio
async def test_open_targeted_updates_filtering_and_scope(harness: Harness) -> None:
    raw = await harness.seed_key(scopes=["catalog:read"], workspace_id=harness.workspace_id)
    async with harness.maker() as session:
        await import_targeted_names(session, harness.workspace_id, ["微信"])
        # 匹配条目：版本变化 + 新软件 + 下架各一条；未匹配条目一条版本变化。
        session.add(
            DiscoveryEvent(
                id=str(uuid4()),
                listing_id=harness.listing_ids["wechat"],
                event_type=EventType.STORE_VERSION_CHANGED,
                old_version="8.0.48",
                new_version="8.0.49",
                created_at=T_EVENT,
            )
        )
        session.add(
            DiscoveryEvent(
                id=str(uuid4()),
                listing_id=harness.listing_ids["wechat"],
                event_type=EventType.STORE_FIRST_SEEN,
                new_version="8.0.48",
                created_at=T_EVENT - timedelta(hours=1),
            )
        )
        session.add(
            DiscoveryEvent(
                id=str(uuid4()),
                listing_id=harness.listing_ids["wechat"],
                event_type=EventType.STORE_DISAPPEARED,
                created_at=T_EVENT - timedelta(hours=2),
            )
        )
        session.add(
            DiscoveryEvent(
                id=str(uuid4()),
                listing_id=harness.listing_ids["chrome"],
                event_type=EventType.STORE_VERSION_CHANGED,
                old_version="120.0",
                new_version="121.0",
                created_at=T_EVENT,
            )
        )
        await session.commit()

    async with harness.client() as client:
        # 默认只含 版本变化 + 疑似下架，且只含定向绑定条目（chrome 未在名单）。
        page = (await client.get(f"{OPEN}/targeted/updates?limit=50", headers={"X-API-Key": raw})).json()
        kinds = [i["event_type"] for i in page["items"]]
        assert set(kinds) == {"store_version_changed", "store_disappeared"}
        assert all(i["listing"]["id"] != harness.listing_ids["chrome"] for i in page["items"])
        assert page["latest_cursor"]

        # 显式 event_type 覆盖默认过滤。
        seen = (
            await client.get(
                f"{OPEN}/targeted/updates?event_type=store_first_seen",
                headers={"X-API-Key": raw},
            )
        ).json()
        assert [i["event_type"] for i in seen["items"]] == ["store_first_seen"]
        combined = await client.get(
            f"{OPEN}/targeted/updates", headers={"X-API-Key":raw},
            params=[('event_types','store_first_seen'),('event_types','store_version_changed'),('cursor','start')],
        )
        assert combined.status_code == 200
        assert {i['event_type'] for i in combined.json()['items']} == {'store_first_seen','store_version_changed'}
        assert all(i['listing']['id']==harness.listing_ids['wechat'] for i in combined.json()['items'])

        # since naive 按 UTC 解释：事件在 02:00Z，naive 03:00 若被读成
        # Asia/Shanghai（= 前一日 19:00Z）会包含事件，按 UTC 则必须排除。
        since_naive = "2026-10-20T03:00:00"
        filtered = (
            await client.get(
                f"{OPEN}/targeted/updates?since={since_naive}",
                headers={"X-API-Key": raw},
            )
        ).json()
        assert filtered["items"] == []

        # 换工作区的 key 看不到这个定向库。
        other_ws = str(uuid4())
        async with harness.maker() as session:
            session.add(Workspace(id=other_ws, name="Other ws", slug="other", is_active=True))
            await session.commit()
        other_raw = await harness.seed_key(scopes=["catalog:read"], workspace_id=other_ws)
        empty = (await client.get(f"{OPEN}/targeted/updates", headers={"X-API-Key": other_raw})).json()
        assert empty["items"] == []
        summary_other = (
            await client.get(f"{OPEN}/targeted/summary", headers={"X-API-Key": other_raw})
        ).json()
        assert summary_other["entries"] == 0


@pytest.mark.asyncio
async def test_open_targeted_summary_counts(harness: Harness, monkeypatch) -> None:
    from app import open_api
    # Fixed fixture events must be evaluated against a fixed reporting clock.
    monkeypatch.setattr(open_api, "utcnow", lambda: T_EVENT + timedelta(hours=1))
    raw = await harness.seed_key(scopes=["catalog:read"], workspace_id=harness.workspace_id)
    async with harness.maker() as session:
        await import_targeted_names(
            session, harness.workspace_id, ["微信", "谷歌浏览器", "不存在的东西"]
        )
        session.add(
            DiscoveryEvent(
                id=str(uuid4()),
                listing_id=harness.listing_ids["wechat"],
                event_type=EventType.STORE_VERSION_CHANGED,
                old_version="8.0.48",
                new_version="8.0.49",
                created_at=T_EVENT,
            )
        )
        await session.commit()
    async with harness.client() as client:
        summary = (await client.get(f"{OPEN}/targeted/summary", headers={"X-API-Key": raw})).json()
    assert summary["entries"] == 3, "未匹配名称也是条目（零绑定）"
    assert summary["active_entries"] == 3
    assert summary["matched_listings"] == 2
    assert summary["unmatched_names"] == 1
    assert summary["updates_24h"] == 1
    assert summary["updates_7d"] == 1
    assert summary["updates_24h_by_source"] == {"tencent": 1}


@pytest.mark.asyncio
async def test_admin_endpoints_import_unmatched_delete_and_guard(harness: Harness) -> None:
    async with harness.client() as client:
        csrf = await harness.login(client, OWNER_EMAIL, OWNER_PASSWORD)
        headers = {"X-CSRF-Token": csrf}
        report = (
            await client.post(
                f"{PREFIX}/targeted-watch/import",
                json={"names": ["微信", "谷歌浏览器", "查无此物"]},
                headers=headers,
            )
        ).json()
        assert report["imported"] == 3 and report["bindings"] == 2
        assert [u["name"] for u in report["unmatched"]] == ["查无此物"]

        entries = (await client.get(f"{PREFIX}/targeted-watch/entries", headers=headers)).json()
        assert len(entries) == 3, "未匹配名称也是条目（零绑定）"
        wechat = next(e for e in entries if e["name"] == "微信")
        assert wechat["matches"][0]["version_claimed"] == "8.0.49"

        unmatched = (await client.get(f"{PREFIX}/targeted-watch/unmatched", headers=headers)).json()
        assert [u["name"] for u in unmatched] == ["查无此物"]

        deleted = await client.delete(
            f"{PREFIX}/targeted-watch/entries/{wechat['id']}", headers=headers
        )
        assert deleted.status_code == 200
        remaining = (await client.get(f"{PREFIX}/targeted-watch/entries", headers=headers)).json()
        assert [e["name"] for e in remaining] == ["谷歌浏览器", "查无此物"]

        # Viewer 403。
        viewer_csrf = await harness.login(client, VIEWER_EMAIL, VIEWER_PASSWORD)
        assert (
            await client.get(
                f"{PREFIX}/targeted-watch/entries", headers={"X-CSRF-Token": viewer_csrf}
            )
        ).status_code == 403

    # 未登录 401。
    async with harness.client() as fresh:
        assert (await fresh.get(f"{PREFIX}/targeted-watch/entries")).status_code == 401


async def test_dashboard_displays_real_updates_and_reads_without_matching(harness: Harness, monkeypatch):
    from app.services import targeted_watch
    monkeypatch.setattr(targeted_watch, "utcnow", lambda: T_EVENT + timedelta(hours=1))
    async with harness.maker() as session:
        await import_targeted_names(session, harness.workspace_id, ["微信", "谷歌浏览器", "未知软件"])
        session.add_all([
            DiscoveryEvent(listing_id=harness.listing_ids["wechat"], event_type=EventType.STORE_VERSION_CHANGED,
                           old_version="8.0.48", new_version="8.0.49", created_at=T_EVENT),
            DiscoveryEvent(listing_id=harness.listing_ids["wechat"], event_type=EventType.STORE_METADATA_CHANGED,
                           created_at=T_EVENT + timedelta(minutes=10)),
        ])
        listing = await session.get(StoreListing, harness.listing_ids["wechat"])
        listing.detail_verified_at = T_EVENT
        await session.commit()
    async def must_not_scan(*args, **kwargs):
        raise AssertionError("Dashboard GET must not scan/reconcile the catalog")
    monkeypatch.setattr(targeted_watch, "_load_listing_hits", must_not_scan)
    async with harness.client() as client:
        await harness.login(client, OWNER_EMAIL, OWNER_PASSWORD)
        for _ in range(2):
            response = await client.get(f"{PREFIX}/targeted-watch/overview")
            assert response.status_code == 200, response.text
            page = response.json()
            assert page["summary"] == {"entries": 3, "matched_entries": 2, "bindings": 2, "unmatched_names": 1, "updates_24h": 1}
            assert page["updates"]["total"] == 1
            assert page["updates"]["items"][0]["old_version"] == "8.0.48"
            assert page["updates"]["items"][0]["new_version"] == "8.0.49"
            wechat = next(e for e in page["items"] if e["name"] == "微信")
            assert wechat["last_new_version"] == "8.0.49"
            assert wechat["last_update_at"].startswith("2026-10-20T02:00:00")
            assert wechat["matches"][0]["last_checked_at"].startswith("2026-10-20T02:00:00")
            assert (await client.get(f"{PREFIX}/targeted-watch/unmatched")).json() == page["unmatched"]


async def test_dashboard_paginates_filters_and_keeps_workspace_boundary(harness: Harness):
    async with harness.maker() as session:
        await import_targeted_names(session, harness.workspace_id, ["微信", "谷歌浏览器", "未知软件"])
        private = Workspace(name="private workspace", slug="private-dashboard")
        session.add(private); await session.flush()
        session.add(TargetedWatchEntry(workspace_id=private.id, name="private target", canonical_name="private target"))
        session.add(TargetedWatchEntry(workspace_id=harness.workspace_id, name="inactive target", canonical_name="inactive target", is_active=False))
        await session.commit()
    async with harness.client() as client:
        await harness.login(client, OWNER_EMAIL, OWNER_PASSWORD)
        first = (await client.get(f"{PREFIX}/targeted-watch/overview?limit=1")).json()
        second = (await client.get(f"{PREFIX}/targeted-watch/overview?limit=1&offset=1")).json()
        assert first["total"] == second["total"] == 3
        assert len(first["items"]) == len(second["items"]) == 1
        assert first["items"][0]["id"] != second["items"][0]["id"]
        assert first["summary"]["entries"] == 3
        matched = (await client.get(f"{PREFIX}/targeted-watch/overview?match_status=matched")).json()
        assert matched["total"] == 2
        unmatched = (await client.get(f"{PREFIX}/targeted-watch/overview?match_status=unmatched")).json()
        assert [e["name"] for e in unmatched["items"]] == ["未知软件"]
        await harness.login(client, VIEWER_EMAIL, VIEWER_PASSWORD)
        assert (await client.get(f"{PREFIX}/targeted-watch/overview")).status_code == 403
    async with harness.client() as client:
        assert (await client.get(f"{PREFIX}/targeted-watch/overview")).status_code == 401


async def test_dashboard_update_history_paginates_without_duplicate_bindings(harness: Harness):
    async with harness.maker() as session:
        await import_targeted_names(session, harness.workspace_id, ["微信"])
        alias = TargetedWatchEntry(workspace_id=harness.workspace_id, name="manual alias", canonical_name="manual alias")
        session.add(alias); await session.flush()
        session.add(TargetedWatchMatch(entry_id=alias.id, listing_id=harness.listing_ids["wechat"], source="tencent", store_item_id="1001", listing_name="微信"))
        for i in range(23):
            session.add(DiscoveryEvent(listing_id=harness.listing_ids["wechat"], event_type=EventType.STORE_VERSION_CHANGED,
                                      old_version=f"1.{i}", new_version=f"1.{i+1}", created_at=T_EVENT + timedelta(minutes=i)))
        # A real event outside the workspace's bindings must never be included.
        session.add(DiscoveryEvent(listing_id=harness.listing_ids["chrome"], event_type=EventType.STORE_VERSION_CHANGED,
                                  old_version="100", new_version="101", created_at=T_EVENT + timedelta(days=1)))
        await session.commit()
    async with harness.client() as client:
        await harness.login(client, OWNER_EMAIL, OWNER_PASSWORD)
        first = (await client.get(f"{PREFIX}/targeted-watch/overview")).json()["updates"]
        second = (await client.get(f"{PREFIX}/targeted-watch/overview?updates_offset=20")).json()["updates"]
    assert first["total"] == second["total"] == 23
    assert len(first["items"]) == 20 and len(second["items"]) == 3
    assert not {e["id"] for e in first["items"]} & {e["id"] for e in second["items"]}
    assert first["items"][0]["new_version"] == "1.23"


@pytest.mark.asyncio
async def test_open_targeted_software_mixed_events_last_update(harness: Harness) -> None:
    """生产 500 回归：同一 entry 的多条绑定中部分 listing 从无事件时，
    last_update 的 max(datetime, None) 不得崩溃。"""
    raw = await harness.seed_key(scopes=["catalog:read"], workspace_id=harness.workspace_id)
    async with harness.maker() as session:
        await import_targeted_names(session, harness.workspace_id, ["微信"])
        # wechat 绑定有版本变化事件；再造一个同名零事件 listing 并绑定。
        extra_id = str(uuid4())
        session.add(
            StoreListing(
                id=extra_id,
                software_id=None,
                source="lenovo",
                store_item_id="L999999",
                name="微信",
                normalized_name="微信",
                version_claimed="8.0.0",
                content_fingerprint="b" * 64,
                is_active=True,
            )
        )
        session.add(
            TargetedWatchMatch(
                entry_id=(await session.scalar(
                    select(TargetedWatchEntry.id).where(TargetedWatchEntry.name == "微信")
                )),
                listing_id=extra_id,
                source="lenovo",
                store_item_id="L999999",
                listing_name="微信",
                match_type="exact",
            )
        )
        session.add(
            DiscoveryEvent(
                id=str(uuid4()),
                listing_id=harness.listing_ids["wechat"],
                event_type=EventType.STORE_VERSION_CHANGED,
                old_version="8.0.48",
                new_version="8.0.49",
                created_at=T_EVENT,
            )
        )
        await session.commit()
    async with harness.client() as client:
        response = await client.get(
            f"{OPEN}/targeted/software?limit=50", headers={"X-API-Key": raw}
        )
        assert response.status_code == 200, response.text
        body = response.json()
    assert len(body["items"]) == 1
    assert body["items"][0]["last_update_at"] is not None


@pytest.mark.asyncio
async def test_summary_is_readonly_and_counts_zero_bindings(harness: Harness) -> None:
    raw = await harness.seed_key(scopes=["catalog:read"], workspace_id=harness.workspace_id)
    async with harness.maker() as session:
        await import_targeted_names(session, harness.workspace_id, ["微信", "神秘新软件"])
        await session.commit()
    # 商店随后收录了"神秘新软件"——summary 只读，不得自动补配。
    async with harness.maker() as session:
        session.add(
            StoreListing(
                id=str(uuid4()),
                software_id=None,
                source="tencent",
                store_item_id="777777",
                name="神秘新软件",
                normalized_name="神秘新软件",
                version_claimed="1.0.0",
                content_fingerprint="c" * 64,
                is_active=True,
            )
        )
        await session.commit()
    async with harness.client() as client:
        summary = (await client.get(f"{OPEN}/targeted/summary", headers={"X-API-Key": raw})).json()
    assert summary["unmatched_names"] == 1, "summary 只读：新收录不在此处补配"
    async with harness.maker() as session:
        bindings = len(list((await session.scalars(select(TargetedWatchMatch))).all()))
    assert bindings == 1, "summary 不得写绑定（微信 1 条；神秘新软件保持零绑定）"


@pytest.mark.asyncio
async def test_background_matching_autobinds_new_listings_without_dashboard_work(harness: Harness, monkeypatch) -> None:
    async with harness.client() as client:
        csrf = await harness.login(client, OWNER_EMAIL, OWNER_PASSWORD)
        headers = {"X-CSRF-Token": csrf}
        await client.post(
            f"{PREFIX}/targeted-watch/import",
            json={"names": ["微信", "神秘新软件"]},
            headers=headers,
        )
    async with harness.maker() as session:
        session.add(
            StoreListing(
                id=str(uuid4()),
                software_id=None,
                source="tencent",
                store_item_id="777778",
                name="神秘新软件",
                normalized_name="神秘新软件",
                version_claimed="1.0.0",
                content_fingerprint="d" * 64,
                is_active=True,
            )
        )
        await session.commit()
    async with harness.client() as client:
        csrf = await harness.login(client, OWNER_EMAIL, OWNER_PASSWORD)
        unmatched = (
            await client.get(
                f"{PREFIX}/targeted-watch/unmatched", headers={"X-CSRF-Token": csrf}
            )
        ).json()
    assert [row["name"] for row in unmatched] == ["神秘新软件"], "GET 不在页面请求内执行全目录重算"
    from app.workers import maintenance
    monkeypatch.setattr(maintenance, "SessionLocal", harness.maker)
    assert await maintenance.reconcile_targeted_watch() == 1
    async with harness.client() as client:
        await harness.login(client, OWNER_EMAIL, OWNER_PASSWORD)
        unmatched = (await client.get(f"{PREFIX}/targeted-watch/unmatched")).json()
    assert unmatched == [], "后台维护应把新收录补配进既有条目"
    async with harness.maker() as session:
        new_binding = (
            await session.scalar(
                select(TargetedWatchMatch.listing_id).where(
                    TargetedWatchMatch.store_item_id == "777778"
                )
            )
        )
    assert new_binding, "重算必须持久化新绑定"
    raw = await harness.seed_key(scopes=["catalog:read"], workspace_id=harness.workspace_id)
    async with harness.client() as client:
        summary = (await client.get(f"{OPEN}/targeted/summary", headers={"X-API-Key": raw})).json()
    assert summary["unmatched_names"] == 0 and summary["matched_listings"] == 2


@pytest.mark.asyncio
async def test_open_events_since_naive_is_utc(harness: Harness) -> None:
    """/open/events 的 since 不带时区时按 UTC 解释（correctness-3 回归）。"""
    raw = await harness.seed_key(scopes=["catalog:read"], workspace_id=harness.workspace_id)
    async with harness.maker() as session:
        session.add(
            DiscoveryEvent(
                id=str(uuid4()),
                listing_id=harness.listing_ids["wechat"],
                event_type=EventType.STORE_VERSION_CHANGED,
                old_version="8.0.48",
                new_version="8.0.49",
                created_at=T_EVENT,
            )
        )
        await session.commit()
    async with harness.client() as client:
        # 事件在 02:00Z：naive 03:00 按 UTC 必须排除（若被误读为
        # Asia/Shanghai 则=前一日 19:00Z，会错误包含）。
        excluded = (
            await client.get(
                f"{OPEN}/events?since=2026-10-20T03:00:00",
                headers={"X-API-Key": raw},
            )
        ).json()
        assert excluded["items"] == []
        included = (
            await client.get(
                f"{OPEN}/events?since=2026-10-20T01:00:00",
                headers={"X-API-Key": raw},
            )
        ).json()
        assert len(included["items"]) == 1
