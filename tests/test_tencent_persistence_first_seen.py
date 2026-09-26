# Tencent list-persistence first-seen evidence (P3) regression tests.
#
# A row born without detail proof (pc.qq.com soft-404 shells; the dead-link
# flow nulls its link after two rounds) used to sit unannounced forever —
# real products (扣子 61599, 豆包工作 62065) among them. P3: when the row is
# STILL on the luban list tencent_first_seen_list_persistence_hours (9)
# after first_seen, the walk itself is the evidence and STORE_FIRST_SEEN
# announces on list data. Guards verified here:
#   creation without detail proof stamps first_seen_hold (candidate state);
#   before the window -> silent, hold kept;
#   after the window -> event created once, hold cleared;
#   init-tail rows (anchor-pinned at creation) NEVER qualify — announcing
#   the 1,104-row baseline backlog would be a flood, not a feature;
#   other sources are untouched by the re-offer.
# Harness mirrors tests/test_tencent_dead_link_v11.py: per-file in-memory
# sqlite session + _upsert_item, fully offline.
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.collectors.base import CollectedItem
from app.models import Base, DiscoveryEvent, EventType, SourceState, StoreListing
from app.services.collector_runner import _upsert_item

BASELINE = datetime(2026, 9, 1, 8, 0, tzinfo=timezone.utc)


@pytest.fixture()
async def session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        s.add(SourceState(source="tencent", baseline_completed_at=BASELINE))
        await s.flush()
        yield s
    await engine.dispose()


DETAIL_URL = "https://pc.qq.com/detail/5/detail_62065.html"


def _list_item(store_item_id: str = "62065", name: str = "豆包工作") -> CollectedItem:
    """List-only payload (no detail proof) — the luban walk's shape."""
    return CollectedItem(
        source="tencent",
        store_item_id=store_item_id,
        name=name,
        version_claimed="1.2.0.8",
        description="列表 fe 短介",
        detail_url=DETAIL_URL,
        raw_metadata={"luban": True},
    )


async def _persist_and_refresh(session, item) -> StoreListing:
    await _upsert_item(session, item, notify=True)
    await session.flush()
    return await session.scalar(
        select(StoreListing).where(StoreListing.store_item_id == item.store_item_id)
    )


async def _first_seen_events(session) -> list[DiscoveryEvent]:
    rows = (
        await session.scalars(
            select(DiscoveryEvent).where(
                DiscoveryEvent.event_type == EventType.STORE_FIRST_SEEN
            )
        )
    ).all()
    return list(rows)


async def test_creation_without_detail_proof_stamps_hold(session) -> None:
    listing = await _persist_and_refresh(session, _list_item())
    assert listing.raw_metadata.get("first_seen_hold") is True
    assert listing.raw_metadata.get("first_seen_announced") is None
    # Creation-time anchor pinned from the source baseline: the init-tail
    # classification of later passes keys on THIS value, not the current one.
    assert listing.raw_metadata.get("first_seen_baseline") is not None
    assert await _first_seen_events(session) == []


async def test_persistence_before_window_stays_silent(session) -> None:
    listing = await _persist_and_refresh(session, _list_item())
    # Second round: still on the list but younger than the 9h window.
    await _persist_and_refresh(session, _list_item())
    await session.refresh(listing)
    assert listing.raw_metadata.get("first_seen_hold") is True
    assert await _first_seen_events(session) == []


async def test_persistence_after_window_announces_once(session) -> None:
    listing = await _persist_and_refresh(session, _list_item())
    # Backdate to past the persistence window, then re-observe on the list.
    listing.first_seen_at = datetime.now(timezone.utc) - timedelta(hours=10)
    await session.flush()

    await _persist_and_refresh(session, _list_item())
    await session.refresh(listing)
    events = await _first_seen_events(session)
    assert len(events) == 1
    assert events[0].new_version == "1.2.0.8"
    assert listing.raw_metadata.get("first_seen_hold") is None
    assert listing.raw_metadata.get("first_seen_announced") is True

    # Third round: announced rows never re-announce.
    await _persist_and_refresh(session, _list_item())
    assert len(await _first_seen_events(session)) == 1


async def test_init_tail_backlog_never_announces(session) -> None:
    # A baseline-era row (born inside the walk that introduced it): the
    # creation anchor classifies it as catalog bulk. The persistence re-offer
    # must stay silent for it no matter how long it stays on the list —
    # re-offering the 1,104-row backlog would be a flood, not a feature.
    listing = await _persist_and_refresh(session, _list_item(store_item_id="59900", name="超级兔子人手机版"))
    # Simulate the backlog row: born one hour into the baseline walk, still
    # on the list 25 days later. The anchor (pinned at creation) is what
    # keeps it classified as init-tail.
    listing.first_seen_at = BASELINE + timedelta(hours=1)
    await session.flush()

    await _persist_and_refresh(session, _list_item(store_item_id="59900", name="超级兔子人手机版"))
    await session.refresh(listing)
    assert await _first_seen_events(session) == []
    assert listing.raw_metadata.get("first_seen_announced") is None


async def test_other_sources_never_persist_announce(session) -> None:
    # The re-offer is tencent-scoped: a qihoo360 held row of the same age
    # stays silent (its own announce rules are unchanged).
    item = _list_item(store_item_id="102014046", name="360 安全卫士")
    item.source = "qihoo360"
    listing = await _persist_and_refresh(session, item)
    listing.first_seen_at = datetime.now(timezone.utc) - timedelta(days=30)
    await session.flush()

    item2 = _list_item(store_item_id="102014046", name="360 安全卫士")
    item2.source = "qihoo360"
    await _persist_and_refresh(session, item2)
    await session.refresh(listing)
    assert await _first_seen_events(session) == []
    assert listing.raw_metadata.get("first_seen_hold") is True
