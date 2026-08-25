# Chain consolidation for two-phase version announcements (v7).
#
# A coarse list-page announcement (22.41 -> 22.51) followed by the detail
# confirmation (22.51.0.0 -> 22.52.0.0) used to leave BOTH events in the feed,
# the first looking stale forever. The collapse helper retracts the completed
# intermediate event and adopts its starting point.
from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models import Base, DiscoveryEvent, EventType, NotificationOutbox, StoreListing
from app.services.collector_runner import _collapse_superseded_chain


@pytest.fixture()
async def session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s
    await engine.dispose()


async def _listing(session):
    listing = StoreListing(
        source="tencent",
        store_item_id="QQL",
        name="QQ音乐",
        normalized_name="qqyinle",
        content_fingerprint="fp-x",
    )
    session.add(listing)
    await session.flush()
    return listing


async def _event(session, listing, old: str, new: str) -> DiscoveryEvent:
    ev = DiscoveryEvent(
        listing_id=listing.id,
        event_type=EventType.STORE_VERSION_CHANGED,
        old_version=old,
        new_version=new,
        changed_fields=["version_claimed"],
    )
    session.add(ev)
    await session.flush()
    return ev


async def test_coarse_intermediate_is_collapsed(session) -> None:
    listing = await _listing(session)
    coarse = await _event(session, listing, "22.41", "22.51")

    merged = await _collapse_superseded_chain(session, listing, "22.51.0.0")

    # the completed intermediate is retracted; its start is adopted
    assert merged == "22.41"
    remaining = (await session.execute(select(DiscoveryEvent))).scalars().all()
    assert remaining == []


async def test_unrelated_history_is_untouched(session) -> None:
    listing = await _listing(session)
    kept = await _event(session, listing, "20.9", "21.0")

    merged = await _collapse_superseded_chain(session, listing, "22.51.0.0")

    assert merged == "22.51.0.0"
    still_there = (await session.execute(select(DiscoveryEvent))).scalars().all()
    assert [e.id for e in still_there] == [kept.id]


async def test_realistic_flow_leaves_single_consolidated_event(session) -> None:
    # step 1: coarse list-page announcement exists in history
    listing = await _listing(session)
    await _event(session, listing, "22.41", "22.51")

    # step 2: detail confirmation arrives -> collapse retracts the coarse one
    merged_old = await _collapse_superseded_chain(session, listing, "22.51.0.0")
    assert merged_old == "22.41"

    # step 3: the upsert records the confirmed event with the adopted start
    await _event(session, listing, merged_old, "22.52.0.0")

    events = (await session.execute(
        select(DiscoveryEvent).order_by(DiscoveryEvent.created_at)
    )).scalars().all()
    assert [(e.old_version, e.new_version) for e in events] == [
        ("22.41", "22.52.0.0"),
    ]


async def test_collapse_detaches_notified_outbox_rows(session) -> None:
    """Collapsing an announced event must not break on deliverable refs."""
    listing = await _listing(session)
    coarse = await _event(session, listing, "22.41", "22.51")
    outbox = NotificationOutbox(
        event_id=coarse.id,
        workspace_id=list(getattr(coarse, "id", None)) and None,
        channel_key="feishu:test",
        channel="feishu",
        payload_json={"title": "sent"},
    )
    session.add(outbox)
    await session.flush()

    merged = await _collapse_superseded_chain(session, listing, "22.51.0.0")
    assert merged == "22.41"
    # the deliverable reference was detached, not left dangling
    remaining = (await session.execute(select(NotificationOutbox))).scalars().all()
    assert len(remaining) == 1
    assert remaining[0].event_id is None
    assert (await session.execute(select(DiscoveryEvent))).scalars().all() == []
