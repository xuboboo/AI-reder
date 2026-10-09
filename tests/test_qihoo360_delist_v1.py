"""qihoo360 snapshot-miss 下架检测（2026-09-27，镜像 lenovo walk-miss 口径）。

设计差异：证据源只能是每周 Playwright 全量快照（聚合爬虫每轮只见 ~19k 行，
分类页独有的 ~11k 行绝不能进缺席判定）。首缺席先要详情裁决——4xx/soft-404=死，
5xx/挑战/超时=证据不足不计数（09-08 风暴：列表绿、详情 92% 死）。双熔断：
缺席 >3% 活跃目录，或首缺席探测 ≥20 且死率 >50%，整轮弃权零写入。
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

NOW = datetime(2026, 9, 27, 12, 0, 0, tzinfo=timezone.utc)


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
        qihoo360_delist_dry_run=True,
        qihoo360_delist_miss_runs=2,
        qihoo360_delist_min_age_days=14,
        qihoo360_delist_probe_budget=50,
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
    detail_url: str | None = "https://baoku.360.cn/xtgj/1.html",
    category: str | None = "系统工具",
) -> StoreListing:
    async with db_factory() as session:
        listing = StoreListing(
            source="qihoo360",
            store_item_id=store_item_id,
            name=f"软件{store_item_id}",
            normalized_name=f"软件{store_item_id}",
            version_claimed="1.0.0.1",
            detail_url=detail_url,
            category=category,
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
    async def fake_verdict(listing, url, *, collector=None):
        return verdicts[listing.store_item_id]

    monkeypatch.setattr(runner, "_qihoo360_snapshot_detail_verdict", fake_verdict)


async def run_scan(
    db_factory,
    monkeypatch,
    settings,
    *,
    snapshot: set[str],
    excluded: set[str] | None = None,
    notify: bool = True,
) -> dict:
    # 扫描内部用真实 utcnow() 判断 init-tail 年龄，而 NOW 是硬编码锚点：
    # 不钉时钟，用例写完 14 天后 young 行自然"长大"越阈（2026-10-09 12:00 UTC
    # 实际发生过），沦为定时炸弹。扫描时钟必须跟随 NOW。
    monkeypatch.setattr(runner, "utcnow", lambda: NOW)
    async with db_factory() as session:
        stats = await runner._scan_qihoo360_snapshot_misses(
            session,
            snapshot_sids=snapshot,
            excluded_ids=excluded or set(),
            slug_by_category={"系统工具": "xtgj"},
            notify=notify,
            settings=settings,
        )
        await session.commit()
        return stats


@pytest.mark.asyncio
async def test_first_miss_alive_resets_with_exemption(db_factory, monkeypatch) -> None:
    """首缺席但详情页活着：不计数，盖 7 天豁免戳；豁免期内再缺席不再探测。"""
    await make_listing(db_factory, "Q1")
    patch_verdict(monkeypatch, {"Q1": "alive"})
    stats = await run_scan(db_factory, monkeypatch, make_settings(), snapshot=set())
    assert stats["probes"] == 1
    assert stats["reset"] == 1
    assert stats["incremented"] == 0
    async with db_factory() as session:
        listing = await session.scalar(select(StoreListing).where(StoreListing.store_item_id == "Q1"))
        assert "snap_miss_count" not in listing.raw_metadata
        assert "snap_miss_alive_at" in listing.raw_metadata

    stats2 = await run_scan(db_factory, monkeypatch, make_settings(), snapshot=set())
    assert stats2["probes"] == 0
    assert stats2["incremented"] == 0


@pytest.mark.asyncio
async def test_first_miss_client_error_counts_one(db_factory, monkeypatch) -> None:
    await make_listing(db_factory, "Q1")
    patch_verdict(monkeypatch, {"Q1": "dead"})
    stats = await run_scan(db_factory, monkeypatch, make_settings(), snapshot=set())
    assert stats["incremented"] == 1
    async with db_factory() as session:
        listing = await session.scalar(select(StoreListing).where(StoreListing.store_item_id == "Q1"))
        assert listing.raw_metadata["snap_miss_count"] == 1
        assert listing.is_active is True


@pytest.mark.asyncio
async def test_first_miss_inconclusive_holds_counter(db_factory, monkeypatch) -> None:
    """5xx/挑战/超时=证据不足：不计数也不豁免，下一轮再要裁决。"""
    await make_listing(db_factory, "Q1")
    patch_verdict(monkeypatch, {"Q1": "inconclusive"})
    stats = await run_scan(db_factory, monkeypatch, make_settings(), snapshot=set())
    assert stats["probes"] == 1
    assert stats["incremented"] == 0
    async with db_factory() as session:
        listing = await session.scalar(select(StoreListing).where(StoreListing.store_item_id == "Q1"))
        assert "snap_miss_count" not in listing.raw_metadata
        assert "snap_miss_alive_at" not in listing.raw_metadata


@pytest.mark.asyncio
async def test_threshold_dry_run_logs_only(db_factory, monkeypatch) -> None:
    """达到阈值 + 终裁确认死 + dry_run=True：只记日志，行与事件都不动。"""
    await make_listing(db_factory, "Q1", raw_metadata={"snap_miss_count": 1})
    patch_verdict(monkeypatch, {"Q1": "dead"})
    stats = await run_scan(db_factory, monkeypatch, make_settings(), snapshot=set())
    assert stats["confirmed_dead"] == 1
    assert stats["delisted"] == 0
    async with db_factory() as session:
        listing = await session.scalar(select(StoreListing).where(StoreListing.store_item_id == "Q1"))
        assert listing.is_active is True
        assert list((await session.scalars(select(DiscoveryEvent))).all()) == []


@pytest.mark.asyncio
async def test_threshold_real_delist_creates_event(db_factory, monkeypatch) -> None:
    """dry_run=False + notify 基线门开：置 inactive + STORE_DISAPPEARED。"""
    await make_listing(db_factory, "Q1", raw_metadata={"snap_miss_count": 1})
    patch_verdict(monkeypatch, {"Q1": "dead"})
    stats = await run_scan(
        db_factory, monkeypatch, make_settings(qihoo360_delist_dry_run=False), snapshot=set(), notify=True
    )
    assert stats["delisted"] == 1
    async with db_factory() as session:
        listing = await session.scalar(select(StoreListing).where(StoreListing.store_item_id == "Q1"))
        assert listing.is_active is False
        assert listing.raw_metadata.get("snap_miss_count") is None
        events = (await session.scalars(select(DiscoveryEvent))).all()
        assert len(events) == 1
        assert events[0].event_type == EventType.STORE_DISAPPEARED
        assert events[0].changed_fields == ["is_active"]


@pytest.mark.asyncio
async def test_delist_without_baseline_emits_no_event(db_factory, monkeypatch) -> None:
    """notify=False（baseline 未闭合）：行照样置 inactive，但不外发事件。"""
    await make_listing(db_factory, "Q1", raw_metadata={"snap_miss_count": 1})
    patch_verdict(monkeypatch, {"Q1": "dead"})
    stats = await run_scan(
        db_factory, monkeypatch, make_settings(qihoo360_delist_dry_run=False), snapshot=set(), notify=False
    )
    assert stats["delisted"] == 1
    assert stats["notifications"] == 0
    async with db_factory() as session:
        listing = await session.scalar(select(StoreListing).where(StoreListing.store_item_id == "Q1"))
        assert listing.is_active is False
        assert list((await session.scalars(select(DiscoveryEvent))).all()) == []


@pytest.mark.asyncio
async def test_alive_at_threshold_resets_counter(db_factory, monkeypatch) -> None:
    """终裁时详情页复活：清计数、盖豁免戳，绝不下架。"""
    await make_listing(db_factory, "Q1", raw_metadata={"snap_miss_count": 1})
    patch_verdict(monkeypatch, {"Q1": "alive"})
    stats = await run_scan(db_factory, monkeypatch, make_settings(), snapshot=set())
    assert stats["delisted"] == 0
    assert stats["reset"] == 1
    async with db_factory() as session:
        listing = await session.scalar(select(StoreListing).where(StoreListing.store_item_id == "Q1"))
        assert listing.is_active is True
        assert "snap_miss_count" not in listing.raw_metadata
        assert "snap_miss_alive_at" in listing.raw_metadata


@pytest.mark.asyncio
async def test_young_and_inactive_rows_skipped(db_factory, monkeypatch) -> None:
    """14 天内新行（first_seen 洪水帽窗口）与已休眠行都不进扫描。"""
    await make_listing(db_factory, "Q1", first_seen_days_ago=2)
    await make_listing(db_factory, "Q2", is_active=False)
    patch_verdict(monkeypatch, {"Q1": "dead", "Q2": "dead"})
    stats = await run_scan(db_factory, monkeypatch, make_settings(), snapshot=set())
    assert stats["incremented"] == 0
    assert stats["probes"] == 0


@pytest.mark.asyncio
async def test_present_rows_never_counted(db_factory, monkeypatch) -> None:
    """本轮快照看见了行永远不会成为缺席候选。"""
    await make_listing(db_factory, "Q1", raw_metadata={"snap_miss_count": 1})
    patch_verdict(monkeypatch, {"Q1": "dead"})
    stats = await run_scan(db_factory, monkeypatch, make_settings(), snapshot={"Q1"})
    assert stats["missing"] == 0
    async with db_factory() as session:
        listing = await session.scalar(select(StoreListing).where(StoreListing.store_item_id == "Q1"))
        assert listing.is_active is True
        assert listing.raw_metadata["snap_miss_count"] == 1


@pytest.mark.asyncio
async def test_excluded_sids_skipped(db_factory, monkeypatch) -> None:
    """排除表行（素材占位/榜单独有）不进缺席判定。"""
    await make_listing(db_factory, "Q1")
    patch_verdict(monkeypatch, {"Q1": "dead"})
    stats = await run_scan(db_factory, monkeypatch, make_settings(), snapshot=set(), excluded={"Q1"})
    assert stats["missing"] == 0
    assert stats["probes"] == 0


@pytest.mark.asyncio
async def test_breaker_mass_absence_writes_nothing(db_factory, monkeypatch) -> None:
    """熔断(a)：单轮缺席 >3% 活跃目录=疑似事故，整轮零探测零写入。"""
    for i in range(100):
        await make_listing(db_factory, f"Q{i:03d}")
    patch_verdict(monkeypatch, {f"Q{i:03d}": "dead" for i in range(100)})
    stats = await run_scan(db_factory, monkeypatch, make_settings(), snapshot={"Q000"})  # 99 absent = 99%
    assert stats["breaker_tripped"] == 1
    assert stats["probes"] == 0
    async with db_factory() as session:
        listing = await session.scalar(select(StoreListing).where(StoreListing.store_item_id == "Q001"))
        assert listing.is_active is True
        assert "snap_miss_count" not in listing.raw_metadata


@pytest.mark.asyncio
async def test_breaker_first_miss_dead_storm_writes_nothing(db_factory, monkeypatch) -> None:
    """熔断(b)：首缺席探测 ≥20 且死率 >50% = 09-08 详情风暴特征，整轮零写入。"""
    for i in range(21):
        await make_listing(db_factory, f"Q{i:03d}")
    patch_verdict(monkeypatch, {f"Q{i:03d}": "dead" for i in range(21)})
    stats = await run_scan(db_factory, monkeypatch, make_settings(), snapshot=set())
    assert stats["breaker_tripped"] == 1
    assert stats["probes"] == 21
    async with db_factory() as session:
        listing = await session.scalar(select(StoreListing).where(StoreListing.store_item_id == "Q000"))
        assert listing.is_active is True
        assert "snap_miss_count" not in listing.raw_metadata


@pytest.mark.asyncio
async def test_probe_budget_skips_without_counting(db_factory, monkeypatch) -> None:
    """预算外的首缺席行本轮不计（下轮再探测），确定性 sid 序。"""
    for i in range(4):
        await make_listing(db_factory, f"Q{i:03d}")
    patch_verdict(monkeypatch, {f"Q{i:03d}": "dead" for i in range(4)})
    stats = await run_scan(
        db_factory, monkeypatch, make_settings(qihoo360_delist_probe_budget=2), snapshot=set()
    )
    assert stats["probes"] == 2
    assert stats["probe_skipped"] == 2
    assert stats["incremented"] == 2
    async with db_factory() as session:
        rows = (await session.scalars(
            select(StoreListing).where(StoreListing.store_item_id.in_(["Q000", "Q001", "Q002", "Q003"]))
        )).all()
        marked = {row.store_item_id for row in rows if "snap_miss_count" in row.raw_metadata}
        assert marked == {"Q000", "Q001"}  # sid 序前 2 个


@pytest.mark.asyncio
async def test_no_url_rows_hold_without_counting(db_factory, monkeypatch) -> None:
    """无详情 URL 且类目无法重建 slug：hold 不计数（URL 恢复任务回填后自然恢复处理）。"""
    await make_listing(db_factory, "Q1", detail_url=None, category=None)
    patch_verdict(monkeypatch, {"Q1": "dead"})
    stats = await run_scan(db_factory, monkeypatch, make_settings(), snapshot=set())
    assert stats["no_url"] == 1
    assert stats["probes"] == 0
    assert stats["incremented"] == 0
