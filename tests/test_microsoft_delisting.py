# Microsoft delisting-by-404 flow regression tests.
#
# The canonical apps.microsoft.com detail page answering 404 is a strong
# delisting signal, but ONE 404 is never enough (CDN hiccups). The flow:
# first 404 -> msstore_404 stamp persisted silently; second consecutive
# 404 -> listing deactivated + one STORE_DISAPPEARED event; a later
# detail-verified enrichment resurrects the row via the dormant guard.
# The qihoo360 dead-link flow in this file mirrors the same two-round
# discipline (v11): the first soft-404 only stamps, the second consecutive
# stamp nulls detail_url.
from __future__ import annotations

import pytest
from sqlalchemy import func, select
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


def _blanked_404_item() -> CollectedItem:
    """What the microsoft collector yields for an unresolved id whose
    detail fallback just answered 404: tracked values blanked (the runner
    keeps the stored ones), detail_error + the msstore_404 stamp."""
    return CollectedItem(
        source="microsoft",
        store_item_id="9ZZZDEAD404",
        name=None,
        version_claimed=None,
        detail_url="https://apps.microsoft.com/detail/9ZZZDEAD404?hl=zh-CN&gl=CN",
        raw_metadata={"detail_error": "HTTP 404 from apps.microsoft.com", "msstore_404": "2026-09-06T02:00:00+00:00"},
    )


def _enriched_item(version: str) -> CollectedItem:
    return CollectedItem(
        source="microsoft",
        store_item_id="9ZZZDEAD404",
        name="Resurrected App",
        version_claimed=version,
        detail_url="https://apps.microsoft.com/detail/9ZZZDEAD404?hl=zh-CN&gl=CN",
        raw_metadata={"detail_verified": True},
    )


async def _persist_and_refresh(session, item) -> None:
    """Mirror run_collector's per-item commit: flush pending upsert state
    so refresh() observes it (refresh alone would discard in-memory
    changes)."""
    await _upsert_item(session, item, notify=True)
    await session.flush()


async def _count_disappeared(session) -> int:
    return int(
        (
            await session.execute(
                select(func.count())
                .select_from(DiscoveryEvent)
                .where(DiscoveryEvent.event_type == EventType.STORE_DISAPPEARED)
            )
        ).scalar()
        or 0
    )


async def test_second_404_deactivates_once_and_resurrects(session) -> None:
    # Seed the row the normal way (a healthy enrichment). The very first
    # upsert also mints a STORE_FIRST_SEEN event — count only DISAPPEARED.
    await _persist_and_refresh(session, _enriched_item("1.0.0.0"))
    listing = await session.scalar(select(StoreListing))
    assert listing is not None and listing.is_active is True

    # First 404: stamp persisted, listing stays active, NO delist event.
    await _persist_and_refresh(session, _blanked_404_item())
    await session.refresh(listing)
    assert listing.is_active is True
    assert listing.raw_metadata.get("msstore_404") is not None
    assert await _count_disappeared(session) == 0

    # Second consecutive 404 (next run): deactivate + exactly one
    # STORE_DISAPPEARED event.
    await _persist_and_refresh(session, _blanked_404_item())
    await session.refresh(listing)
    assert listing.is_active is False
    assert listing.pending_version_bump is None
    events = (
        await session.scalars(
            select(DiscoveryEvent).where(DiscoveryEvent.event_type == EventType.STORE_DISAPPEARED)
        )
    ).all()
    assert len(events) == 1
    assert events[0].changed_fields == ["is_active"]
    assert events[0].old_version == "1.0.0.0"

    # A third 404 while dormant: stays dormant, no duplicate event.
    await _persist_and_refresh(session, _blanked_404_item())
    assert await _count_disappeared(session) == 1

    # The app returns: detail-verified enrichment resurrects it, and the
    # 404 stamp is cleared from raw_metadata. The newer build 1.1.0.0 enters
    # the normal two-sighting confirmation window (resurrection is not exempt
    # from the publish-then-rollback guard), so the DISPLAYED version only
    # moves after the second stable sighting.
    await _persist_and_refresh(session, _enriched_item("1.1.0.0"))
    await session.refresh(listing)
    assert listing.is_active is True
    assert "msstore_404" not in listing.raw_metadata
    assert listing.pending_version_bump is not None
    await _persist_and_refresh(session, _enriched_item("1.1.0.0"))
    await session.refresh(listing)
    assert listing.version_claimed == "1.1.0.0"
    assert listing.pending_version_bump is None


async def test_nonconsecutive_404s_do_not_delist_after_same_version_verification(session) -> None:
    # A transient 404 followed by a healthy detail response for the SAME
    # version must clear the previous stamp on the fingerprint fast path.
    # Otherwise a later single 404 is misread as the second consecutive miss.
    await _persist_and_refresh(session, _enriched_item("2.0.0.0"))
    listing = await session.scalar(select(StoreListing))
    assert listing is not None

    await _persist_and_refresh(session, _blanked_404_item())
    await session.refresh(listing)
    assert listing.raw_metadata.get("msstore_404") is not None

    await _persist_and_refresh(session, _enriched_item("2.0.0.0"))
    await session.refresh(listing)
    assert "msstore_404" not in listing.raw_metadata

    # This is now the first 404 after a healthy proof, so it only stamps.
    await _persist_and_refresh(session, _blanked_404_item())
    await session.refresh(listing)
    assert listing.is_active is True
    assert listing.raw_metadata.get("msstore_404") is not None
    assert await _count_disappeared(session) == 0


async def test_single_404_without_prior_stamp_never_deactivates(session) -> None:
    # Seed a healthy row first: a SINGLE 404 must only persist the stamp —
    # never deactivate on its own.
    await _persist_and_refresh(session, _enriched_item("2.0.0.0"))
    listing = await session.scalar(select(StoreListing))
    assert listing is not None and listing.is_active is True

    # A single later 404 cannot deactivate: stamp only, no event.
    await _persist_and_refresh(session, _blanked_404_item())
    await session.refresh(listing)
    assert listing.is_active is True
    assert listing.raw_metadata.get("msstore_404") is not None
    assert await _count_disappeared(session) == 0

    # A healthy enrichment clears the stamp (false alarm fully healed).
    await _persist_and_refresh(session, _enriched_item("2.0.1.0"))
    await session.refresh(listing)
    assert "msstore_404" not in listing.raw_metadata

def _qihoo360_item(version: str | None, dead: bool) -> CollectedItem:
    meta = {"detail_verified": True} if not dead else {
        "detail_error": "soft-404 or empty baoku detail page: https://baoku.360.cn/xtgj/102014046.html",
        "qihoo360_dead_link": "2026-09-06T03:00:00+00:00",
    }
    return CollectedItem(
        source="qihoo360",
        store_item_id="102014046",
        name="360 App" if not dead else None,
        version_claimed=version,
        detail_url="https://baoku.360.cn/xtgj/102014046.html",
        raw_metadata=meta,
    )


async def test_qihoo360_dead_link_requires_two_rounds(session) -> None:
    # Seed a healthy 360 row.
    await _persist_and_refresh(session, _qihoo360_item("5.3.5", dead=False))
    listing = await session.scalar(select(StoreListing))
    assert listing is not None and listing.detail_url is not None

    # First soft-404 round (v11 two-round semantics, mirroring the microsoft
    # 404×2 rule): stamp persisted only — detail_url stays, row stays active,
    # no DISAPPEARED event. A redesigned/trimmed page thus heals on the next
    # healthy verification instead of being frozen out on one bad round.
    await _persist_and_refresh(session, _qihoo360_item(None, dead=True))
    await session.refresh(listing)
    assert listing.detail_url is not None
    assert listing.is_active is True
    assert listing.raw_metadata.get("qihoo360_dead_link") is not None
    assert await _count_disappeared(session) == 0

    # Second consecutive soft-404 round: detail_url nulled IN-RUN so the
    # poll query excludes the row from the next crawl (no re-burn), but the
    # row itself stays active and no DISAPPEARED event is minted.
    await _persist_and_refresh(session, _qihoo360_item(None, dead=True))
    await session.refresh(listing)
    assert listing.detail_url is None
    assert listing.is_active is True
    assert await _count_disappeared(session) == 0