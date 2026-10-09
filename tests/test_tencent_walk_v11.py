"""Deep-pagination clamp detection for the tencent luban walk (v11).

The walk advances its request cursor by len(list) and used to declare the
walk complete once the cursor reached the API-reported total. When luban
clamps deep offsets back to the tail page, the cursor keeps summing repeated
rows straight up to total → completed=True over a catalog whose unique-id
set stopped growing long before, silently missing the tail and closing the
notification baseline.

Two defenses are pinned here:

1. Two consecutive all-duplicate pages stop the walk with
   interrupted_reason="deep_pagination_clamped" at the stalled page's start
   offset (the cursor is no longer trusted as progress).
2. Even when the cursor reaches total, a completion is disqualified if
   unique ids fall short of total by more than max(10, 1%) — the sliding-
   window case where every page still mixes in a few new ids.
"""
from __future__ import annotations

import asyncio
import pathlib

import pytest

from app.collectors.tencent import TencentCollector
from app.config import Settings


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._payload = payload
        self.content = b"{}"
        self.status_code = 200
        self.headers = {"content-type": "application/json"}
        self.url = "https://luban.m.qq.com/api/public/softReportApi/getSoftList"

    def json(self) -> dict:
        return self._payload


def _page(sids: list[int], total: int) -> dict:
    return {
        "total": total,
        "list": [{"s": sid, "sn": f"soft{sid}", "ver": "1.0"} for sid in sids],
    }


class _WalkCollector(TencentCollector):
    """Offline collector whose fetch() is scripted instead of hitting luban."""

    def __init__(self, pages: dict[int, list[int]], total: int) -> None:
        super().__init__(settings=Settings(tencent_request_delay_seconds=0.0))
        self._pages = pages
        self._total = total
        self.calls: list[int] = []

    async def fetch(self, url: str):
        offset = int(url.split("offset=")[1].split("&")[0])
        self.calls.append(offset)
        return _FakeResponse(_page(self._pages.get(offset, []), self._total))


def _sids(start: int, count: int) -> list[int]:
    return list(range(start, start + count))


@pytest.fixture(autouse=True)
def _fast_sleep(monkeypatch):
    """Skip inter-page pacing."""

    async def _instant(_seconds: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _instant)


@pytest.fixture(autouse=True)
def _keep_hotlist_file(monkeypatch):
    """collect() refreshes data/hot_luban_top.txt; tests must not touch it."""

    real_write = pathlib.Path.write_text

    def _guard(self: pathlib.Path, data: str, encoding: str | None = None) -> int:
        if self.name == "hot_luban_top.txt":
            return len(data)
        return real_write(self, data, encoding=encoding)

    monkeypatch.setattr(pathlib.Path, "write_text", _guard)


async def test_clamped_deep_pagination_stops_before_reaching_total() -> None:
    """The server keeps serving the same page: the walk must stop and say so.

    offset 0 returns 100 fresh rows; offsets 100 and 200 return the identical
    page. Row counting would march offset to 500 (= total) and report the walk
    complete over a quarter of the catalog.
    """
    tail_page = _sids(1, 100)
    collector = _WalkCollector(
        pages={0: tail_page, 100: tail_page, 200: tail_page},
        total=500,
    )
    items = await collector.collect()

    report = collector.walk_report
    assert report["completed"] is False
    assert report["interrupted_reason"] == "deep_pagination_clamped"
    # interruption points at the stalled page's start offset (cursor not yet
    # advanced by the repeated rows).
    assert report["interrupted_at_offset"] == 200
    assert report["items_seen"] == 100
    # Exactly the three scripted fetches — the walk stopped instead of burning
    # the whole page budget on a clamped window.
    assert collector.calls == [0, 100, 200]
    # Head data still lands instead of being discarded wholesale.
    assert {item.store_item_id for item in items} == {str(sid) for sid in tail_page}


async def test_sliding_window_reaches_total_but_unique_ids_fall_short() -> None:
    """Every page mixes 80 stale + 20 new rows: no full-duplicate page occurs,
    so the cursor walks all the way to total — but unique ids stall at ~280 of
    1000. The completion guard must disqualify that walk."""
    pages: dict[int, list[int]] = {0: _sids(1, 100)}
    for k in range(1, 10):
        pages[k * 100] = _sids(1, 80) + _sids(100 + (k - 1) * 20 + 1, 20)
    collector = _WalkCollector(pages=pages, total=1000)
    await collector.collect()

    report = collector.walk_report
    assert report["completed"] is False
    assert report["interrupted_reason"] == "items_seen_below_total"
    assert report["interrupted_at_offset"] is None
    assert report["items_seen"] == 280


async def test_single_stall_page_recovering_with_fresh_ids_still_completes() -> None:
    """One duplicate page followed by fresh ids again is tolerated (ordering
    micro-reshuffles serve a stale page once); only consecutive stalls stop
    the walk. The recovery page re-serves the masked window as a double batch,
    so unique ids still add up to total and the walk honestly completes."""
    collector = _WalkCollector(
        pages={
            0: _sids(1, 100),
            100: _sids(1, 100),  # one all-duplicate page
            200: _sids(101, 200),  # fresh ids again, covering the masked window
        },
        total=300,
    )
    await collector.collect()

    report = collector.walk_report
    assert report["completed"] is True
    assert report["interrupted_reason"] is None
    assert report["interrupted_at_offset"] is None
    assert report["items_seen"] == 300


@pytest.mark.parametrize(
    "bad_payload",
    [
        {"code": 503, "message": "temporarily unavailable"},
        {"total": 500, "list": "not-an-array"},
        {"total": 500, "list": [None]},
        {"total": "invalid", "list": []},
        [],
    ],
)
async def test_malformed_payload_is_not_treated_as_an_empty_catalog_tail(bad_payload) -> None:
    class _MalformedCollector(_WalkCollector):
        async def fetch(self, url: str):
            offset = int(url.split("offset=")[1].split("&")[0])
            self.calls.append(offset)
            if offset == 0:
                return _FakeResponse(_page(_sids(1, 100), 500))
            return _FakeResponse(bad_payload)

    collector = _MalformedCollector(pages={}, total=500)
    items = await collector.collect()

    assert collector.walk_report["completed"] is False
    assert collector.walk_report["interrupted_reason"] == "malformed_response"
    assert collector.walk_report["interrupted_at_offset"] == 100
    assert collector.walk_report["items_seen"] == 100
    assert len(items) == 100


async def test_healthy_walk_with_full_unique_ids_not_disqualified() -> None:
    """A walk that genuinely covers the catalog passes the completion guard:
    items_seen == total leaves ample slack (max(10, 1%))."""
    collector = _WalkCollector(
        pages={0: _sids(1, 100), 100: _sids(101, 100)},
        total=200,
    )
    items = await collector.collect()

    report = collector.walk_report
    assert report["completed"] is True
    assert report["interrupted_reason"] is None
    assert report["items_seen"] == 200 == report["total"]
    assert {item.store_item_id for item in items} == {str(sid) for sid in _sids(1, 200)}
