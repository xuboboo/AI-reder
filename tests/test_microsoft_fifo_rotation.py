# Regression tests for the microsoft strict-FIFO detail-poll rotation.
#
# The legacy ordering pinned ~99% of the poll budget on two fixed head
# classes (measured 2026-09-26): ever-updated rows (all-time version-event
# count, no recency window) and null-version rows — the short-version
# boolean key sorts NULLS FIRST on PostgreSQL, so rows without a version
# (XP ids the fallback can rarely resolve, displaycatalog products without
# packages) squatted the head while never gaining a version. Roughly 7,900
# enrichments across 3 runs covered only 3,381 distinct rows.
#
# NOTE: the NULLS FIRST head-pinning is PostgreSQL-specific (SQLite sorts
# NULLs last on DESC), so the legacy branch below cannot reproduce that
# half of the starvation on the SQLite test database. These tests lock the
# BRANCH SELECTION: flag on -> pure FIFO; flag off -> legacy keys, which
# also guards the .env rollback switch.
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models import Base, DiscoveryEvent, EventType, StoreListing
from app.services import collector_runner as cr


@pytest.fixture()
async def session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s
    await engine.dispose()


def _listing(sid: str, name: str, verified_days_ago: int | None, version: str | None) -> StoreListing:
    verified = (
        datetime.now(timezone.utc) - timedelta(days=verified_days_ago)
        if verified_days_ago is not None
        else None
    )
    return StoreListing(
        source="microsoft",
        store_item_id=sid,
        name=name,
        normalized_name=name.lower(),
        version_claimed=version,
        detail_url=f"https://apps.microsoft.com/detail/{sid}",
        content_fingerprint=f"fp-{sid}",
        detail_verified_at=verified,
    )


async def _seed(session):
    head = _listing("9head000000", "HeadApp", 0, "1.2.3.4")        # verified today, hot updater
    old_tail = _listing("9tail000000", "OldTail", 10, "1.0.0")     # verified 10 days ago
    never = _listing("9never00000", "NeverVerified", None, "1.0.0")  # never verified
    null_ver = _listing("9null000000", "NoVersion", 5, None)       # verified, still no version
    session.add_all([head, old_tail, never, null_ver])
    await session.flush()
    for _ in range(5):
        session.add(DiscoveryEvent(listing_id=head.id, event_type=EventType.STORE_VERSION_CHANGED))
    await session.flush()
    return head, old_tail, never, null_ver


async def _poll_order(session, monkeypatch, *, strict: bool) -> list[str]:
    monkeypatch.setattr(cr.settings, "microsoft_poll_strict_fifo", strict)
    update_counts = (
        select(DiscoveryEvent.listing_id, func.count().label("cnt"))
        .where(DiscoveryEvent.event_type == EventType.STORE_VERSION_CHANGED)
        .group_by(DiscoveryEvent.listing_id)
        .subquery()
    )
    stmt = (
        select(StoreListing.store_item_id)
        .outerjoin(update_counts, update_counts.c.listing_id == StoreListing.id)
        .order_by(*cr._poll_rotation_ordering("microsoft", update_counts))
    )
    return [row[0] for row in (await session.execute(stmt))]


async def test_strict_fifo_orders_by_longest_unverified(session, monkeypatch) -> None:
    await _seed(session)
    # Pure oldest-verified rotation: never-verified first, the hot updater
    # (verified today, 5 historical events) last. Event counts and version
    # shapes must not influence the order.
    assert await _poll_order(session, monkeypatch, strict=True) == [
        "9never00000",
        "9tail000000",
        "9null000000",
        "9head000000",
    ]


async def test_legacy_keeps_priority_ordering(session, monkeypatch) -> None:
    await _seed(session)
    # Legacy keys: event count first, then (on SQLite) short-version booleans
    # with NULLs last, then longest-unverified.
    assert await _poll_order(session, monkeypatch, strict=False) == [
        "9head000000",
        "9never00000",
        "9tail000000",
        "9null000000",
    ]


async def test_tencent_branch_unchanged_by_microsoft_flag(session, monkeypatch) -> None:
    await _seed(session)
    # The microsoft flag must not leak into the tencent branch (and vice versa).
    monkeypatch.setattr(cr.settings, "microsoft_poll_strict_fifo", False)
    monkeypatch.setattr(cr.settings, "tencent_poll_strict_fifo", True)
    update_counts = (
        select(DiscoveryEvent.listing_id, func.count().label("cnt"))
        .where(DiscoveryEvent.event_type == EventType.STORE_VERSION_CHANGED)
        .group_by(DiscoveryEvent.listing_id)
        .subquery()
    )
    stmt = (
        select(StoreListing.store_item_id)
        .outerjoin(update_counts, update_counts.c.listing_id == StoreListing.id)
        .order_by(*cr._poll_rotation_ordering("tencent", update_counts))
    )
    assert [row[0] for row in (await session.execute(stmt))] == [
        "9never00000",
        "9tail000000",
        "9null000000",
        "9head000000",
    ]
