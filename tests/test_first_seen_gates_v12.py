# 首见播报整改回归（v12，审计 D1/D2/D16/D18）。
#
# D1  死链新软件静默：luban 列表永不下架死 id，"列表存续"对死 id 无鉴别力；
#     两轮确认死链的行在存续窗口到期后静默归档（不再以"新软件"名义外发），
#     tencent_announce_dead_first_seen=True 时保留旧行为（照播）。
# D2  同产品多 sid 去重：同 source+normalized_name 窗口内已有首见事件 →
#     后续 sid 静默归档并记 first_seen_duplicate_of；跨源不互查。
# D16 window_deferred 行被持久化通道放行（墙钟门兜底）。
# D18 baseline 未闭合（notify=False）期间不推进播报状态。
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.models import (
    Base,
    DiscoveryEvent,
    EventType,
    SourceState,
    StoreListing,
)
from app.services import collector_runner
from app.services.collector_runner import (
    _deferred_first_seen,
    _persistence_first_seen,
)

NOW = datetime.now(timezone.utc)


@pytest.fixture()
async def session():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s
    await engine.dispose()


@pytest.fixture(autouse=True)
def _fast_window(monkeypatch):
    """持久化窗口缩到 4h（.env 生产值），测试行一律出生 ≥10h。"""
    monkeypatch.setattr(
        collector_runner.settings, "tencent_first_seen_list_persistence_hours", 4
    )


async def _seed_baseline(session, source: str, *, days_ago: int = 30) -> None:
    session.add(
        SourceState(
            source=source,
            baseline_completed_at=NOW - timedelta(days=days_ago),
        )
    )
    await session.flush()


async def _seed_listing(
    session,
    sid: str,
    *,
    name: str = "测试软件",
    source: str = "tencent",
    first_seen: datetime | None = None,
    dead: bool = False,
    deferred: bool = False,
    anchor_days_ago: int | None = None,
) -> StoreListing:
    meta: dict = {"first_seen_hold": True, "luban": "true"}
    if dead:
        meta["tencent_dead_detail"] = (NOW - timedelta(hours=1)).isoformat()
    if deferred:
        meta["first_seen_window_deferred"] = True
    if anchor_days_ago is not None:
        meta["first_seen_baseline"] = (NOW - timedelta(days=anchor_days_ago)).isoformat()
    listing = StoreListing(
        source=source,
        store_item_id=sid,
        name=name,
        normalized_name=name,
        content_fingerprint=f"fp-{sid}",
        version_claimed="1.0.0",
        detail_url=None if dead else f"https://pc.qq.com/detail/1/detail_{sid}.html",
        first_seen_at=first_seen or (NOW - timedelta(hours=10)),
        last_seen_at=NOW,
        raw_metadata=meta,
    )
    session.add(listing)
    await session.flush()
    return listing


async def _add_first_seen_event(session, listing: StoreListing) -> None:
    session.add(
        DiscoveryEvent(
            listing_id=listing.id,
            event_type=EventType.STORE_FIRST_SEEN,
            new_version=listing.version_claimed,
            changed_fields=["version_claimed"],
            created_at=NOW,
        )
    )
    await session.flush()


async def _first_seen_total(session) -> int:
    return int(
        (
            await session.execute(
                select(func.count()).select_from(DiscoveryEvent).where(
                    DiscoveryEvent.event_type == EventType.STORE_FIRST_SEEN
                )
            )
        ).scalar()
        or 0
    )


# ---------------------------------------------------------------------------
# D1：死链行静默归档 / 开关保留播报
# ---------------------------------------------------------------------------


async def test_d1_dead_row_silenced(session, monkeypatch):
    await _seed_baseline(session, "tencent")
    listing = await _seed_listing(session, "62099", dead=True)
    monkeypatch.setattr(collector_runner.settings, "tencent_announce_dead_first_seen", False)

    announced, _ = await _persistence_first_seen(session, listing, None)

    assert announced is False
    assert listing.raw_metadata.get("first_seen_announced") is True
    assert "first_seen_dead_silenced_at" in listing.raw_metadata
    assert "first_seen_hold" not in listing.raw_metadata
    assert await _first_seen_total(session) == 0


async def test_d1_announce_dead_flag_keeps_old_behavior(session, monkeypatch):
    await _seed_baseline(session, "tencent")
    listing = await _seed_listing(session, "62099", dead=True)
    monkeypatch.setattr(collector_runner.settings, "tencent_announce_dead_first_seen", True)

    announced, _ = await _persistence_first_seen(session, listing, None)

    assert announced is True
    assert await _first_seen_total(session) == 1


# ---------------------------------------------------------------------------
# D16：window_deferred 行经持久化通道补播（墙钟已过 init 窗口）
# ---------------------------------------------------------------------------


async def test_d16_deferred_row_announces_via_persistence(session, monkeypatch):
    monkeypatch.setattr(collector_runner.settings, "first_seen_window_deferred", True)
    await _seed_baseline(session, "tencent")
    # anchor=6 天前，出生=3 天前：出生已在 anchor+48h 窗口之外（持久化
    # 通道的 init-tail 门放行），而 deferred 墙钟门（同值比较）也已过——
    # 两个门都应放行，最终经 _deferred_first_seen 播报。
    listing = await _seed_listing(
        session,
        "61608",
        first_seen=NOW - timedelta(days=3),
        deferred=True,
        anchor_days_ago=6,
    )

    announced, _ = await _persistence_first_seen(session, listing, None)

    assert announced is True
    assert await _first_seen_total(session) == 1
    assert listing.raw_metadata.get("first_seen_announced") is True
    assert "first_seen_window_deferred" not in listing.raw_metadata


# ---------------------------------------------------------------------------
# D2：跨 sid 同产品去重
# ---------------------------------------------------------------------------


async def test_d2_same_name_second_sid_silenced(session):
    await _seed_baseline(session, "tencent")
    first = await _seed_listing(session, "30015", name="王者荣耀助手")
    second = await _seed_listing(
        session, "62025", name="王者荣耀助手", first_seen=NOW - timedelta(hours=2)
    )
    await _add_first_seen_event(session, first)

    announced, _ = await _deferred_first_seen(session, second, None)

    assert announced is False
    assert second.raw_metadata.get("first_seen_duplicate_of") == first.id
    assert second.raw_metadata.get("first_seen_announced") is True
    assert await _first_seen_total(session) == 1


async def test_d2_distinct_name_and_cross_source_not_deduped(session):
    await _seed_baseline(session, "tencent")
    first = await _seed_listing(session, "30015", name="王者荣耀助手")
    other = await _seed_listing(
        session, "70001", name="别的软件", first_seen=NOW - timedelta(hours=2)
    )
    await _add_first_seen_event(session, first)

    announced, _ = await _deferred_first_seen(session, other, None)

    assert announced is True
    assert await _first_seen_total(session) == 2


async def test_d2_empty_name_never_deduped(session):
    await _seed_baseline(session, "tencent")
    first = await _seed_listing(session, "30015", name="")
    second = await _seed_listing(
        session, "62025", name="", first_seen=NOW - timedelta(hours=2)
    )
    await _add_first_seen_event(session, first)

    announced, _ = await _deferred_first_seen(session, second, None)

    assert announced is True  # 身份证据不足时宁可多播不可漏播


# ---------------------------------------------------------------------------
# D18：notify=False 不推进播报状态（通过 _upsert_item 的创建/追补路径）
# ---------------------------------------------------------------------------


async def test_d18_hold_row_not_advanced_without_notify(session, monkeypatch):
    from app.services.collector_runner import _upsert_item
    from app.collectors.base import CollectedItem

    await _seed_baseline(session, "qihoo360")
    monkeypatch.setattr(
        collector_runner.settings, "first_seen_dedupe_window_days", 180
    )
    # 先以 notify=False 建行（软 404 门 → hold）
    coarse = CollectedItem(
        source="qihoo360",
        store_item_id="2000001234",
        name="独立产品甲",
        version_claimed="1.0.0",
        category="1",
        detail_url="https://baoku.360.cn/soft/show/appid/2000001234",
    )
    await _upsert_item(session, coarse, notify=False)
    listing = await session.scalar(
        select(StoreListing).where(StoreListing.store_item_id == "2000001234")
    )
    assert listing.raw_metadata.get("first_seen_hold") is True

    # notify=False 的 verified pass：不得完成播报（事件数保持 0，hold 保持）
    verified = CollectedItem(
        source="qihoo360",
        store_item_id="2000001234",
        name="独立产品甲",
        version_claimed="1.0.0",
        category="1",
        detail_url="https://baoku.360.cn/soft/show/appid/2000001234",
        raw_metadata={"detail_verified": True},
    )
    await _upsert_item(session, verified, notify=False)
    listing = await session.scalar(
        select(StoreListing).where(StoreListing.store_item_id == "2000001234")
    )
    assert await _first_seen_total(session) == 0
    assert listing.raw_metadata.get("first_seen_announced") is not True

    # notify=True 的下一 pass 正常播报
    await _upsert_item(session, verified, notify=True)
    assert await _first_seen_total(session) == 1
