# Regression tests for the tencent strict-FIFO detail-poll rotation.
#
# Legacy ordering let frequently-updating (update_counts) and short-version
# apps re-win slots every round, so the same head apps were re-verified while
# 52% of the catalog waited >72h. tencent_poll_strict_fifo makes the rotation
# pure longest-unverified-first; hot-list match keys (added before this
# helper in the real query) keep their priority either way.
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


def _listing(sid: str, name: str, verified_days_ago: int | None, version: str) -> StoreListing:
    verified = (
        datetime.now(timezone.utc) - timedelta(days=verified_days_ago)
        if verified_days_ago is not None
        else None
    )
    return StoreListing(
        source="tencent",
        store_item_id=sid,
        name=name,
        normalized_name=name.lower(),
        version_claimed=version,
        detail_url=f"https://pc.qq.com/detail/{sid}.html",
        content_fingerprint=f"fp-{sid}",
        detail_verified_at=verified,
    )


async def _seed(session):
    head = _listing("100", "HeadApp", 0, "1.2.3.4")          # verified today, hot updater
    old_tail = _listing("200", "OldTail", 10, "1.0.0")        # verified 10 days ago
    never = _listing("300", "NeverVerified", None, "1.0.0")   # never verified
    session.add_all([head, old_tail, never])
    await session.flush()
    for _ in range(5):
        session.add(DiscoveryEvent(listing_id=head.id, event_type=EventType.STORE_VERSION_CHANGED))
    await session.flush()
    return head, old_tail, never


async def _poll_order(session, monkeypatch, *, strict: bool) -> list[str]:
    monkeypatch.setattr(cr.settings, "tencent_poll_strict_fifo", strict)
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
    return [row[0] for row in (await session.execute(stmt))]


async def test_strict_fifo_orders_by_longest_unverified(session, monkeypatch) -> None:
    await _seed(session)
    assert await _poll_order(session, monkeypatch, strict=True) == ["300", "200", "100"]


async def test_exclusions_are_filtered_before_detail_poll_budget(session, monkeypatch) -> None:
    await _seed(session)
    monkeypatch.setattr(cr.settings, "tencent_poll_strict_fifo", True)
    update_counts = (
        select(DiscoveryEvent.listing_id, func.count().label("cnt"))
        .where(DiscoveryEvent.event_type == EventType.STORE_VERSION_CHANGED)
        .group_by(DiscoveryEvent.listing_id)
        .subquery()
    )
    stmt = cr._detail_poll_query(
        "tencent",
        update_counts,
        hot_names=set(),
        auto_hot_sids=set(),
        excluded_ids={"300"},
        limit=2,
    )

    selected = [row[0] for row in (await session.execute(stmt))]
    assert selected == ["200", "100"]


async def test_legacy_keeps_priority_ordering(session, monkeypatch) -> None:
    await _seed(session)
    assert await _poll_order(session, monkeypatch, strict=False) == ["100", "300", "200"]
