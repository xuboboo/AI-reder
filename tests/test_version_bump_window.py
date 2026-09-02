# Version-bump confirmation window (anti-flap) regression tests.
#
# A single observation of a higher version must NOT announce immediately:
# stores frequently publish-then-rollback (Tencent / 微信输入法 2.1.1.9 ->
# 2.1.1.8 overnight). Round-trip test: 2.1.1.8 -> 2.1.1.9 -> 2.1.1.8 must
# leave ZERO version-update events, while a stable two-sighting upgrade
# announces exactly ONE event with the pre-bump old version.
from __future__ import annotations

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.collectors.base import CollectedItem
from app.models import Base, DiscoveryEvent, StoreListing
from app.services.collector_runner import _upsert_item


@pytest.fixture()
async def session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s
    await engine.dispose()


def _item(version: str) -> CollectedItem:
    return CollectedItem(
        source="tencent",
        store_item_id="34454",
        name="微信输入法",
        version_claimed=version,
        category="2",
    )


async def _count_events(session, listing) -> int:
    return int(
        (
            await session.execute(
                select(func.count()).select_from(DiscoveryEvent).where(DiscoveryEvent.listing_id == listing.id)
            )
        ).scalar()
        or 0
    )


async def test_publish_then_rollback_stays_silent(session) -> None:
    await _upsert_item(session, _item("2.1.1.8"), notify=True)
    listing = await session.scalar(select(StoreListing).where(StoreListing.source == "tencent"))
    assert listing is not None and listing.version_claimed == "2.1.1.8"
    assert await _count_events(session, listing) == 0

    # First sighting of 2.1.1.9: held on the shelf — no event, and the
    # displayed version stays on the trusted old build until confirmed.
    await _upsert_item(session, _item("2.1.1.9"), notify=True)
    await session.refresh(listing)
    assert listing.version_claimed == "2.1.1.8"
    assert listing.pending_version_bump is not None
    assert await _count_events(session, listing) == 0

    # Rollback to 2.1.1.8 inside the window: silently consumed, state clean.
    await _upsert_item(session, _item("2.1.1.8"), notify=True)
    await session.refresh(listing)
    assert listing.version_claimed == "2.1.1.8"
    assert listing.pending_version_bump is None
    assert await _count_events(session, listing) == 0


async def test_two_sightings_announce_once(session) -> None:
    await _upsert_item(session, _item("2.1.1.8"), notify=True)

    # First sighting of 2.1.1.9: hold.
    await _upsert_item(session, _item("2.1.1.9"), notify=True)
    assert await _count_events(session, await session.scalar(select(StoreListing))) == 0

    # Stable second sighting: exactly one announce, old = 2.1.1.8.
    await _upsert_item(session, _item("2.1.1.9"), notify=True)
    listing = await session.scalar(select(StoreListing).where(StoreListing.source == "tencent"))
    assert await _count_events(session, listing) == 1
    event = await session.scalar(select(DiscoveryEvent))
    assert event.old_version == "2.1.1.8"
    assert event.new_version == "2.1.1.9"
    assert listing.pending_version_bump is None
