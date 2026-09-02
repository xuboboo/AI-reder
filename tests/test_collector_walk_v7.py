"""List-walk resilience for the tencent luban pagination (v7).

A mid-walk HTTP 500 used to break out of the pagination loop silently while
the crawl run still reported SUCCEEDED, leaving the catalog tail uncompared.
These tests pin the three behaviors of the patient-retry walk:

1. A healthy walk reaches the API-reported end and reports completed=True.
2. A transient page failure is retried patiently and the walk still completes.
3. Persistent dead pages produce gaps, then abandon the tail with an explicit
   interrupted_at_offset / reason instead of pretending the walk finished.

Fake pages carry a full LUBAN_PAGE_SIZE of rows because the walk advances its
offset by the number of rows actually returned, exactly like the real API.
"""
from __future__ import annotations

import asyncio
import pathlib

import pytest

from app.collectors.base import SourceHTTPError
from app.collectors import tencent as tencent_module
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

    def __init__(
        self,
        pages: dict[int, list[int]],
        total: int,
        *,
        fail_once: dict[int, int] | None = None,
        fail_forever: set[int] | None = None,
    ) -> None:
        super().__init__(settings=Settings(tencent_request_delay_seconds=0.0))
        self._pages = pages
        self._total = total
        self._fail_once = dict(fail_once or {})
        self._fail_forever = set(fail_forever or set())
        self.calls: list[int] = []

    async def fetch(self, url: str):
        offset = int(url.split("offset=")[1].split("&")[0])
        self.calls.append(offset)
        if offset in self._fail_forever:
            raise SourceHTTPError(
                f"source server error: HTTP 500 at {offset}",
                kind="server_error",
                url=url,
                status_code=500,
            )
        if self._fail_once.get(offset):
            self._fail_once[offset] -= 1
            raise SourceHTTPError(
                f"source server error: HTTP 500 at {offset}",
                kind="server_error",
                url=url,
                status_code=500,
            )
        return _FakeResponse(_page(self._pages.get(offset, []), self._total))


def _sids(start: int, count: int) -> list[int]:
    return list(range(start, start + count))


def _sid_set(start: int, count: int) -> set[str]:
    return {str(sid) for sid in _sids(start, count)}


@pytest.fixture(autouse=True)
def _fast_sleep(monkeypatch):
    """Skip both inter-page pacing and patient-retry waits."""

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


async def test_healthy_walk_reports_completed() -> None:
    collector = _WalkCollector(
        pages={0: _sids(1, 100), 100: _sids(101, 100)},
        total=200,
    )
    items = await collector.collect()

    assert collector.walk_report["completed"] is True
    assert collector.walk_report["interrupted_at_offset"] is None
    assert collector.walk_report["gaps"] == []
    assert {item.store_item_id for item in items} == _sid_set(1, 200)


async def test_transient_failure_is_retried_and_walk_completes() -> None:
    collector = _WalkCollector(
        pages={0: _sids(1, 100), 100: _sids(101, 100), 200: [201]},
        total=201,
        fail_once={100: 1},
    )
    await collector.collect()

    report = collector.walk_report
    assert report["completed"] is True
    assert report["interrupted_at_offset"] is None
    # The failed page was retried (same offset fetched twice in a row).
    assert collector.calls.count(100) == 2
    assert report["stall_seconds"] > 0


async def test_persistent_dead_pages_abandon_tail_with_report() -> None:
    collector = _WalkCollector(
        pages={0: _sids(1, 100)},
        total=10_000,
        fail_forever={100, 200, 300},
    )
    items = await collector.collect()

    report = collector.walk_report
    # Head data still lands instead of being discarded wholesale.
    assert {item.store_item_id for item in items} == _sid_set(1, 100)
    assert report["completed"] is False
    assert report["interrupted_reason"] == "consecutive_dead_pages"
    assert report["interrupted_at_offset"] == 300
    # Each hopeless page was retried patiently before being declared dead.
    assert report["gaps"] == [100, 200, 300]
    assert collector.calls.count(100) == 3  # 1 + LUBAN_PAGE_PATIENT_RETRIES


async def test_stall_budget_abandons_before_consecutive_limit(monkeypatch) -> None:
    monkeypatch.setattr(tencent_module, "LUBAN_MAX_STALL_SECONDS", 40.0)
    collector = _WalkCollector(pages={0: _sids(0, 100)}, total=10_000, fail_forever={100})
    await collector.collect()

    report = collector.walk_report
    assert report["completed"] is False
    assert report["interrupted_reason"] == "stall_budget_exhausted"
    assert report["interrupted_at_offset"] == 100


async def test_collect_iter_matches_batch_collect() -> None:
    """The streaming generator must yield exactly what collect() returns."""
    collector = _WalkCollector(pages={0: _sids(1, 100), 100: _sids(101, 100)}, total=200)
    batch = await collector.collect()
    streamed = [item async for item in collector.collect_iter()]
    assert {i.store_item_id for i in batch} == {i.store_item_id for i in streamed}
    assert collector.walk_report["completed"] is True


async def test_empty_page_before_reported_total_is_truncation_not_completion() -> None:
    """A 200 carrying an empty list mid-catalog must not pass as the end.

    The API reports total=300 but hands back nothing at offset 100. Treating
    that as "end of catalog" (as the walk used to) reported completed=True over
    a two-thirds-missing walk, which lets the runner mark the run SUCCEEDED and
    close the notification baseline for a tail it never compared.
    """
    collector = _WalkCollector(
        pages={0: _sids(1, 100), 100: [], 200: _sids(201, 100)},
        total=300,
    )
    items = await collector.collect()

    report = collector.walk_report
    assert report["completed"] is False
    assert report["interrupted_reason"] == "empty_page_before_total"
    assert report["interrupted_at_offset"] == 100
    # Rows collected before the truncation still land in the catalog.
    assert {item.store_item_id for item in items} == _sid_set(1, 100)


async def test_empty_page_with_no_reported_total_still_completes() -> None:
    """Without a usable total, an empty page is the only end-of-catalog signal."""
    collector = _WalkCollector(pages={0: _sids(1, 100), 100: []}, total=0)
    await collector.collect()

    assert collector.walk_report["completed"] is True
    assert collector.walk_report["interrupted_reason"] is None
