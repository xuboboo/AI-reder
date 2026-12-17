# Tencent soft-404 dead-detail two-round confirmation (v11) regression tests.
#
# pc.qq.com answers dead ids with HTTP 200 + <title>404</title>; those rows
# never verify and sat at the nulls-first head of the strict-FIFO detail
# rotation forever, re-fetching the same 158-byte error shell every run
# (~1,104 rows, ~46% of the per-run detail budget measured 2026-09-26). The
# flow mirrors the qihoo360 dead-link rule (tests/test_qihoo360_dead_link_v11.py):
#   round 1 soft-404 -> tencent_dead_detail stamp only, link stays;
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


DETAIL_URL = "https://pc.qq.com/detail/5/detail_62065.html"


def _healthy_item(version: str = "1.2.0.8") -> CollectedItem:
    return CollectedItem(
        source="tencent",
        store_item_id="62065",
        name="豆包工作",
        version_claimed=version,
        description="详情页完整介绍的完整介绍文本",
        detail_url=DETAIL_URL,
        raw_metadata={"luban": True, "detail_verified": True},
    )


def _list_item(version: str = "1.2.0.8", description: str | None = "列表 fe 短介") -> CollectedItem:
    """List-only payload (no detail proof) — the luban walk's shape."""
    return CollectedItem(
        source="tencent",
        store_item_id="62065",
        name="豆包工作",
        version_claimed=version,
        description=description,
        detail_url=DETAIL_URL,
        raw_metadata={"luban": True},
    )


def _dead_item() -> CollectedItem:
    """What the tencent collector yields on a soft-404 detail shell: list
    data only, detail_error + the fresh dead-detail stamp (one per round)."""
    return CollectedItem(
        source="tencent",
        store_item_id="62065",
        name="豆包工作",
        version_claimed="1.2.0.8",
        description="列表 fe 短介",
        detail_url=DETAIL_URL,
        raw_metadata={
            "luban": True,
            "detail_error": f"soft-404 detail page: {DETAIL_URL}",
            "tencent_dead_detail": datetime.now(timezone.utc).isoformat(),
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
    # touch the link — page hiccups self-heal instead of freezing the row out
    # on one bad round.
    await _persist_and_refresh(session, _healthy_item())
    listing = await session.scalar(select(StoreListing))
    assert listing is not None and listing.detail_url == DETAIL_URL

    await _persist_and_refresh(session, _dead_item())
    await session.refresh(listing)
    assert listing.detail_url == DETAIL_URL
    assert listing.is_active is True
    assert listing.raw_metadata.get("tencent_dead_detail") is not None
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

    # Round 3: idempotent — link already nulled (and the list payload must
    # NOT resurrect it), no further change, no event.
    await _persist_and_refresh(session, _dead_item())
    await session.refresh(listing)
    assert listing.detail_url is None
    assert listing.is_active is True
    assert await _pipeline_events(session) == []


async def test_list_payload_never_resurrects_nulled_link(session) -> None:
    # The luban list walk derives detail_url from the payload every round; the
    # changed_fields loop must keep a verified-dead link nulled instead of
    # flipping None -> URL (and emitting a METADATA event) per crawl.
    await _persist_and_refresh(session, _healthy_item())
    listing = await session.scalar(select(StoreListing))
    await _persist_and_refresh(session, _dead_item())
    await _persist_and_refresh(session, _dead_item())
    await session.refresh(listing)
    assert listing.detail_url is None

    await _persist_and_refresh(session, _list_item())
    await session.refresh(listing)
    assert listing.detail_url is None
    assert await _pipeline_events(session) == []


async def test_fresh_verified_value_heals_stamp_on_changed_path(session) -> None:
    await _persist_and_refresh(session, _healthy_item("1.2.0.8"))
    listing = await session.scalar(select(StoreListing))
    await _persist_and_refresh(session, _dead_item())
    await _persist_and_refresh(session, _dead_item())
    await session.refresh(listing)
    assert listing.detail_url is None

    # The page is alive again: a detail-verified payload with a NEW value
    # takes the changed path. A fresh live detail read must restore the
    # cleared link immediately and drop the stale dead-detail/error stamps.
    await _persist_and_refresh(session, _healthy_item("1.2.0.9"))
    await session.refresh(listing)
    assert listing.detail_url == DETAIL_URL
    assert "tencent_dead_detail" not in listing.raw_metadata
    assert "detail_error" not in listing.raw_metadata
    assert await _pipeline_events(session) == []
    assert listing.is_active is True
    # The value change enters the normal bump window: proof this really was
    # the changed path, not the fast path.
    assert listing.pending_version_bump is not None


async def test_fresh_verified_same_value_heals_stamp_on_fast_path(session) -> None:
    await _persist_and_refresh(session, _healthy_item("1.2.0.8"))
    listing = await session.scalar(select(StoreListing))
    await _persist_and_refresh(session, _dead_item())
    await session.refresh(listing)
    assert listing.raw_metadata.get("tencent_dead_detail") is not None

    # Same values + fresh verification -> fingerprint fast path; the stale
    # stamp must be popped explicitly, otherwise "陈旧戳 + 一次瞬时软 404"
    # would be misread as two consecutive rounds later on.
    await _persist_and_refresh(session, _healthy_item("1.2.0.8"))
    await session.refresh(listing)
    assert "tencent_dead_detail" not in listing.raw_metadata
    assert listing.detail_url == DETAIL_URL  # single stamp round: never nulled
    assert await _pipeline_events(session) == []


# ---------------------------------------------------------------------------
# Description coarse-guard: a pass without detail proof must never overwrite
# a detail-verified description (list blurb <-> detail prose flip used to
# emit ~1.2k METADATA_CHANGED/day on tencent).
# ---------------------------------------------------------------------------


async def test_list_payload_keeps_detail_verified_description(session) -> None:
    await _persist_and_refresh(session, _healthy_item())
    listing = await session.scalar(select(StoreListing))
    assert listing.description == "详情页完整介绍的完整介绍文本"

    # A list-only pass carrying the short blurb must not flip the prose.
    await _persist_and_refresh(session, _list_item())
    await session.refresh(listing)
    assert listing.description == "详情页完整介绍的完整介绍文本"
    assert await _pipeline_events(session) == []


async def test_list_description_fills_before_first_detail_verification(session) -> None:
    # A row never detail-verified has no detail prose to protect: list blurb
    # flows freely (the guard keys on detail_verified_at, not the source).
    await _persist_and_refresh(session, _list_item())
    listing = await session.scalar(select(StoreListing))
    assert listing.description == "列表 fe 短介"
    assert listing.detail_verified_at is None
    assert await _pipeline_events(session) == []


async def test_detail_pass_still_refreshes_description(session, monkeypatch) -> None:
    # 审计 D8：本测试压回 OFF，钉住"detail pass 仍能刷新描述并发元数据
    # 事件"的原回归；生产 .env 已开 EVENTS_SUPPRESS_DESCRIPTION_ONLY，
    # 纯描述变化只更新列值不发事件（同一行为已由该开关覆盖）。
    from app.services import collector_runner
    monkeypatch.setattr(collector_runner.settings, "events_suppress_description_only", False)
    await _persist_and_refresh(session, _healthy_item())
    listing = await session.scalar(select(StoreListing))
    await _persist_and_refresh(session, _list_item())
    await session.refresh(listing)

    # The store updated its detail prose: a detail-verified pass must win.
    updated = _healthy_item()
    updated.description = "详情页改版后的新文案"
    await _persist_and_refresh(session, updated)
    await session.refresh(listing)
    assert listing.description == "详情页改版后的新文案"
    events = await _pipeline_events(session)
    assert len(events) == 1
    assert events[0].event_type == EventType.STORE_METADATA_CHANGED
