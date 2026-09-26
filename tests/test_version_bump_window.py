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
from app.models import Base, DiscoveryEvent, EventType, StoreListing
from app.services import collector_runner as cr
from app.services.collector_runner import DETAIL_RECHECK_ASAP, _upsert_item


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


def _detail_item(version: str) -> CollectedItem:
    """Detail-lane observation: carries the `detail_verified` stamp the
    tencent/qihoo360 collectors and both recheck lanes attach."""
    return CollectedItem(
        source="tencent",
        store_item_id="34454",
        name="微信输入法",
        version_claimed=version,
        category="2",
        detail_url="https://pc.qq.com/detail/34454.html",
        raw_metadata={"detail_verified": True},
    )


def _coarse_item(version: str) -> CollectedItem:
    """List-lane observation: coarse version, no detail-page proof."""
    return CollectedItem(
        source="tencent",
        store_item_id="34454",
        name="微信输入法",
        version_claimed=version,
        category="2",
        detail_url="https://pc.qq.com/detail/34454.html",
    )


async def _commit_upsert(session, item):
    outcome = await _upsert_item(session, item, notify=True)
    await session.commit()  # run_collector commits per item
    return outcome


async def test_detail_lane_second_sighting_announces(session) -> None:
    """The detail lane is where build-level updates come from, and it must
    still announce on the second sighting.

    Regression: the first sighting resets the rotation stamp so the candidate
    is re-checked fast. While that reset cleared detail_verified_at to NULL,
    _first_build_reveal() read the same NULL as "never detail-verified" and
    adopted the candidate silently — every detail-observed version update was
    swallowed (no event, no notification, bump stuck on the shelf forever).
    """
    await _commit_upsert(session, _detail_item("2.1.1.8"))
    listing = await session.scalar(select(StoreListing).where(StoreListing.source == "tencent"))

    await _commit_upsert(session, _detail_item("2.1.1.9"))
    await session.refresh(listing)
    assert listing.version_claimed == "2.1.1.8"
    assert listing.pending_version_bump is not None

    await _commit_upsert(session, _detail_item("2.1.1.9"))
    await session.refresh(listing)
    assert listing.version_claimed == "2.1.1.9"
    assert listing.pending_version_bump is None
    event = await session.scalar(
        select(DiscoveryEvent).where(DiscoveryEvent.event_type == EventType.STORE_VERSION_CHANGED)
    )
    assert event is not None
    assert (event.old_version, event.new_version) == ("2.1.1.8", "2.1.1.9")


async def test_coarse_list_observations_do_not_cancel_held_bump(session) -> None:
    """A coarse list payload says nothing about the held build.

    Regression: the rollback guard compared the STORED version with the
    pre-bump build — a tautology while a bump is held — so two repeats of any
    payload (e.g. the hourly coarse list crawl) cancelled the candidate and
    the genuine upgrade never announced.
    """
    await _commit_upsert(session, _detail_item("2.1.1.8"))
    listing = await session.scalar(select(StoreListing).where(StoreListing.source == "tencent"))
    await _commit_upsert(session, _detail_item("2.1.1.9"))
    await session.refresh(listing)
    assert listing.pending_version_bump is not None

    for _ in range(3):
        await _commit_upsert(session, _coarse_item("2.1"))
    await session.refresh(listing)
    assert listing.pending_version_bump is not None, "coarse list crawl cancelled the candidate"

    await _commit_upsert(session, _detail_item("2.1.1.9"))
    await session.refresh(listing)
    assert listing.version_claimed == "2.1.1.9"
    assert await _count_events(session, listing) >= 1
    event = await session.scalar(
        select(DiscoveryEvent).where(DiscoveryEvent.event_type == EventType.STORE_VERSION_CHANGED)
    )
    assert event is not None and event.new_version == "2.1.1.9"


async def test_versionless_observation_keeps_held_bump(session) -> None:
    """baoku list pages carry no version at all; such a run must neither
    consume the candidate as a rollback nor drop it as superseded."""
    await _commit_upsert(session, _detail_item("2.1.1.8"))
    listing = await session.scalar(select(StoreListing).where(StoreListing.source == "tencent"))
    await _commit_upsert(session, _detail_item("2.1.1.9"))
    await session.refresh(listing)
    held = listing.pending_version_bump
    assert held is not None

    versionless = _coarse_item("2.1.1.8")
    versionless.version_claimed = None
    versionless.description = "列表页描述变了"
    await _commit_upsert(session, versionless)
    await session.refresh(listing)
    assert listing.pending_version_bump == held


async def test_rollback_unpins_rotation_stamp_on_fast_path(session) -> None:
    """Consuming a held candidate must release the rotation head pin.

    Arming pins the row at the head of the FIFO detail rotation
    (DETAIL_RECHECK_ASAP) so the next poll confirms the candidate fast. When
    the candidate is consumed as a rollback on the fast path (identical
    coarse payload), the pin must be released even though the pass carried
    no detail proof — otherwise the row keeps winning poll slots forever.
    """
    await _commit_upsert(session, _coarse_item("2.1.1.8"))
    listing = await session.scalar(select(StoreListing).where(StoreListing.source == "tencent"))
    await _commit_upsert(session, _coarse_item("2.1.1.9"))
    await session.refresh(listing)
    assert listing.pending_version_bump is not None
    assert cr.ensure_utc(listing.detail_verified_at) == DETAIL_RECHECK_ASAP

    await _commit_upsert(session, _coarse_item("2.1.1.8"))
    await session.refresh(listing)
    assert listing.pending_version_bump is None
    assert cr.ensure_utc(listing.detail_verified_at) != DETAIL_RECHECK_ASAP


async def test_rollback_unpins_rotation_stamp_on_changed_path(session) -> None:
    """Same un-pin when the rollback arrives alongside an unrelated coarse
    field change: the fingerprint mismatch routes the pass through the
    changed path, whose rollback consumption site must also un-pin."""
    await _commit_upsert(session, _coarse_item("2.1.1.8"))
    listing = await session.scalar(select(StoreListing).where(StoreListing.source == "tencent"))
    await _commit_upsert(session, _coarse_item("2.1.1.9"))
    await session.refresh(listing)
    assert listing.pending_version_bump is not None
    assert cr.ensure_utc(listing.detail_verified_at) == DETAIL_RECHECK_ASAP

    rolled_back = _coarse_item("2.1.1.8")
    rolled_back.category = "9"
    await _commit_upsert(session, rolled_back)
    await session.refresh(listing)
    assert listing.pending_version_bump is None
    assert cr.ensure_utc(listing.detail_verified_at) != DETAIL_RECHECK_ASAP
