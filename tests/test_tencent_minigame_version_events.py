# Tencent WeChat mini-game shell runtime version suppression (2026-12-24).
#
# Tencent's c16 game catalog contains ~29k mini-game shells whose version
# string is the shared runtime build (1.8.85.127 / 2.8.88.127 / 2.8), not
# the product's own release. A store-side runtime backfill flipped ~2k
# shells from 2.8 to 2.8.88.127 in one day; strict mode confirmed every one
# and flooded the feed with fake version updates. The column value must be
# adopted silently, while real game releases in c16 still announce.
from __future__ import annotations

from datetime import datetime, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.collectors.base import CollectedItem
from app.config import Settings
from app.models import Base, DiscoveryEvent, EventType, StoreListing
from app.services import collector_runner


@pytest.fixture()
async def session(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    settings = Settings(_env_file=None, tencent_version_decision_mode="legacy")
    monkeypatch.setattr(collector_runner, "settings", settings)
    async with maker() as s:
        yield s
    await engine.dispose()


def _item(old: str, new: str) -> CollectedItem:
    return CollectedItem(
        source="tencent",
        store_item_id="59900",
        name="超级兔子人手机版",
        version_claimed=new,
        detail_url="https://pc.qq.com/detail/0/detail_59900.html",
        raw_metadata={"detail_verified": True, "detail_error": None},
    )


async def _seed(session, old: str, category: str = "16") -> StoreListing:
    listing = StoreListing(
        id="listing-59900",
        source="tencent",
        store_item_id="59900",
        name="超级兔子人手机版",
        normalized_name="超级兔子人手机版",
        version_claimed=old,
        category=category,
        content_fingerprint="fp-1",
        detail_url="https://pc.qq.com/detail/0/detail_59900.html",
        first_seen_at=datetime.now(timezone.utc),
        last_seen_at=datetime.now(timezone.utc),
        detail_verified_at=datetime.now(timezone.utc),
        is_active=True,
    )
    session.add(listing)
    await session.commit()
    return listing


async def test_minigame_runtime_backfill_is_silent_but_adopted(session) -> None:
    listing = await _seed(session, "2.8")
    # Two sightings (the legacy bump confirmation) must still stay silent.
    for _ in range(2):
        await collector_runner._upsert_item(session, _item("2.8", "2.8.88.127"), notify=True)
        await session.flush()
    await session.refresh(listing)
    assert listing.version_claimed == "2.8.88.127"
    assert (await session.scalars(select(DiscoveryEvent))).all() == []


async def test_minigame_runtime_1_8_to_2_8_is_silent(session) -> None:
    listing = await _seed(session, "1.8.85.127")
    for _ in range(2):
        await collector_runner._upsert_item(session, _item("1.8.85.127", "2.8.88.127"), notify=True)
        await session.flush()
    await session.refresh(listing)
    assert listing.version_claimed == "2.8.88.127"
    assert (await session.scalars(select(DiscoveryEvent))).all() == []


async def test_real_game_release_in_c16_still_announces(session) -> None:
    listing = await _seed(session, "1.0.4395.123")
    for _ in range(2):
        await collector_runner._upsert_item(session, _item("1.0.4395.123", "1.0.4396.100"), notify=True)
        await session.flush()
    await session.refresh(listing)
    assert listing.version_claimed == "1.0.4396.100"
    events = (await session.scalars(select(DiscoveryEvent))).all()
    assert len(events) == 1
    assert events[0].event_type == EventType.STORE_VERSION_CHANGED
