"""应用宝每日图标回填（2026-11-01）回归。

覆盖：候选选择（版本更新优先 / manifest 过滤 / 已回填排除）、
图标写入、版本变化跨实体去重播报、limit 边界与 dry-run。
"""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.yingyongbao_icon_backfill as backfill
from app.models import Base, DiscoveryEvent, StoreListing, YingyongbaoCheck, YingyongbaoImport

NOW = __import__("app").timeutil.utcnow()
MANIFEST = {"com.a", "com.b", "com.c"}


def _listing(sid: str, *, icon: str | None = None, backfilled: bool = False,
             version: str | None = "1.0") -> StoreListing:
    metadata = {"monitor_mode": "manual_import"}
    if backfilled:
        metadata["icon_backfilled_at"] = NOW.isoformat()
    from app.services.normalization import normalize_name, stable_fingerprint

    name = f"app-{sid}"
    return StoreListing(
        source="yingyongbao", store_item_id=sid, name=name,
        normalized_name=normalize_name(name),
        content_fingerprint=stable_fingerprint({"store_item_id": sid, "version": version}),
        detail_url=f"https://sj.qq.com/appdetail/{sid}", version_claimed=version,
        is_active=True, icon_url=icon, raw_metadata=metadata,
    )


@pytest.fixture
async def db_factory():
    engine = create_async_engine(
        "sqlite+aiosqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False},
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    yield maker
    await engine.dispose()


class FakeCollector:
    settings = None
    responses: dict[str, tuple[str, str]] = {}
    calls: list[str] = []

    def __init__(self, settings=None, **kwargs) -> None:
        self.settings = settings

    def load_manifest(self) -> list[dict]:
        return [{"store_item_id": sid} for sid in MANIFEST]

    async def fetch_detail_for_recheck(self, listing):
        FakeCollector.calls.append(listing.store_item_id)
        icon, version = FakeCollector.responses[listing.store_item_id]
        response = SimpleNamespace(
            url=listing.detail_url,
            content=b"<html>detail-page-evidence</html>",
            headers={"content-type": "text/html"},
            status_code=200,
        )
        return response, SimpleNamespace(icon_url=icon, version_claimed=version)


@pytest.fixture
def fake_collector(monkeypatch):
    FakeCollector.calls = []
    monkeypatch.setattr(backfill, "YingyongbaoCollector", FakeCollector)
    return FakeCollector


async def _seed(db_factory) -> None:
    async with db_factory() as session:
        session.add(_listing("com.a", version="1.0"))                                   # 最近核对有更新
        session.add(_listing("com.b"))                                                   # 普通缺图标
        session.add(_listing("com.d", icon="https://pp.myapp.com/d.png", backfilled=True))  # 已回填
        session.add(_listing("com.z"))                                                   # 后导入、不在 curated 快照（允许）
        session.add(YingyongbaoImport(id="imp1", sha256="x", filename="f.xlsx", checked_at=NOW))
        session.add(YingyongbaoCheck(import_id="imp1", listing_id=None, huajun_id="h1",
                                     huajun_name="n", package_name="com.a", status="updated",
                                     status_text="今日有更新/升级", package_valid=True, version="2.0"))
        await session.flush()
        session.add(YingyongbaoCheck(import_id="imp1", listing_id=None, huajun_id="h2",
                                     huajun_name="n", package_name="com.a.link", status="updated",
                                     status_text="今日有更新/升级", package_valid=True, version="2.0"))
        await session.commit()


async def test_selection_orders_version_updated_first_and_filters(db_factory, monkeypatch) -> None:
    await _seed(db_factory)
    monkeypatch.setattr(backfill, "SessionLocal", db_factory)
    async with db_factory() as session:
        # 版本更新优先：先把 com.a 标记为“最近核对有更新”
        listing = await session.scalar(select(StoreListing).where(StoreListing.store_item_id == "com.a"))
        session.add(YingyongbaoCheck(import_id="imp1", listing_id=listing.id, huajun_id="h3",
                                     huajun_name="n", package_name="com.a", status="updated",
                                     status_text="今日有更新/升级", package_valid=True, version="2.0"))
        await session.commit()
    targets = await backfill.select_targets(db_factory(), limit=10, settings=None)
    sids = [t.store_item_id for t in targets]
    assert sids[0] == "com.a", "版本更新过的条目必须排最前"
    assert "com.b" in sids
    assert "com.d" not in sids, "已回填的条目不再重复回填"
    assert "com.z" in sids, "导入但未进 curated 快照的条目也要回填"


async def test_dry_run_does_not_fetch(db_factory, monkeypatch, fake_collector) -> None:
    await _seed(db_factory)
    monkeypatch.setattr(backfill, "SessionLocal", db_factory)
    stats = await backfill.run(limit=10, dry_run=True,
                               settings=__import__("app").config.get_settings())
    assert fake_collector.calls == []
    assert stats["dry_run"] is True


async def test_run_fills_icon_and_announces_version_change(db_factory, monkeypatch, fake_collector) -> None:
    await _seed(db_factory)
    monkeypatch.setattr(backfill, "SessionLocal", db_factory)
    async def _no_announcement(session, listing, version) -> bool:
        return False
    monkeypatch.setattr(backfill, "_recent_same_entity_announcement", _no_announcement)
    monkeypatch.setattr(
        backfill, "store_snapshot",
        lambda source, body, suffix=".html": SimpleNamespace(sha256="e" * 64, path="/tmp/evidence.html.gz"),
    )
    FakeCollector.responses = {
        "com.a": ("https://pp.myapp.com/a.png", "2.0"),   # 图标 + 版本变化
        "com.b": ("", "1.0"),                              # 详情无图标、版本未变
        "com.z": ("https://pp.myapp.com/z.png", "1.0"),
    }
    settings = __import__("app").config.get_settings().model_copy(
        update={"yingyongbao_backfill_announce_versions": True})
    stats = await backfill.run(limit=10, dry_run=False, settings=settings)
    print("STATS:", stats)
    assert stats["fetched"] == 3 and stats["icons_set"] == 2
    assert stats["version_changes"] == 1
    async with db_factory() as session:
        a = await session.scalar(select(StoreListing).where(StoreListing.store_item_id == "com.a"))
        assert a.icon_url == "https://pp.myapp.com/a.png"
        assert a.version_claimed == "2.0"
        assert a.raw_metadata.get("icon_backfilled_at")
        events = (await session.scalars(select(DiscoveryEvent))).all()
        assert len(events) == 1 and events[0].new_version == "2.0"
        assert events[0].evidence_snapshot_id, "版本变化事件必须带证据快照"
        b = await session.scalar(select(StoreListing).where(StoreListing.store_item_id == "com.b"))
        assert not b.icon_url and b.raw_metadata.get("icon_backfilled_at"), "无图标也要记录回填时间防重扫"


async def test_limit_bounds_requests(db_factory, monkeypatch, fake_collector) -> None:
    await _seed(db_factory)
    monkeypatch.setattr(backfill, "SessionLocal", db_factory)
    async def _no_announcement(session, listing, version) -> bool:
        return False
    monkeypatch.setattr(backfill, "_recent_same_entity_announcement", _no_announcement)
    FakeCollector.responses = {sid: ("https://pp.myapp.com/x.png", "1.0")
                               for sid in ("com.a", "com.b", "com.z")}
    stats = await backfill.run(limit=1, dry_run=False,
                               settings=__import__("app").config.get_settings())
    assert stats["fetched"] == 1
    assert len(fake_collector.calls) == 1
    assert fake_collector.calls[0] in {"com.a", "com.b", "com.z"}


@pytest.mark.parametrize("version", ["v1.0", " Ｖ１.０ ", "1.0.0", None])
async def test_backfill_format_only_version_changes_do_not_announce(db_factory, monkeypatch, fake_collector, version):
    await _seed(db_factory)
    monkeypatch.setattr(backfill, "SessionLocal", db_factory)
    FakeCollector.responses = {sid: ("", version) for sid in ("com.a", "com.b", "com.z")}
    stats = await backfill.run(limit=10, dry_run=False, settings=__import__("app").config.get_settings())
    assert stats["version_changes"] == 0
    async with db_factory() as session:
        assert list(await session.scalars(select(DiscoveryEvent))) == []


async def test_recheck_accepts_operator_imported_package(monkeypatch) -> None:
    """清单快照外的已导入包：universe 允许 + 回填项从 listing 本身构建。"""
    from app.collectors.yingyongbao import YingyongbaoCollector
    from app.config import get_settings

    settings = get_settings().model_copy(update={"yingyongbao_manual_import_only": False})
    collector = YingyongbaoCollector(settings=settings)
    listing = SimpleNamespace(
        store_item_id="com.newpkg", name="新导入应用",
        detail_url="https://sj.qq.com/appdetail/com.newpkg",
        raw_metadata={"monitor_mode": "manual_import"},
        version_claimed="1.0",
    )
    monkeypatch.setattr(collector, "load_manifest", lambda: [])
    async def fake_universe() -> set[str]:
        return {"com.newpkg"}
    monkeypatch.setattr(collector, "_universe_ids", fake_universe)
    captured: dict = {}
    def fake_parse(html, url, base):
        assert base.store_item_id == "com.newpkg"
        assert base.name == "新导入应用"
        captured["ok"] = True
        base.version_claimed = "9.9"
        return base
    monkeypatch.setattr(collector, "parse_detail_page", fake_parse)
    async def fake_fetch(url):
        return SimpleNamespace(text="", url=url)
    monkeypatch.setattr(collector, "fetch", fake_fetch)

    response, parsed = await collector.fetch_detail_for_recheck(listing)
    assert captured.get("ok") is True
    assert parsed.version_claimed == "9.9"



async def test_version_formatting_or_downgrade_does_not_announce(db_factory, monkeypatch, fake_collector) -> None:
    """详情页 "V2.0.0" 与工作簿 "2.0.0" 同一版本、或详情版本更旧时，不播报、不写库。"""
    monkeypatch.setattr(backfill, "SessionLocal", db_factory)
    monkeypatch.setattr(
        backfill, "store_snapshot",
        lambda source, body, suffix=".html": SimpleNamespace(sha256="f" * 64, path="/tmp/e.html.gz"),
    )

    async def _no_announcement(session, listing, version) -> bool:
        return False

    monkeypatch.setattr(backfill, "_recent_same_entity_announcement", _no_announcement)
    async with db_factory() as session:
        session.add(_listing("com.fmt", version="2.0.0"))
        session.add(_listing("com.down", version="2.0.0"))
        await session.commit()
    FakeCollector.responses = {
        "com.fmt": ("https://pp.myapp.com/f.png", "V2.0.0"),  # 仅格式不同
        "com.down": ("https://pp.myapp.com/d.png", "1.9"),    # 详情更旧
    }
    stats = await backfill.run(limit=10, dry_run=False, settings=__import__("app").config.get_settings())
    assert stats["version_changes"] == 0, stats
    async with db_factory() as session:
        fmt = await session.scalar(select(StoreListing).where(StoreListing.store_item_id == "com.fmt"))
        down = await session.scalar(select(StoreListing).where(StoreListing.store_item_id == "com.down"))
        assert fmt.version_claimed == "2.0.0"
        assert down.version_claimed == "2.0.0"
        assert (await session.scalars(select(DiscoveryEvent))).all() == []


async def test_backfill_silent_mode_updates_catalog_without_events(db_factory, monkeypatch, fake_collector) -> None:
    """播报开关关闭（生产默认）：真实版本升级只写回目录，不产生事件。"""
    monkeypatch.setattr(backfill, "SessionLocal", db_factory)
    monkeypatch.setattr(
        backfill, "store_snapshot",
        lambda source, body, suffix=".html": SimpleNamespace(sha256="a" * 64, path="/tmp/e.html.gz"),
    )

    async def _no_announcement(session, listing, version) -> bool:
        return False

    monkeypatch.setattr(backfill, "_recent_same_entity_announcement", _no_announcement)
    async with db_factory() as session:
        session.add(_listing("com.silent", version="2.0.0"))
        await session.commit()
    FakeCollector.responses = {"com.silent": ("https://pp.myapp.com/s.png", "2.1.0")}
    settings = __import__("app").config.get_settings().model_copy(
        update={"yingyongbao_backfill_announce_versions": False})
    stats = await backfill.run(limit=10, dry_run=False, settings=settings)
    assert stats["version_changes"] == 0 and stats["version_updates_silent"] == 1, stats
    async with db_factory() as session:
        row = await session.scalar(select(StoreListing).where(StoreListing.store_item_id == "com.silent"))
        assert row.version_claimed == "2.1.0"
        assert (await session.scalars(select(DiscoveryEvent))).all() == []
