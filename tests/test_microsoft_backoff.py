# Regression tests for the microsoft detail-fallback per-id backoff.
#
# apps.microsoft.com bot protection answers 403 for every fallback fetch once
# tripped. The collector stamps msstore_blocked_403; the runner escalates a
# per-listing backoff window (doubling, capped), keeps it across unrelated
# rounds, clears it on the next verified detail, and the poll rotation skips
# listings whose window is still active.
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.collectors.base import CollectedItem
from app.models import Base, StoreListing
from app.services.collector_runner import (
    BACKOFF_KEYS,
    BACKOFF_MARKER as MARKER,
    _apply_detail_backoff,
    _backoff_rotation_filter,
    _fingerprint_view,
    _item_payload,
    _upsert_item,
    stable_fingerprint,
    utcnow,
)

SID = "xpfpsdd480k7bs"
DETAIL_URL = f"https://apps.microsoft.com/detail/{SID}"


@pytest.fixture()
async def session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s
    await engine.dispose()


def _blocked(version: str = "1.0.1.0") -> CollectedItem:
    return CollectedItem(
        source="microsoft",
        store_item_id=SID,
        name="Some App",
        version_claimed=version,
        detail_url=DETAIL_URL,
        raw_metadata={MARKER: True, "detail_error": "HTTP 403"},
    )


def _plain(version: str = "1.0.1.0", **meta) -> CollectedItem:
    return CollectedItem(
        source="microsoft",
        store_item_id=SID,
        name="Some App",
        version_claimed=version,
        detail_url=DETAIL_URL,
        raw_metadata=dict(meta),
    )


def _verified(version: str = "1.0.1.0") -> CollectedItem:
    return CollectedItem(
        source="microsoft",
        store_item_id=SID,
        name="Some App",
        version_claimed=version,
        detail_url=DETAIL_URL,
        raw_metadata={"detail_verified": True},
    )


async def _seed_listing(session, *, fingerprint: str = "stale", **meta) -> StoreListing:
    listing = StoreListing(
        source="microsoft",
        store_item_id=SID,
        name="Some App",
        normalized_name="some app",
        version_claimed="1.0.1.0",
        detail_url=DETAIL_URL,
        content_fingerprint=fingerprint,
        raw_metadata=dict(meta),
    )
    session.add(listing)
    await session.flush()
    return listing


def _matching_fingerprint(item: CollectedItem, listing: StoreListing) -> str:
    payload = _item_payload(item)
    return stable_fingerprint(_fingerprint_view(payload, listing))


async def test_blocked_escalates_and_strips_marker(session) -> None:
    listing = await _seed_listing(session)
    await _upsert_item(session, _blocked(), notify=False)
    meta = listing.raw_metadata
    assert meta.get("detail_backoff_count") == 1
    assert MARKER not in meta
    until = datetime.fromisoformat(meta["detail_backoff_until"])
    # base 6h with 0.8-1.2 jitter
    assert timedelta(hours=4.5) < until - datetime.now(timezone.utc) < timedelta(hours=7.5)


async def test_escalation_doubles_then_caps(session) -> None:
    listing = await _seed_listing(session, detail_backoff_count=2, detail_backoff_until=utcnow().isoformat())
    await _upsert_item(session, _blocked(), notify=False)
    assert listing.raw_metadata["detail_backoff_count"] == 3
    until = datetime.fromisoformat(listing.raw_metadata["detail_backoff_until"])
    # count 3 -> 6h * 4 = 24h, jittered 0.8-1.2
    assert timedelta(hours=18) < until - datetime.now(timezone.utc) < timedelta(hours=29)

    listing.raw_metadata["detail_backoff_count"] = 99
    await _upsert_item(session, _blocked(), notify=False)
    assert listing.raw_metadata["detail_backoff_count"] == 100
    until = datetime.fromisoformat(listing.raw_metadata["detail_backoff_until"])
    # capped at 7d (jitter can push slightly past it)
    assert until - datetime.now(timezone.utc) < timedelta(days=8.5)


async def test_unrelated_failure_preserves_active_backoff(session) -> None:
    future = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
    listing = await _seed_listing(session, detail_backoff_count=4, detail_backoff_until=future)
    # no marker, not verified, changed content -> merge path
    await _upsert_item(session, _plain(version="1.0.2.0"), notify=False)
    assert listing.raw_metadata["detail_backoff_until"] == future
    assert listing.raw_metadata["detail_backoff_count"] == 4

    # same content -> fingerprint fast path also must not drop the state
    item = _plain(version="1.0.2.0")
    listing.content_fingerprint = _matching_fingerprint(item, listing)
    await _upsert_item(session, item, notify=False)
    assert listing.raw_metadata["detail_backoff_until"] == future


async def test_verified_clears_backoff_both_paths(session) -> None:
    stale = utcnow().isoformat()
    listing = await _seed_listing(session, detail_backoff_count=2, detail_backoff_until=stale)
    # merge path (content changed)
    await _upsert_item(session, _verified("1.0.2.0"), notify=False)
    assert not any(key in (listing.raw_metadata or {}) for key in BACKOFF_KEYS)

    # fast path (content back to matching the stored row)
    item = _verified()
    listing.content_fingerprint = _matching_fingerprint(item, listing)
    listing.raw_metadata = {"detail_backoff_count": 5, "detail_backoff_until": stale}
    await _upsert_item(session, item, notify=False)
    assert not any(key in (listing.raw_metadata or {}) for key in BACKOFF_KEYS)
    assert listing.detail_verified_at is not None


async def test_poll_filter_skips_only_active_backoff(session) -> None:
    session.add(
        StoreListing(
            source="microsoft", store_item_id="active", name="A", normalized_name="a",
            detail_url=DETAIL_URL, content_fingerprint="f1",
            raw_metadata={"detail_backoff_until": (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()},
        )
    )
    session.add(
        StoreListing(
            source="microsoft", store_item_id="lapsed", name="B", normalized_name="b",
            detail_url=DETAIL_URL, content_fingerprint="f2",
            raw_metadata={"detail_backoff_until": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()},
        )
    )
    session.add(
        StoreListing(
            source="microsoft", store_item_id="never", name="C", normalized_name="c",
            detail_url=DETAIL_URL, content_fingerprint="f3",
        )
    )
    await session.flush()
    stmt = select(StoreListing.store_item_id).where(_backoff_rotation_filter())
    got = {row for row in await session.scalars(stmt)}
    assert got == {"lapsed", "never"}


# ----------------------------------------------------------------------
# Collector-side marker: a 403 on the detail-page fallback stamps the item.
# ----------------------------------------------------------------------
def _build_workbook(tmp_path, rows) -> None:
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["微软应用商店发现源 —— 清单模板（每行一个软件）", None])
    sheet.append(["带 * 为必填", None])
    sheet.append([None, None])
    sheet.append(["软件名*", "唯一ID*", "版本号", "图标URL", "详情/商店URL", "类目", "发布者"])
    for row in rows:
        sheet.append(list(row))
    workbook.save(tmp_path / "list.xlsx")


def _product(pid: str) -> dict:
    return {
        "ProductId": pid,
        "LastModifiedDate": "2026-05-28T00:04:40.0000000Z",
        "LocalizedProperties": [
            {
                "Language": "zh-cn",
                "ProductTitle": "Resolved App",
                "PublisherName": "Publisher",
                "ShortDescription": "desc",
                "Images": [],
            }
        ],
        "DisplaySkuAvailabilities": [
            {"Sku": {"Properties": {"VersionString": "2.0.0.0", "LastUpdateDate": "2026-05-28T00:04:40.0000000Z", "Packages": []}}}
        ],
    }


async def test_fallback_403_stamps_marker(tmp_path) -> None:
    from app.collectors.microsoft import MicrosoftStoreCollector
    from app.config import Settings

    _build_workbook(
        tmp_path,
        [("Resolved App", "9msmjqd017x7", None, None, None, None, None), ("Blocked App", SID, None, None, None, None, None)],
    )
    known = {"9msmjqd017x7", SID}
    settings = Settings(
        microsoft_list_file=str(tmp_path / "list.xlsx"),
        microsoft_detail_page_delay_seconds=0,
        microsoft_request_delay_seconds=0,
        respect_robots=False,
    )
    collector = MicrosoftStoreCollector(settings=settings, known_ids=known, poll_ids=list(known))
    await collector.client.aclose()

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "displaycatalog" in url:
            # Resolve only the first id: the other one becomes unresolved and
            # takes the detail-page fallback path.
            return httpx.Response(200, json={"Products": [_product("9msmjqd017x7")]}, request=request)
        if "apps.microsoft.com" in url:
            return httpx.Response(403, text="blocked", request=request)
        return httpx.Response(404, request=request)

    collector.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        items = [item async for item in collector.collect_iter()]
    finally:
        await collector.client.aclose()

    blocked = next(item for item in items if item.store_item_id == SID)
    assert blocked.raw_metadata.get(MARKER) is True
    resolved = next(item for item in items if item.store_item_id == "9msmjqd017x7")
    assert resolved.raw_metadata.get("detail_verified") is True
    assert MARKER not in resolved.raw_metadata
