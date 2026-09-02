# Deferred STORE_FIRST_SEEN regression: a listing first observed on a coarse
# list page (no detail proof) is created silently (soft-404 guard) and must be
# announced exactly once — on the first pass that observes a detail-verified
# payload. Before the fix this pass took the fingerprint-equal early return
# and the announcement was lost forever (qihoo360: 321 rows added 8/29, 319
# detail-verified, zero STORE_FIRST_SEEN emitted).
from __future__ import annotations

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.collectors.base import CollectedItem
from app.models import Base, DiscoveryEvent, EventType, SourceState, StoreListing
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


def _coarse(version: str) -> CollectedItem:
    return CollectedItem(
        source="qihoo360",
        store_item_id="2000001234",
        name="演示软件",
        version_claimed=version,
        category="1",
        detail_url="https://baoku.360.cn/soft/show/appid/2000001234",
    )


def _verified(version: str) -> CollectedItem:
    return CollectedItem(
        source="qihoo360",
        store_item_id="2000001234",
        name="演示软件",
        version_claimed=version,
        category="1",
        detail_url="https://baoku.360.cn/soft/show/appid/2000001234",
        raw_metadata={"detail_verified": True},
    )


async def _first_seen_count(session, listing) -> int:
    return int(
        (
            await session.execute(
                select(func.count())
                .select_from(DiscoveryEvent)
                .where(
                    DiscoveryEvent.listing_id == listing.id,
                    DiscoveryEvent.event_type == EventType.STORE_FIRST_SEEN,
                )
            )
        ).scalar()
        or 0
    )


async def _seed_baseline(session, source: str) -> None:
    """Catalog baseline: the initial full walk completed BEFORE this test's
    rows appear (rows inside that walk are known products, not new software)."""
    session.add(SourceState(source=source, baseline_completed_at=__import__("datetime").datetime.now(__import__("datetime").timezone.utc) - __import__("datetime").timedelta(days=1)))
    await session.flush()


async def test_coarse_first_then_verified_announces_once(session) -> None:
    await _seed_baseline(session, "qihoo360")
    outcome = await _upsert_item(session, _coarse("1.106.3"), notify=False)
    listing = await session.scalar(select(StoreListing).where(StoreListing.source == "qihoo360"))
    assert listing is not None
    assert outcome.status == "new"
    assert listing.detail_verified_at is None
    assert await _first_seen_count(session, listing) == 0

    # Verified detail pass with an unchanged fingerprint: before the fix this
    # returned "unchanged" and the deferred announcement never happened.
    outcome = await _upsert_item(session, _verified("1.106.3"), notify=True)
    assert outcome.status == "new"
    listing = await session.scalar(select(StoreListing).where(StoreListing.source == "qihoo360"))
    assert listing.detail_verified_at is not None
    assert await _first_seen_count(session, listing) == 1
    event = await session.scalar(select(DiscoveryEvent))
    assert event.event_type is EventType.STORE_FIRST_SEEN
    assert event.new_version == "1.106.3"

    # Repeated verified observation must not duplicate the announcement.
    await _upsert_item(session, _verified("1.106.3"), notify=True)
    assert await _first_seen_count(session, listing) == 1


async def test_legacy_row_first_verified_does_not_announce(session) -> None:
    """Catalog-backfill rows (first seen inside the initial full walk, i.e.
    before baseline_completed_at) are not 'new software': the first
    verification sweep must not flood the feed by re-discovering the legacy
    catalog (56k rows all carry first_seen_at on the rebuild day)."""
    from datetime import datetime, timedelta, timezone

    baseline = datetime.now(timezone.utc) - timedelta(days=30)
    session.add(SourceState(source="qihoo360", baseline_completed_at=baseline))
    await session.flush()

    outcome = await _upsert_item(session, _coarse("1.0.0.1"), notify=False)
    listing = await session.scalar(select(StoreListing).where(StoreListing.source == "qihoo360"))
    assert listing is not None
    # The row appeared inside the initial walk (before the walk completed,
    # when baseline_completed_at was recorded).
    listing.first_seen_at = baseline - timedelta(seconds=30)
    await session.flush()

    outcome = await _upsert_item(session, _verified("1.0.0.1"), notify=True)
    assert outcome.status == "unchanged"
    assert await _first_seen_count(session, listing) == 0
    assert listing.raw_metadata.get("first_seen_announced") is True

    # A later pass must not reconsider it either.
    await _upsert_item(session, _verified("1.0.0.1"), notify=True)
    assert await _first_seen_count(session, listing) == 0


async def test_without_baseline_nothing_announces(session) -> None:
    """No baseline yet (catalog still backfilling): no row is established as
    known, so the deferred path stays silent rather than guessing."""
    outcome = await _upsert_item(session, _coarse("3.2.1.0"), notify=False)
    listing = await session.scalar(select(StoreListing).where(StoreListing.source == "qihoo360"))
    assert listing is not None

    outcome = await _upsert_item(session, _verified("3.2.1.0"), notify=True)
    assert outcome.status == "unchanged"
    assert await _first_seen_count(session, listing) == 0


async def test_new_row_with_detail_verified_announces_on_create(session) -> None:
    """The direct-verified path (first sighting with detail proof) still
    announces once and is not re-announced by the deferred path."""
    outcome = await _upsert_item(session, _verified("2.0.0.1"), notify=True)
    listing = await session.scalar(select(StoreListing).where(StoreListing.source == "qihoo360"))
    assert outcome.status == "new"
    assert await _first_seen_count(session, listing) == 1

    await _upsert_item(session, _verified("2.0.0.1"), notify=True)
    assert await _first_seen_count(session, listing) == 1
