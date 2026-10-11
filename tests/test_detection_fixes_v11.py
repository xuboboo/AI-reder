# Regression tests for the v11 detection-semantics fix:
#   _precision_extended used to treat ANY prefix-extension (6.5 -> 6.5.1,
#   1.8 -> 1.8.85.127) as display-form housekeeping and adopted it silently,
#   so real patches of coarse releases were swallowed with no event, ever.
#   v11 requires the first extra segment to be ZERO (mirror of
#   versions._truncation_equivalent): zero padding stays silent adoption,
#   a non-zero first extension segment becomes a real version change that
#   goes through the bump-window second-sighting confirmation.
# Harness mirrors tests/test_detection_fixes_v10.py: per-file in-memory
# sqlite session + _upsert_item regression style, fully offline.
from __future__ import annotations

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


def _detail_item(version: str) -> CollectedItem:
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
    """List-lane observation: no detail-page proof, detail_verified_at NULL."""
    return CollectedItem(
        source="tencent",
        store_item_id="34454",
        name="微信输入法",
        version_claimed=version,
        category="2",
        detail_url="https://pc.qq.com/detail/34454.html",
    )


async def _pipeline_events(session) -> list[DiscoveryEvent]:
    """Every event EXCEPT the seed's STORE_FIRST_SEEN: the cases below must
    stay fully silent (or announce exactly one VERSION_CHANGED)."""
    rows = (
        await session.scalars(
            select(DiscoveryEvent).where(
                DiscoveryEvent.event_type != EventType.STORE_FIRST_SEEN
            )
        )
    ).all()
    return list(rows)


async def test_nonzero_first_extension_is_a_real_patch(session) -> None:
    """① 6.5 row receives a 6.5.1 detail observation: first sighting holds a
    pending_version_bump silently, second sighting announces 6.5 -> 6.5.1."""
    await _upsert_item(session, _detail_item("6.5"), notify=True)
    listing = await session.scalar(select(StoreListing).where(StoreListing.source == "tencent"))
    assert listing is not None and listing.version_claimed == "6.5"

    # First sighting: NOT precision housekeeping any more — held on the
    # bump shelf, stored value rolled back to the trusted coarse build.
    await _upsert_item(session, _detail_item("6.5.1"), notify=True)
    await session.refresh(listing)
    assert listing.version_claimed == "6.5"
    assert listing.pending_version_bump is not None
    assert listing.pending_version_bump["candidate"] == "6.5.1"
    assert listing.pending_version_bump["old"] == "6.5"
    assert await _pipeline_events(session) == []

    # Second sighting: exactly one STORE_VERSION_CHANGED(6.5 -> 6.5.1).
    await _upsert_item(session, _detail_item("6.5.1"), notify=True)
    await session.refresh(listing)
    assert listing.version_claimed == "6.5.1"
    assert listing.pending_version_bump is None
    events = await _pipeline_events(session)
    assert len(events) == 1
    assert events[0].event_type == EventType.STORE_VERSION_CHANGED
    assert (events[0].old_version, events[0].new_version) == ("6.5", "6.5.1")


async def test_zero_padded_extension_stays_silent(session) -> None:
    """② 6.5 -> 6.5.0.8 is still the same release (first extra segment 0):
    silently adopted, no event, no bump candidate."""
    await _upsert_item(session, _detail_item("6.5"), notify=True)
    listing = await session.scalar(select(StoreListing).where(StoreListing.source == "tencent"))

    await _upsert_item(session, _detail_item("6.5.0.8"), notify=True)
    await session.refresh(listing)
    assert listing.version_claimed == "6.5.0.8"
    assert listing.pending_version_bump is None
    assert await _pipeline_events(session) == []


async def test_equal_length_build_bump_still_announces(session) -> None:
    """③ 7.0.0.764 -> 7.0.6.771 (same segment count) was never a precision
    case and keeps the standard two-sighting announce."""
    await _upsert_item(session, _detail_item("7.0.0.764"), notify=True)
    listing = await session.scalar(select(StoreListing).where(StoreListing.source == "tencent"))
    assert listing is not None

    # First sighting: held (the publish-then-rollback guard applies to
    # every real update, equal-length build bumps included).
    await _upsert_item(session, _detail_item("7.0.6.771"), notify=True)
    await session.refresh(listing)
    assert listing.version_claimed == "7.0.0.764"
    assert listing.pending_version_bump is not None
    assert await _pipeline_events(session) == []

    # Second sighting: announced with the pre-bump build as old.
    await _upsert_item(session, _detail_item("7.0.6.771"), notify=True)
    await session.refresh(listing)
    assert listing.version_claimed == "7.0.6.771"
    events = await _pipeline_events(session)
    assert len(events) == 1
    assert events[0].event_type == EventType.STORE_VERSION_CHANGED
    assert (events[0].old_version, events[0].new_version) == ("7.0.0.764", "7.0.6.771")


async def test_first_build_reveal_stays_silent(session) -> None:
    """④ 1.9 -> 1.9.0.1 on a row that never had a detail verification:
    first-build reveal (adoption), zero events even though the first extra
    segment chain ends non-zero (the padding segment comes first)."""
    await _upsert_item(session, _coarse_item("1.9"), notify=True)
    listing = await session.scalar(select(StoreListing).where(StoreListing.source == "tencent"))
    assert listing is not None and listing.detail_verified_at is None

    await _upsert_item(session, _detail_item("1.9.0.1"), notify=True)
    await session.refresh(listing)
    assert listing.version_claimed == "1.9.0.1"
    assert listing.pending_version_bump is None
    assert await _pipeline_events(session) == []


async def test_padding_extension_of_fuller_base_stays_silent(session) -> None:
    """⑤ 4.34 -> 4.34.0.8979 (zero padding then build segment) remains
    silent same-release housekeeping."""
    await _upsert_item(session, _detail_item("4.34"), notify=True)
    listing = await session.scalar(select(StoreListing).where(StoreListing.source == "tencent"))

    await _upsert_item(session, _detail_item("4.34.0.8979"), notify=True)
    await session.refresh(listing)
    assert listing.version_claimed == "4.34.0.8979"
    assert listing.pending_version_bump is None
    assert await _pipeline_events(session) == []


# ---------------------------------------------------------------------------
# P5：verified 下架（microsoft 404×2）受 notify 基线门。
# harness 对照 tests/test_microsoft_delisting.py；这里只关心门语义：
# 状态翻转（is_active=False / pending 清空）无条件；notify=True 才记录事件，
# retired 来源无论通知开关如何都不进入 outbox。
# ---------------------------------------------------------------------------


def _ms_404_item() -> CollectedItem:
    """microsoft 采集器对 404 id 的产出：tracked 字段置空 + 双控制戳。"""
    return CollectedItem(
        source="microsoft",
        store_item_id="9P5DEAD404",
        name=None,
        version_claimed=None,
        detail_url="https://apps.microsoft.com/detail/9P5DEAD404?hl=zh-CN&gl=CN",
        raw_metadata={
            "detail_error": "HTTP 404 from apps.microsoft.com",
            "msstore_404": "2026-09-20T02:00:00+00:00",
        },
    )


def _ms_enriched_item(version: str) -> CollectedItem:
    return CollectedItem(
        source="microsoft",
        store_item_id="9P5DEAD404",
        name="Gate Test App",
        version_claimed=version,
        detail_url="https://apps.microsoft.com/detail/9P5DEAD404?hl=zh-CN&gl=CN",
        raw_metadata={"detail_verified": True},
    )


async def test_delist_double_404_notify_off_stays_silent(session, monkeypatch) -> None:
    """notify=False（baseline 未闭合）双 404：is_active 翻转与 pending 清空
    照常生效，但 STORE_DISAPPEARED 事件 0 条、outbox 0 行——首轮建目录期间
    不得对从未通知过其存活的行广播下架。"""
    from app.config import Settings
    from app.models import NotificationOutbox
    from app.services import collector_runner

    monkeypatch.setattr(
        collector_runner,
        "settings",
        Settings(_env_file=None, notifications_enabled=True, generic_webhook_url="https://example.test/hook"),
    )
    # 静默建档（notify=False 建目录阶段）。
    await _upsert_item(session, _ms_enriched_item("1.0.0.0"), notify=False)
    listing = await session.scalar(select(StoreListing))
    assert listing is not None and listing.is_active is True

    # 第一次 404：仅落戳。
    await _upsert_item(session, _ms_404_item(), notify=False)
    await session.flush()
    await session.refresh(listing)
    assert listing.is_active is True
    assert listing.raw_metadata.get("msstore_404") is not None

    # 第二次连续 404：下架生效但零事件、零通知。
    outcome = await _upsert_item(session, _ms_404_item(), notify=False)
    await session.flush()
    await session.refresh(listing)
    assert outcome.status == "changed"
    assert outcome.notification_count == 0
    assert listing.is_active is False
    assert listing.pending_version_bump is None
    assert (await session.scalars(select(DiscoveryEvent))).all() == []
    assert (await session.scalars(select(NotificationOutbox))).all() == []

    # 持续 404：保持下架，无重复动作。
    await _upsert_item(session, _ms_404_item(), notify=False)
    await session.flush()
    assert listing.is_active is False
    assert (await session.scalars(select(DiscoveryEvent))).all() == []

    # 复活路径不受 notify=False 影响：detail-verified 到达即重新激活。
    await _upsert_item(session, _ms_enriched_item("1.1.0.0"), notify=False)
    await session.flush()
    await session.refresh(listing)
    assert listing.is_active is True
    assert "msstore_404" not in listing.raw_metadata
    assert (await session.scalars(select(DiscoveryEvent))).all() == []


async def test_delist_double_404_notify_on_retired_source_stays_outbox_silent(session, monkeypatch) -> None:
    """notify=True 双 404：退休来源仍记录下架事实，但不进入通知 Outbox。

    Microsoft collector is retained for history/compatibility, while the
    source registry blocks retired-source notifications even if the event
    feature flag is enabled in a direct collector test.
    """
    from app.config import Settings
    from app.models import EventType as _ET, NotificationOutbox
    from app.services import collector_runner, notifications

    monkeypatch.setattr(
        collector_runner,
        "settings",
        Settings(_env_file=None, notifications_enabled=True, generic_webhook_url="https://example.test/hook"),
    )
    monkeypatch.setattr(notifications, "_event_is_enabled", lambda event_type, settings: True)

    await _upsert_item(session, _ms_enriched_item("2.0.0.0"), notify=False)
    listing = await session.scalar(select(StoreListing))
    assert listing is not None

    # 第一次 404（notify=True）：只有戳，不下架。
    await _upsert_item(session, _ms_404_item(), notify=True)
    await session.flush()
    await session.refresh(listing)
    assert listing.is_active is True

    # 第二次连续 404（notify=True）：恰好 1 条下架事件，退休来源无 outbox 行。
    outcome = await _upsert_item(session, _ms_404_item(), notify=True)
    await session.flush()
    await session.refresh(listing)
    assert outcome.status == "changed"
    assert outcome.notification_count == 0
    assert listing.is_active is False
    events = (
        await session.scalars(
            select(DiscoveryEvent).where(DiscoveryEvent.event_type == _ET.STORE_DISAPPEARED)
        )
    ).all()
    assert len(events) == 1
    assert events[0].changed_fields == ["is_active"]
    assert events[0].old_version == "2.0.0.0"
    # Retired-source notifications are blocked by the lifecycle registry.
    outbox_rows = (
        await session.scalars(
            select(NotificationOutbox).where(NotificationOutbox.event_id == events[0].id)
        )
    ).all()
    assert outbox_rows == []

    # 复活路径不受影响：detail-verified 到达即重新激活，且不新增下架事件。
    await _upsert_item(session, _ms_enriched_item("2.1.0.0"), notify=True)
    await session.flush()
    await session.refresh(listing)
    assert listing.is_active is True
    assert "msstore_404" not in listing.raw_metadata
    disappeared = (
        await session.scalars(
            select(DiscoveryEvent).where(DiscoveryEvent.event_type == _ET.STORE_DISAPPEARED)
        )
    ).all()
    assert len(disappeared) == 1
