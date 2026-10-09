"""lenovo walk-miss 下架检测（2026-09-26 审计 P2-1）。

设计：完整 walk（所有类目翻到底、无钳制）缺席才计数；首次缺席先要详情 API
的裁决——活页=类目/首页轮转假象（~300 行常态），重置并盖 7 天豁免戳；
challenge/超时/5xx=证据不足，不计数；确认死+连续 N 轮+终裁确认死才下架。
dry_run=True（默认）只记日志不动行。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.services.collector_runner as runner
from app.config import Settings
from app.models import Base, DiscoveryEvent, EventType, StoreListing

NOW = datetime(2026, 9, 26, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
async def db_factory():
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    yield maker
    await engine.dispose()


def make_settings(**overrides) -> Settings:
    defaults = dict(
        lenovo_delist_dry_run=True,
        lenovo_delist_miss_runs=2,
        lenovo_delist_min_age_days=14,
    )
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)


async def make_listing(
    db_factory,
    store_item_id: str,
    *,
    first_seen_days_ago: int = 30,
    is_active: bool = True,
    raw_metadata: dict | None = None,
) -> StoreListing:
    async with db_factory() as session:
        listing = StoreListing(
            source="lenovo",
            store_item_id=store_item_id,
            name=f"软件{store_item_id}",
            normalized_name=f"软件{store_item_id}",
            version_claimed="1.0.0.1",
            detail_url="https://lestore.lenovo.com/detail/1",
            content_fingerprint=uuid4().hex,
            first_seen_at=NOW - timedelta(days=first_seen_days_ago),
            last_seen_at=NOW - timedelta(days=1),
            is_active=is_active,
            raw_metadata=dict(raw_metadata or {}),
        )
        session.add(listing)
        await session.commit()
        return listing


def patch_verdict(monkeypatch, verdicts: dict[str, str]) -> None:
    async def fake_verdict(listing, *, collector=None):
        return verdicts[listing.store_item_id]

    monkeypatch.setattr(runner, "_lenovo_walk_detail_verdict", fake_verdict)


async def run_scan(db_factory, monkeypatch, settings, *, seen: set[str], notify: bool = True) -> dict:
    # 扫描内部用真实 utcnow() 判断 init-tail 年龄，而用例的时间锚 NOW 是硬编码
    # 的：不钉住时钟，测试写完后第 12 天起 young 行会自然"长大"越过 14 天阈
    # 值（2026-10-08 实际发生过），把用例变成定时炸弹。扫描时钟必须跟随 NOW。
    monkeypatch.setattr(runner, "utcnow", lambda: NOW)
    async with db_factory() as session:
        known = {
            row.store_item_id
            for row in (await session.scalars(select(StoreListing))).all()
        }
        stats = await runner._scan_lenovo_walk_misses(
            session,
            known_ids=known,
            seen_ids=seen,
            excluded_ids=set(),
            notify=notify,
            settings=settings,
        )
        await session.commit()
        return stats


@pytest.mark.asyncio
async def test_first_miss_alive_resets_with_exemption(db_factory, monkeypatch) -> None:
    """缺席首次出现但详情页活着：不计数，盖 7 天豁免戳（轮转假象的主流路径）。"""
    await make_listing(db_factory, "L1")
    patch_verdict(monkeypatch, {"L1": "alive"})
    stats = await run_scan(db_factory, monkeypatch, make_settings(), seen=set())
    assert stats["detail_checks"] == 1
    assert stats["reset"] == 1
    assert stats["incremented"] == 0

    async with db_factory() as session:
        listing = await session.scalar(select(StoreListing).where(StoreListing.store_item_id == "L1"))
        meta = listing.raw_metadata
        assert "walk_miss_count" not in meta
        assert "walk_miss_alive_at" in meta

    # 豁免期内再次缺席：不再打详情 API，直接跳过。
    stats2 = await run_scan(db_factory, monkeypatch, make_settings(), seen=set())
    assert stats2["detail_checks"] == 0
    assert stats2["incremented"] == 0


@pytest.mark.asyncio
async def test_first_miss_dead_counts_one(db_factory, monkeypatch) -> None:
    await make_listing(db_factory, "L1")
    patch_verdict(monkeypatch, {"L1": "dead"})
    stats = await run_scan(db_factory, monkeypatch, make_settings(), seen=set())
    assert stats["incremented"] == 1
    async with db_factory() as session:
        listing = await session.scalar(select(StoreListing).where(StoreListing.store_item_id == "L1"))
        assert listing.raw_metadata["walk_miss_count"] == 1
        assert listing.is_active is True


@pytest.mark.asyncio
async def test_first_miss_inconclusive_holds_counter(db_factory, monkeypatch) -> None:
    """challenge/超时=证据不足：既不计数也不豁免，下一轮再要裁决。"""
    await make_listing(db_factory, "L1")
    patch_verdict(monkeypatch, {"L1": "inconclusive"})
    stats = await run_scan(db_factory, monkeypatch, make_settings(), seen=set())
    assert stats["detail_checks"] == 1
    assert stats["incremented"] == 0
    async with db_factory() as session:
        listing = await session.scalar(select(StoreListing).where(StoreListing.store_item_id == "L1"))
        assert "walk_miss_count" not in listing.raw_metadata
        assert "walk_miss_alive_at" not in listing.raw_metadata


@pytest.mark.asyncio
async def test_threshold_dry_run_logs_only(db_factory, monkeypatch) -> None:
    """达到阈值 + 终裁确认死 + dry_run=True：只记日志，行与事件都不动。"""
    await make_listing(db_factory, "L1", raw_metadata={"walk_miss_count": 1})
    patch_verdict(monkeypatch, {"L1": "dead"})
    stats = await run_scan(db_factory, monkeypatch, make_settings(), seen=set())
    assert stats["confirmed_dead"] == 1
    assert stats["delisted"] == 0
    async with db_factory() as session:
        listing = await session.scalar(select(StoreListing).where(StoreListing.store_item_id == "L1"))
        assert listing.is_active is True
        events = (await session.scalars(select(DiscoveryEvent))).all()
        assert list(events) == []


@pytest.mark.asyncio
async def test_threshold_real_delist_creates_event(db_factory, monkeypatch) -> None:
    """dry_run=False + notify 基线门开：置 inactive + STORE_DISAPPEARED。"""
    await make_listing(db_factory, "L1", raw_metadata={"walk_miss_count": 1})
    patch_verdict(monkeypatch, {"L1": "dead"})
    stats = await run_scan(
        db_factory, monkeypatch, make_settings(lenovo_delist_dry_run=False), seen=set(), notify=True
    )
    assert stats["delisted"] == 1
    async with db_factory() as session:
        listing = await session.scalar(select(StoreListing).where(StoreListing.store_item_id == "L1"))
        assert listing.is_active is False
        assert listing.raw_metadata.get("walk_miss_count") is None
        events = (await session.scalars(select(DiscoveryEvent))).all()
        assert len(events) == 1
        assert events[0].event_type == EventType.STORE_DISAPPEARED
        assert events[0].changed_fields == ["is_active"]


@pytest.mark.asyncio
async def test_delist_without_baseline_emits_no_event(db_factory, monkeypatch) -> None:
    """notify=False（baseline 未闭合）：行照样置 inactive，但不外发事件。"""
    await make_listing(db_factory, "L1", raw_metadata={"walk_miss_count": 1})
    patch_verdict(monkeypatch, {"L1": "dead"})
    stats = await run_scan(
        db_factory, monkeypatch, make_settings(lenovo_delist_dry_run=False), seen=set(), notify=False
    )
    assert stats["delisted"] == 1
    assert stats["notifications"] == 0
    async with db_factory() as session:
        listing = await session.scalar(select(StoreListing).where(StoreListing.store_item_id == "L1"))
        assert listing.is_active is False
        assert list((await session.scalars(select(DiscoveryEvent))).all()) == []


@pytest.mark.asyncio
async def test_alive_at_threshold_resets_counter(db_factory, monkeypatch) -> None:
    """终裁时详情页复活：清计数、盖豁免戳，绝不下架。"""
    await make_listing(db_factory, "L1", raw_metadata={"walk_miss_count": 1})
    patch_verdict(monkeypatch, {"L1": "alive"})
    stats = await run_scan(db_factory, monkeypatch, make_settings(), seen=set())
    assert stats["delisted"] == 0
    assert stats["reset"] == 1
    async with db_factory() as session:
        listing = await session.scalar(select(StoreListing).where(StoreListing.store_item_id == "L1"))
        assert listing.is_active is True
        assert "walk_miss_count" not in listing.raw_metadata
        assert "walk_miss_alive_at" in listing.raw_metadata


@pytest.mark.asyncio
async def test_young_and_inactive_rows_skipped(db_factory, monkeypatch) -> None:
    """14 天内新行（init-tail 尾部）与已休眠行都不进扫描。"""
    await make_listing(db_factory, "L1", first_seen_days_ago=2)
    await make_listing(db_factory, "L2", is_active=False)
    patch_verdict(monkeypatch, {"L1": "dead", "L2": "dead"})
    stats = await run_scan(db_factory, monkeypatch, make_settings(), seen=set())
    assert stats["incremented"] == 0
    assert stats["detail_checks"] == 0


@pytest.mark.asyncio
async def test_seen_rows_never_counted(db_factory, monkeypatch) -> None:
    """本轮 walk 看见了的行永远不会成为缺席候选。"""
    await make_listing(db_factory, "L1", raw_metadata={"walk_miss_count": 1})
    patch_verdict(monkeypatch, {"L1": "dead"})
    stats = await run_scan(db_factory, monkeypatch, make_settings(), seen={"L1"})
    assert stats["missing"] == 0
    async with db_factory() as session:
        listing = await session.scalar(select(StoreListing).where(StoreListing.store_item_id == "L1"))
        assert listing.is_active is True
        assert listing.raw_metadata["walk_miss_count"] == 1
