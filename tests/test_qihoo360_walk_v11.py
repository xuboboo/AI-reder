"""Deep-pagination clamp detection for the qihoo360 aggregate walk (v11).

The aggregate /soft/list walk used to judge progress by rows received
(`seen += len(items)`): when the server clamps page=N back to the same rows
forever, repeated pages sum straight up to the reported data-total and the
walk reports completed=True over a frozen catalog — silently missing
everything past the clamp and closing the notification baseline.

Now progress is judged by unique ids: a short duplicate streak only starts a
bounded tail confirmation, because real tails can contain repeated pages before
later pages reveal more rows. Eight consecutive all-duplicate pages stop the
walk with failed_pages / interrupted_reason="deep_pagination_clamped", and
completion requires len(unique ids) >= the reported total.
"""
from __future__ import annotations

import asyncio

import pytest

from app.collectors.base import CollectorError
from app.collectors.qihoo360 import Qihoo360Collector
from app.config import Settings


class _FakeResponse:
    def __init__(self, html: str, url: str) -> None:
        self.text = html
        self.content = html.encode("utf-8")
        self.status_code = 200
        self.headers = {"content-type": "text/html"}
        self.url = url


def _mainlist_html(sids: list[int], total: int) -> str:
    rows = "".join(
        f'<li><a href="https://baoku.360.cn/xtgj/{sid}.html">'
        f'<h3 title="soft{sid}">soft{sid}</h3></a></li>'
        for sid in sids
    )
    return (
        f'<html><body><ul class="mainList" data-total="{total}">{rows}</ul></body></html>'
    )


def _legacy_html(sids: list[int]) -> str:
    rows = "".join(
        f'<li sid="{sid}"><h1 title="soft{sid}">soft{sid}</h1></li>' for sid in sids
    )
    return f"<html><body><ul>{rows}</ul></body></html>"


def _sids(start: int, count: int) -> list[int]:
    return list(range(start, start + count))


class _AggregateCollector(Qihoo360Collector):
    """Offline aggregate walk: pages are scripted per page number."""

    def __init__(self, pages: dict[int, list[int]], total: int) -> None:
        super().__init__(settings=Settings(qihoo360_request_delay_seconds=0.0))
        self._pages = pages
        self._total = total
        self.list_calls: list[str] = []

    async def fetch(self, url: str):
        if "soft/list" not in url:
            raise CollectorError(f"offline detail fetch: {url}")
        self.list_calls.append(url)
        page = int(url.split("page=")[1])
        return _FakeResponse(
            _mainlist_html(self._pages.get(page, []), self._total), url
        )


class _EmptiesCollector(Qihoo360Collector):
    """One row on page 1, then empty legacy pages with no data-total — the
    EMPTY_STOP end-of-catalog signal (mirrors test_qihoo360_walk_report.py)."""

    def __init__(self) -> None:
        super().__init__(settings=Settings(qihoo360_request_delay_seconds=0.0))
        self.list_calls: list[str] = []

    async def fetch(self, url: str):
        if "soft/list" not in url:
            raise CollectorError(f"offline detail fetch: {url}")
        self.list_calls.append(url)
        page = int(url.split("page=")[1])
        sids = [1] if page == 1 else []
        return _FakeResponse(_legacy_html(sids), url)


@pytest.fixture(autouse=True)
def _fast_sleep(monkeypatch):
    async def _instant(_seconds: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _instant)


async def test_clamped_pages_stop_walk_with_failure() -> None:
    """Every page serves the same 10 rows while data-total claims 100: row
    counting would sum 100 received rows and report the walk complete over a
    tenth of the catalog."""
    same_page = _sids(1, 10)
    collector = _AggregateCollector(
        pages={page: same_page for page in range(1, 10)},
        total=100,
    )
    items = await collector.collect()

    report = collector.walk_report
    assert report["completed"] is False
    assert report["interrupted_reason"] == "deep_pagination_clamped"
    assert any("aggregate stalled" in page for page in report["failed_pages"])
    assert report["items_seen"] == 10
    assert len(items) == 10


async def test_duplicate_tail_probe_continues_when_later_page_has_new_ids() -> None:
    """A short duplicate streak can occur before the server exposes more rows;
    it must not be treated as a clamp immediately."""
    first = _sids(1, 10)
    collector = _AggregateCollector(
        pages={
            1: first,
            2: first,
            3: first,
            4: _sids(11, 10),
            5: _sids(21, 10),
        },
        total=30,
    )
    items = await collector.collect()

    report = collector.walk_report
    assert report["completed"] is True
    assert report["interrupted_reason"] is None
    assert report["failed_pages"] == []
    assert report["items_seen"] == 30
    assert len(items) == 30


async def test_unknown_total_duplicate_tail_reaches_empty_end() -> None:
    """The live aggregate has no usable total and can repeat rows on pages
    443/444 before revealing more rows, then end with five empty pages."""
    class _UnknownTotalCollector(_AggregateCollector):
        async def fetch(self, url: str):
            if "soft/list" not in url:
                raise CollectorError(f"offline detail fetch: {url}")
            self.list_calls.append(url)
            page = int(url.split("page=")[1])
            return _FakeResponse(_legacy_html(self._pages.get(page, [])), url)

    collector = _UnknownTotalCollector(
        pages={
            1: [1, 2],
            2: [1],
            3: [2],
            4: [3],
            5: [3],
        },
        total=0,
    )
    items = await collector.collect()

    report = collector.walk_report
    assert report["completed"] is True
    assert report["interrupted_reason"] is None
    assert report["failed_pages"] == []
    assert report["items_seen"] == 3
    assert report["pages"] == 10
    assert len(items) == 3


async def test_fresh_ids_every_page_walk_to_total_completes() -> None:
    pages: dict[int, list[int]] = {
        page: _sids((page - 1) * 10 + 1, 10) for page in range(1, 11)
    }
    collector = _AggregateCollector(pages=pages, total=100)
    items = await collector.collect()

    report = collector.walk_report
    assert report["completed"] is True
    assert report["interrupted_reason"] is None
    assert report["failed_pages"] == []
    assert report["items_seen"] == 100
    assert {item.store_item_id for item in items} == {
        str(sid) for sid in _sids(1, 100)
    }


async def test_empties_end_path_still_completes() -> None:
    """No usable total: EMPTY_STOP consecutive empty pages remain the
    end-of-catalog signal (mirrors test_qihoo360_walk_report.py)."""
    collector = _EmptiesCollector()
    items = await collector.collect()

    report = collector.walk_report
    assert report["completed"] is True
    assert report["interrupted_reason"] is None
    assert report["failed_pages"] == []
    assert len(items) == 1
