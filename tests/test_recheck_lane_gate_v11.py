# Recheck-lane gate regressions (v11 P5-3).
#
# 热/观察车道入口原有三连门（健康 / 冷却 / 存活感知租约），但循环中途没有
# 复查：外部进程（手动触发的全量爬取会抢租约、运维手动冷却、健康探针降级）
# 随时可以在车道跑到一半时改写 SourceState，车道会把整个候选列表跑完才停手，
# 与刚抢到租约的全量爬取正面相撞。现在每个候选处理前 refresh(state) +
# _lane_gate_blocked 复查，命中即 skipped=-7（复用负数哨兵惯例）并 break。
#
# Harness 仿 test_first_seen_v1 / test_lenovo_hot_v1：fake collector
# （fetch_detail_for_recheck 返回 (response, parsed) 契约）+ monkeypatch
# collector_runner 的 SessionLocal / COLLECTOR_TYPES / _upsert_item，全部
# 离线。StaticPool 单连接让 hook 的独立 session 与 runner 的 session 看到同
# 一个内存库；SourceState 在 setup 阶段预建并 commit，避免 hook commit 时
# 捎带提交 runner 会话里未决的 INSERT。
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.config import Settings
from app.models import (
    Base,
    DiscoveryEvent,
    SourceHealthStatus,
    SourceState,
    StoreListing,
    WatchedItem,
)
from app.services import collector_runner
from app.services.collector_runner import recheck_hot_source, recheck_watch_source

SOURCE = "qihoo360"
REMOTE_OWNER = "recheck-gate-other-host:424242:1758000000.000:deadbeef"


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
    """Fresh fake collector class per test: fetch #1 可挂一个 mutate 钩子
    （测试在钩子里改写 SourceState 模拟外部进程动作），parsed 版本回填
    listing 现值，保证 upsert 走干净的指纹相等快路径（零事件）。"""
    created: list = []

    class _FakeCollectorType:
        instances = created
        mutate = None

        def __init__(self, settings=None, **kwargs):
            self.client = SimpleNamespace(aclose=self._aclose)
            self.closed = False
            self.calls = 0
            created.append(self)

        async def _aclose(self) -> None:
            self.closed = True

        async def fetch_detail_for_recheck(self, listing):
            self.calls += 1
            if self.calls == 1 and type(self).mutate is not None:
                await type(self).mutate()
            return SimpleNamespace(status_code=200, content=b"", headers={}, url=listing.detail_url), SimpleNamespace(
                version_claimed=listing.version_claimed
            )

    return _FakeCollectorType


@pytest.fixture
def wire_lane(db_factory, monkeypatch, tmp_path):
    """把 recheck_* 的模块级依赖指到测试库 / fake collector，并包一层计数
    upsert（真实 _upsert_item 的委托），用于断言"第二个 sid 零 upsert"。"""

    def _wire(collector_type) -> Settings:
        settings = Settings(_env_file=None, snapshot_dir=tmp_path / "snapshots")
        monkeypatch.setattr("app.services.snapshots.get_settings", lambda: settings)
        monkeypatch.setattr(collector_runner, "settings", settings)
        monkeypatch.setattr(collector_runner, "COLLECTOR_TYPES", {SOURCE: collector_type})
        monkeypatch.setattr(collector_runner, "SessionLocal", db_factory)
        counter = {"n": 0}
        real_upsert = collector_runner._upsert_item

        async def counting_upsert(session, item, **kwargs):
            counter["n"] += 1
            return await real_upsert(session, item, **kwargs)

        monkeypatch.setattr(collector_runner, "_upsert_item", counting_upsert)
        collector_type.upsert_counter = counter
        return settings

    return _wire


async def seed_catalog(db_factory, *, health=None, lease=False) -> None:
    """sid-a 5h 前验证过、sid-b 从未验证：_hot_candidates 与 watch 轮转的
    detail_verified_at ASC NULLS FIRST 保证顺序稳定。SourceState 预建即
    commit（见模块 docstring）。"""
    async with db_factory() as session:
        now = datetime.now(timezone.utc)
        listing_a = StoreListing(
            source=SOURCE,
            store_item_id="sid-a",
            name="软件A",
            normalized_name="软件a",
            content_fingerprint="fp-a",
            version_claimed="1.0",
            detail_url="https://baoku.360.cn/soft/show/appid/sid-a",
            detail_verified_at=now - timedelta(hours=5),
            raw_metadata={},
        )
        listing_b = StoreListing(
            source=SOURCE,
            store_item_id="sid-b",
            name="软件B",
            normalized_name="软件b",
            content_fingerprint="fp-b",
            version_claimed="2.0",
            detail_url="https://baoku.360.cn/soft/show/appid/sid-b",
            raw_metadata={},
        )
        session.add(listing_a)
        session.add(listing_b)
        await session.flush()
        state = SourceState(source=SOURCE)
        if health is not None:
            state.health_status = health
        if lease:
            state.lease_owner = REMOTE_OWNER
            state.lease_expires_at = now + timedelta(minutes=30)
        session.add(state)
        await session.commit()


def health_flip_hook(db_factory, collector_type) -> None:
    async def mutate() -> None:
        # 模拟外部进程：独立 session 改健康状态并立即提交（StaticPool 单
        # 连接，runner 下一轮 refresh 必见）。
        async with db_factory() as session:
            state = await session.get(SourceState, SOURCE)
            assert state is not None
            state.health_status = SourceHealthStatus.COOLDOWN
            await session.commit()

    collector_type.mutate = mutate


def lease_flip_hook(db_factory, collector_type) -> None:
    async def mutate() -> None:
        async with db_factory() as session:
            state = await session.get(SourceState, SOURCE)
            assert state is not None
            state.lease_owner = REMOTE_OWNER  # 远端主机名 → 仅凭租期判定存活
            state.lease_expires_at = datetime.now(timezone.utc) + timedelta(minutes=30)
            await session.commit()

    collector_type.mutate = mutate


async def _event_count(db_factory) -> int:
    async with db_factory() as session:
        return int(
            (
                await session.execute(select(func.count()).select_from(DiscoveryEvent))
            ).scalar()
            or 0
        )


# ---------------------------------------------------------------------------
# ① 状态全程健康：两个候选全部 checked，零 skipped 哨兵
# ---------------------------------------------------------------------------


async def test_hot_lane_healthy_state_checks_all(wire_lane, db_factory) -> None:
    collector_type = make_collector_type()
    settings = wire_lane(collector_type)
    await seed_catalog(db_factory)

    stats = await recheck_hot_source(SOURCE, settings)

    assert stats["checked"] == 2
    assert stats["skipped"] == 0
    assert stats["skipped"] != -7
    assert collector_type.upsert_counter["n"] == 2
    assert collector_type.instances[0].calls == 2
    assert await _event_count(db_factory) == 0
    # 正常收尾：client 照常关闭。
    assert collector_type.instances[0].closed is True


# ---------------------------------------------------------------------------
# ② 中途健康翻转：第 1 项处理完后第 2 项前被门拦下
# ---------------------------------------------------------------------------


async def test_hot_lane_aborts_when_health_cools_midrun(wire_lane, db_factory) -> None:
    collector_type = make_collector_type()
    settings = wire_lane(collector_type)
    await seed_catalog(db_factory)
    health_flip_hook(db_factory, collector_type)

    stats = await recheck_hot_source(SOURCE, settings)

    assert stats["checked"] == 1
    assert stats["skipped"] == -7
    # 第二个 sid：零 upsert、零事件（fetch 只发生一次）。
    assert collector_type.upsert_counter["n"] == 1
    assert collector_type.instances[0].calls == 1
    assert await _event_count(db_factory) == 0
    # break 走 finally：client 仍被关闭。
    assert collector_type.instances[0].closed is True


# ---------------------------------------------------------------------------
# ③ 中途租约被抢：同样 -7
# ---------------------------------------------------------------------------


async def test_hot_lane_aborts_when_lease_taken_midrun(wire_lane, db_factory) -> None:
    collector_type = make_collector_type()
    settings = wire_lane(collector_type)
    await seed_catalog(db_factory)
    lease_flip_hook(db_factory, collector_type)

    stats = await recheck_hot_source(SOURCE, settings)

    assert stats["checked"] == 1
    assert stats["skipped"] == -7
    assert collector_type.upsert_counter["n"] == 1
    assert collector_type.instances[0].closed is True


# ---------------------------------------------------------------------------
# ④ 入口门仍有效（健康预先冷却）：-4、零 fetch、client 关闭
# ---------------------------------------------------------------------------


async def test_hot_lane_entry_gate_blocks_before_any_fetch(wire_lane, db_factory) -> None:
    collector_type = make_collector_type()
    settings = wire_lane(collector_type)
    await seed_catalog(db_factory, health=SourceHealthStatus.COOLDOWN)

    stats = await recheck_hot_source(SOURCE, settings)

    assert stats["skipped"] == -4
    assert stats["checked"] == 0
    assert collector_type.instances[0].calls == 0
    assert collector_type.instances[0].closed is True


# ---------------------------------------------------------------------------
# ⑤ 观察车道：同样的中途租约反例
# ---------------------------------------------------------------------------


async def test_watch_lane_aborts_when_lease_taken_midrun(wire_lane, db_factory) -> None:
    collector_type = make_collector_type()
    settings = wire_lane(collector_type)
    await seed_catalog(db_factory)
    async with db_factory() as session:
        for sid in ("sid-a", "sid-b"):
            listing = await session.scalar(
                select(StoreListing).where(StoreListing.store_item_id == sid)
            )
            session.add(
                WatchedItem(
                    source=SOURCE,
                    store_item_id=sid,
                    name=listing.name,
                    listing_id=listing.id,
                )
            )
        await session.commit()
    lease_flip_hook(db_factory, collector_type)

    stats = await recheck_watch_source(SOURCE, settings)

    assert stats["checked"] == 1
    assert stats["skipped"] == -7
    assert collector_type.upsert_counter["n"] == 1
    assert collector_type.instances[0].calls == 1
    assert collector_type.instances[0].closed is True


# ---------------------------------------------------------------------------
# ⑥ 观察车道：中途健康翻转反例
# ---------------------------------------------------------------------------


async def test_watch_lane_aborts_when_health_cools_midrun(wire_lane, db_factory) -> None:
    collector_type = make_collector_type()
    settings = wire_lane(collector_type)
    await seed_catalog(db_factory)
    async with db_factory() as session:
        for sid in ("sid-a", "sid-b"):
            listing = await session.scalar(
                select(StoreListing).where(StoreListing.store_item_id == sid)
            )
            session.add(
                WatchedItem(
                    source=SOURCE,
                    store_item_id=sid,
                    name=listing.name,
                    listing_id=listing.id,
                )
            )
        await session.commit()
    health_flip_hook(db_factory, collector_type)

    stats = await recheck_watch_source(SOURCE, settings)

    assert stats["checked"] == 1
    assert stats["skipped"] == -7
    assert await _event_count(db_factory) == 0
    assert collector_type.instances[0].closed is True
