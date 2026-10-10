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

# ---------------------------------------------------------------------------
# 审计 V1（2026-10-10）：去重窗口 24h→96h（可配置）。
# 实测 WorkBuddy 5.3.8→5.6.2 隔 4 天被第二 sid 重复播报——24h 拦不住。
# ---------------------------------------------------------------------------


async def test_four_day_old_sibling_announcement_suppressed_at_96h(session, monkeypatch) -> None:
    from datetime import datetime, timedelta, timezone
    from app.models import SoftwareEntity

    ent = SoftwareEntity(canonical_name="WorkBuddy", normalized_name="workbuddy")
    session.add(ent)
    await session.flush()
    a = await _listing(session, "61056", ent.id)
    b = await _listing(session, "59516", ent.id)

    old = datetime.now(timezone.utc) - timedelta(days=3)
    session.add(
        DiscoveryEvent(
            listing_id=a.id,
            event_type=EventType.STORE_VERSION_CHANGED,
            old_version="5.3.8",
            new_version="5.6.2",
            changed_fields=["version_claimed"],
            created_at=old,
        )
    )
    await session.flush()

    # 3 天前：旧 24h 窗口早已放行（WorkBuddy 实测案例），新 96h 窗口应拦截
    assert await _recent_same_entity_announcement(session, b, "5.6.2") is True

    # 显式回到旧 24h 窗口：4 天前的播报不再拦截（旧行为对照）
    assert await _recent_same_entity_announcement(session, b, "5.6.2", hours=24) is False
