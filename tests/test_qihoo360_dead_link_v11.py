# qihoo360 dead-link two-round confirmation (v11) regression tests.
#
# The runner used to null detail_url on the FIRST soft-404 stamp, freezing
# rows out permanently on a single redesigned/trimmed page render. v11
# aligns the flow with the microsoft 404×2 rule:
#   round 1 soft-404 -> stamp only, link stays;
#   round 2 consecutive soft-404 -> detail_url nulled in-run, row stays
#   active, zero events (recover_dead_detail_links can still restore);
#   a fresh detail-verified round heals the stale stamp (changed path via
#   the wholesale raw_metadata replacement, fast path via an explicit pop).
# Harness mirrors tests/test_microsoft_delisting.py: per-file in-memory
# sqlite session + _persist_and_refresh, fully offline.
from __future__ import annotations

from datetime import datetime, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.collectors.base import CollectedItem
from app.models import Base, DiscoveryEvent, EventType, StoreListing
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


DETAIL_URL = "https://baoku.360.cn/xtgj/102014046.html"


def _healthy_item(version: str = "5.3.5") -> CollectedItem:
    return CollectedItem(
        source="qihoo360",
        store_item_id="102014046",
        name="360 安全卫士",
        version_claimed=version,
        detail_url=DETAIL_URL,
        raw_metadata={"detail_verified": True},
    )


def _dead_item() -> CollectedItem:
    """What the qihoo360 collector yields on a soft-404 detail shell: list
    data only, detail_error + the fresh dead-link stamp (one per round)."""
    return CollectedItem(
        source="qihoo360",
        store_item_id="102014046",
        name=None,
        version_claimed=None,
        detail_url=DETAIL_URL,
        raw_metadata={
            "detail_error": f"soft-404 or empty baoku detail page: {DETAIL_URL}",
            "qihoo360_dead_link": datetime.now(timezone.utc).isoformat(),
        },
    )


async def _persist_and_refresh(session, item) -> None:
    """Mirror run_collector's per-item commit: flush pending upsert state
    so refresh() observes it (refresh alone would discard in-memory
    changes)."""
    await _upsert_item(session, item, notify=True)
    await session.flush()


async def _pipeline_events(session) -> list[DiscoveryEvent]:
    """Every event EXCEPT the seed's STORE_FIRST_SEEN: the dead-link flow
    must stay fully silent (no DISAPPEARED / VERSION / METADATA events)."""
    rows = (
        await session.scalars(
            select(DiscoveryEvent).where(
                DiscoveryEvent.event_type != EventType.STORE_FIRST_SEEN
            )
        )
    ).all()
    return list(rows)


async def test_single_soft_404_after_healthy_verify_only_stamps(session) -> None:
    # 核心反例: a single soft-404 stamp after a healthy verification must NOT
    # touch the link — page redesigns/trimmed shells self-heal instead of
    # freezing the row out on one bad round.
    await _persist_and_refresh(session, _healthy_item())
    listing = await session.scalar(select(StoreListing))
    assert listing is not None and listing.detail_url == DETAIL_URL

    await _persist_and_refresh(session, _dead_item())
    await session.refresh(listing)
    assert listing.detail_url == DETAIL_URL
    assert listing.is_active is True
    assert listing.raw_metadata.get("qihoo360_dead_link") is not None
    assert await _pipeline_events(session) == []


async def test_second_consecutive_soft_404_nulls_link_idempotently(session) -> None:
    await _persist_and_refresh(session, _healthy_item())
    listing = await session.scalar(select(StoreListing))

    # Round 1: stamp only (covered above); round 2: link nulled, row active,
    # still zero events.
    await _persist_and_refresh(session, _dead_item())
    await _persist_and_refresh(session, _dead_item())
    await session.refresh(listing)
    assert listing.detail_url is None
    assert listing.is_active is True
    assert await _pipeline_events(session) == []

    # Round 3: idempotent — link already nulled, no further change, no event.
    await _persist_and_refresh(session, _dead_item())
    await session.refresh(listing)
    assert listing.detail_url is None
    assert listing.is_active is True
    assert await _pipeline_events(session) == []


async def test_fresh_verified_value_heals_stamp_on_changed_path(session) -> None:
    await _persist_and_refresh(session, _healthy_item("5.3.5"))
    listing = await session.scalar(select(StoreListing))
    await _persist_and_refresh(session, _dead_item())
    await _persist_and_refresh(session, _dead_item())
    await session.refresh(listing)
    assert listing.detail_url is None

    # The page is alive again: a detail-verified payload with a NEW value
    # takes the changed path. A fresh live detail read must restore the
    # cleared link immediately (not wait for the daily recovery sweep) and
    # drop the stale dead-link / detail_error stamps.
    await _persist_and_refresh(session, _healthy_item("5.3.6"))
    await session.refresh(listing)
    assert listing.detail_url == DETAIL_URL
    assert "qihoo360_dead_link" not in listing.raw_metadata
    assert "detail_error" not in listing.raw_metadata
    assert await _pipeline_events(session) == []
    assert listing.is_active is True
    # The value change enters the normal bump window: proof this really was
    # the changed path, not the fast path.
    assert listing.pending_version_bump is not None


async def test_fresh_verified_same_value_heals_stamp_on_fast_path(session) -> None:
    await _persist_and_refresh(session, _healthy_item("5.3.5"))
    listing = await session.scalar(select(StoreListing))
    await _persist_and_refresh(session, _dead_item())
    await session.refresh(listing)
    assert listing.raw_metadata.get("qihoo360_dead_link") is not None

    # Same values + fresh verification -> fingerprint fast path; the stale
    # stamp must be popped explicitly, otherwise "陈旧戳 + 一次瞬时软 404"
    # would be misread as two consecutive rounds later on.
    await _persist_and_refresh(session, _healthy_item("5.3.5"))
    await session.refresh(listing)
    assert "qihoo360_dead_link" not in listing.raw_metadata
    assert "detail_error" not in listing.raw_metadata
    assert listing.detail_url == DETAIL_URL  # single stamp round: never nulled
    assert await _pipeline_events(session) == []


async def test_fresh_verified_after_cleared_restores_link_silently(session) -> None:
    # Production regression 2026-12-17: thousands of live 360 pages had been
    # nulled by the bulk link verifier; later detail-verified passes kept
    # detail_url=None in the API and left stale detail_error/dead stamps.
    await _persist_and_refresh(session, _healthy_item("5.3.5"))
    listing = await session.scalar(select(StoreListing))
    await _persist_and_refresh(session, _dead_item())
    await _persist_and_refresh(session, _dead_item())
    await session.refresh(listing)
    assert listing.detail_url is None
    assert listing.raw_metadata.get("detail_error")

    # Same version + fresh detail proof: restore the link without emitting a
    # metadata-change event and without leaving stale error stamps behind.
    await _persist_and_refresh(session, _healthy_item("5.3.5"))
    await session.refresh(listing)
    assert listing.detail_url == DETAIL_URL
    assert listing.is_active is True
    assert "qihoo360_dead_link" not in listing.raw_metadata
    assert "detail_error" not in listing.raw_metadata
    assert await _pipeline_events(session) == []
