# Cross-listing announcement dedup for multi-sid catalog rows (v7).
#
# Stores list one product under several sids, so one real update used to hit
# the feed once per duplicate row. The guard suppresses a STORE_VERSION_CHANGED
# announcement when a sibling listing of the same software entity already
# announced the identical new version within 24h.
from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models import (
    Base,
    DiscoveryEvent,
    EventType,
    SoftwareEntity,
    StoreListing,
)
from app.services.collector_runner import _recent_same_entity_announcement


@pytest.fixture()
async def session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s
    await engine.dispose()


async def _listing(session, sid: str, software_id) -> StoreListing:
    listing = StoreListing(
        source="tencent",
        store_item_id=sid,
        name="App",
        normalized_name="app",
        software_id=software_id,
        content_fingerprint=f"fp-{sid}",
    )
    session.add(listing)
    await session.flush()
    return listing


async def _announce(session, listing, old: str, new: str) -> None:
    session.add(
        DiscoveryEvent(
            listing_id=listing.id,
            event_type=EventType.STORE_VERSION_CHANGED,
            old_version=old,
            new_version=new,
            changed_fields=["version_claimed"],
        )
    )
    await session.flush()


async def test_sibling_announcement_is_detected(session) -> None:
    ent = SoftwareEntity(canonical_name="App", normalized_name="app")
    session.add(ent)
    await session.flush()
    a = await _listing(session, "A", ent.id)
    b = await _listing(session, "B", ent.id)

    await _announce(session, a, "1.0", "5.3.8")

    assert await _recent_same_entity_announcement(session, b, "5.3.8") is True


async def test_different_release_not_suppressed(session) -> None:
    ent = SoftwareEntity(canonical_name="App", normalized_name="app")
    session.add(ent)
    await session.flush()
    a = await _listing(session, "A", ent.id)
    b = await _listing(session, "B", ent.id)

    await _announce(session, a, "1.0", "5.3.8")

    # a genuinely newer build from the sibling row still announces
    assert await _recent_same_entity_announcement(session, b, "5.3.9") is False


async def test_missing_entity_link_never_suppresses(session) -> None:
    a = await _listing(session, "A", None)
    b = await _listing(session, "B", None)
    await _announce(session, a, "1.0", "2.0")
    assert await _recent_same_entity_announcement(session, b, "2.0") is False