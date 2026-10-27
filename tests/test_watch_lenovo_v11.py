# watch 车道纳入 lenovo 回归（v11）。
#
# 背景：scheduler 的 watch 元组此前只含 tencent/qihoo360/microsoft，且
# collector_runner 的 watch 白名单显式排除 lenovo——被 watch 的 lenovo 软件的
# build 级复查承诺落空。lenovo 详情走加密 POST API（fetch_detail_for_recheck
# 覆写已实现，热车道已复用），白名单放开后 watch 车道应同样工作。本文件钉住：
# ① 正例：watch 目标正常复查（checked≥1、last_checked_at 被盖戳、client 收尾）；
# ② 白名单在列（空库走到"无候选"-2 哨兵而非 -3；未知源仍 -3）、
#    lenovo_enabled=False → -1、健康冷却 → -4、watch 目标命中 90min 内已验证
#    的热候选 → 整轮避让（-2、零 fetch）；
# ③ 非热候选（验证时间超出 90min 窗口）的 watched id 照常复查。
#
# 手法仿 test_recheck_lane_gate_v11 / test_lenovo_hot_v1：fake collector +
# monkeypatch collector_runner 的 SessionLocal / COLLECTOR_TYPES / settings，
# StaticPool 单连接内存库，全部离线。parsed 版本回填 listing 现值 → upsert 走
# 指纹相等快路径（零事件）。
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.config import Settings
from app.models import (
    Base,
    SourceHealthStatus,
    SourceState,
    StoreListing,
    WatchedItem,
    TargetedWatchEntry,
    TargetedWatchMatch,
    Workspace,
    SourceExclusion,
)
from app.services import collector_runner
from app.services.collector_runner import recheck_watch_source

SOURCE = "lenovo"


@pytest.mark.parametrize("active,excluded,expected", [(True, False, 1), (False, False, 0), (True, True, 0)])
async def test_targeted_bindings_are_rechecked_without_manual_watch(wire, db_factory, active, excluded, expected):
    collector_type = make_collector_type()
    settings = wire(collector_type)
    await seed_lenovo_watch(db_factory, sid="1001")
    async with db_factory() as session:
        await session.execute(delete(WatchedItem))
        listing = await session.scalar(select(StoreListing).where(StoreListing.store_item_id == "1001"))
        workspace = Workspace(name="targeted test", slug="targeted-test")
        session.add(workspace); await session.flush()
        for i in range(2):
            entry = TargetedWatchEntry(workspace_id=workspace.id, name=f"target {i}", canonical_name=f"target{i}", is_active=active)
            session.add(entry); await session.flush()
            session.add(TargetedWatchMatch(entry_id=entry.id, listing_id=listing.id, source=SOURCE, store_item_id="1001", listing_name=listing.name))
        if excluded:
            session.add(SourceExclusion(source=SOURCE, store_item_id="1001", reason="operator exclusion"))
        await session.commit()
    stats = await recheck_watch_source(SOURCE, settings)
    assert stats["checked"] == expected
    assert collector_type.instances[0].calls == expected


async def test_full_crawl_prioritizes_overdue_targets_but_preserves_exclusions(db_factory):
    from sqlalchemy import func
    from app.models import DiscoveryEvent
    from app.timeutil import utcnow
    now = utcnow()
    async with db_factory() as session:
        workspace = Workspace(name="poll target", slug="poll-target")
        session.add(workspace); await session.flush()
        target = StoreListing(source=SOURCE, store_item_id="target", name="target", normalized_name="target",
                              detail_url="https://example.com/target", version_claimed="1.0.0",
                              detail_verified_at=now - timedelta(days=1), content_fingerprint="a" * 64)
        ordinary = StoreListing(source=SOURCE, store_item_id="ordinary", name="ordinary", normalized_name="ordinary",
                                detail_url="https://example.com/ordinary", version_claimed="1.0.0",
                                detail_verified_at=now - timedelta(days=30), content_fingerprint="b" * 64)
        session.add_all([target, ordinary]); await session.flush()
        entry = TargetedWatchEntry(workspace_id=workspace.id, name="target", canonical_name="target")
        session.add(entry); await session.flush()
        session.add(TargetedWatchMatch(entry_id=entry.id, listing_id=target.id, source=SOURCE, store_item_id="target", listing_name="target"))
        await session.commit()
        counts = select(DiscoveryEvent.listing_id, func.count().label("cnt")).group_by(DiscoveryEvent.listing_id).subquery()
        def query(excluded):
            return collector_runner._detail_poll_query(SOURCE, counts, hot_names=set(), auto_hot_sids=set(), excluded_ids=excluded, limit=1)
        assert (await session.scalars(query(set()))).all() == ["target"]
        assert (await session.scalars(query({"target"}))).all() == ["ordinary"]
        target.detail_verified_at = now
        await session.commit()
        assert (await session.scalars(query(set()))).all() == ["ordinary"]


@pytest.fixture
async def db_engine():
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest.fixture
def db_factory(db_engine):
    return async_sessionmaker(db_engine, expire_on_commit=False, class_=AsyncSession)


def make_collector_type():
    """每次测试全新的 fake collector 类：fetch_detail_for_recheck 返回与
    lenovo 加密 API 车道相同的 (response, parsed) 契约。"""
    created: list = []

    class _FakeCollectorType:
        instances = created

        def __init__(self, settings=None, **kwargs):
            self.client = SimpleNamespace(aclose=self._aclose)
            self.closed = False
            self.calls = 0
            created.append(self)

        async def _aclose(self) -> None:
            self.closed = True

        async def fetch_detail_for_recheck(self, listing):
            self.calls += 1
            return SimpleNamespace(status_code=200, content=b"", headers={}, url=listing.detail_url), SimpleNamespace(
                version_claimed=listing.version_claimed
            )

    return _FakeCollectorType


@pytest.fixture
def wire(db_factory, monkeypatch, tmp_path):
    """把 recheck_watch_source 的模块级依赖指到测试库 / fake collector。"""

    def _wire(collector_type, **settings_kwargs) -> Settings:
        settings = Settings(_env_file=None, snapshot_dir=tmp_path / "snapshots", **settings_kwargs)
        monkeypatch.setattr("app.services.snapshots.get_settings", lambda: settings)
        monkeypatch.setattr(collector_runner, "settings", settings)
        monkeypatch.setattr(collector_runner, "COLLECTOR_TYPES", {SOURCE: collector_type})
        monkeypatch.setattr(collector_runner, "SessionLocal", db_factory)
        return settings

    return _wire


async def seed_lenovo_watch(db_factory, *, sid: str, verified_at: datetime | None = None) -> None:
    """SourceState（默认 UNKNOWN，可通过健康门）+ StoreListing + WatchedItem。
    SourceState 预建并 commit，避免 runner 的 ensure_source_state 在自己会话里
    flush 出半截状态。"""
    async with db_factory() as session:
        listing = StoreListing(
            source=SOURCE,
            store_item_id=sid,
            name="联想管家",
            normalized_name="联想管家",
            content_fingerprint=f"fp-{sid}",
            version_claimed="1.0.0",
            detail_url=f"https://lestore.lenovo.com/detail/{sid}",
            detail_verified_at=verified_at,
            raw_metadata={},
        )
        session.add(listing)
        await session.flush()
        session.add(SourceState(source=SOURCE))
        session.add(
            WatchedItem(source=SOURCE, store_item_id=sid, name=listing.name, listing_id=listing.id)
        )
        await session.commit()


# ---------------------------------------------------------------------------
# ① 正例：watched lenovo 软件正常复查并盖 last_checked_at 戳
# ---------------------------------------------------------------------------


async def test_lenovo_watch_rechecks_watched_item(wire, db_factory) -> None:
    collector_type = make_collector_type()
    settings = wire(collector_type)
    await seed_lenovo_watch(db_factory, sid="1001")

    stats = await recheck_watch_source(SOURCE, settings)

    assert stats["checked"] >= 1
    assert stats["skipped"] == 0
    assert collector_type.instances[0].calls == 1
    assert collector_type.instances[0].closed is True
    async with db_factory() as session:
        stamp = await session.scalar(
            select(WatchedItem).where(
                WatchedItem.source == SOURCE, WatchedItem.store_item_id == "1001"
            )
        )
        assert stamp is not None
        assert stamp.last_checked_at is not None


# ---------------------------------------------------------------------------
# ② 白名单 / 开关 / 冷却 / 热候选避让
# ---------------------------------------------------------------------------


async def test_lenovo_passes_watch_whitelist(wire) -> None:
    collector_type = make_collector_type()
    settings = wire(collector_type)
    # 空库：白名单放行（不是 -3），一路走到候选选择为空（-2 哨兵）。
    stats = await recheck_watch_source(SOURCE, settings)
    assert stats["skipped"] == -2
    assert collector_type.instances[0].calls == 0
    assert collector_type.instances[0].closed is True
    # 未知源仍被白名单拦下（钉死哨兵语义）。
    stats_bad = await recheck_watch_source("lenovo2", settings)
    assert stats_bad["skipped"] == -3
    assert len(collector_type.instances) == 1  # 未为未知源构造 collector


async def test_lenovo_watch_skipped_when_source_disabled(wire) -> None:
    collector_type = make_collector_type()
    settings = wire(collector_type, lenovo_enabled=False)
    stats = await recheck_watch_source(SOURCE, settings)
    assert stats["skipped"] == -1
    assert collector_type.instances == []  # 开关检查先于 collector 构造


async def test_lenovo_watch_skipped_during_cooldown(wire, db_factory) -> None:
    collector_type = make_collector_type()
    settings = wire(collector_type)
    async with db_factory() as session:
        session.add(SourceState(source=SOURCE, health_status=SourceHealthStatus.COOLDOWN))
        await session.commit()

    stats = await recheck_watch_source(SOURCE, settings)

    assert stats["skipped"] == -4
    assert collector_type.instances[0].calls == 0


async def test_lenovo_watch_yields_to_recent_hot_candidate(wire, db_factory) -> None:
    collector_type = make_collector_type()
    settings = wire(collector_type)
    now = datetime.now(timezone.utc)
    # 唯一的 watch 目标同时是热候选（单条目录必然入选排名）且 90min 内已验证
    # → 热车道刚查过，watch 整轮避让。
    await seed_lenovo_watch(db_factory, sid="2001", verified_at=now - timedelta(minutes=30))

    stats = await recheck_watch_source(SOURCE, settings)

    assert stats["skipped"] == -2
    assert stats["checked"] == 0
    assert collector_type.instances[0].calls == 0


# ---------------------------------------------------------------------------
# ③ 正例：非热候选（验证时间超出 90min 窗口）的 watched id 照常复查
# ---------------------------------------------------------------------------


async def test_lenovo_watch_rechecks_non_hot_candidate(wire, db_factory) -> None:
    collector_type = make_collector_type()
    settings = wire(collector_type)
    now = datetime.now(timezone.utc)
    # 候选仍在热池排名里，但 5h 未验证 → 不在 90min 避让窗口 → watch 接手。
    await seed_lenovo_watch(db_factory, sid="3001", verified_at=now - timedelta(hours=5))

    stats = await recheck_watch_source(SOURCE, settings)

    assert stats["checked"] == 1
    assert stats["skipped"] == 0
    assert collector_type.instances[0].calls == 1
