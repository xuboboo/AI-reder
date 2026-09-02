"""Walk completeness reporting for the qihoo360 (baoku) collector.

The runner reads `collector.walk_report` to decide whether a run gets
SUCCEEDED or PARTIAL and whether a first crawl may close the notification
baseline. The baoku collector published no report at all, so a walk truncated
by list-page failures looked exactly like full coverage.
"""
from __future__ import annotations

import asyncio

import pytest

from app.collectors.base import CollectorError, SourceHTTPError
from app.collectors.qihoo360 import BAOKU_CATS, Qihoo360Collector
from app.config import Settings


class _FakeResponse:
    def __init__(self, html: str, url: str) -> None:
        self.text = html
        self.content = html.encode("utf-8")
        self.status_code = 200
        self.headers = {"content-type": "text/html"}
        self.url = url


def _list_html(sids: list[int]) -> str:
    rows = "".join(
        f'<li sid="{sid}"><h1 title="soft{sid}">soft{sid}</h1></li>' for sid in sids
    )
    return f"<html><body><ul>{rows}</ul></body></html>"


class _WalkCollector(Qihoo360Collector):
    """Offline collector: page 1 of every category has rows, the rest are empty."""

    def __init__(self, *, fail_cat: int | None = None) -> None:
        super().__init__(settings=Settings(qihoo360_request_delay_seconds=0.0))
        self._fail_cat = fail_cat
        self.list_calls: list[str] = []

    async def fetch(self, url: str):
        if "/soft/show/" in url:
            # Keep the test offline: detail enrichment falls back to list data.
            raise CollectorError(f"offline detail fetch: {url}")
        self.list_calls.append(url)
        cat = int(url.split("catId=")[1].split("&")[0])
        page = int(url.split("page=")[1])
        if self._fail_cat is not None and cat == self._fail_cat and page == 2:
            raise SourceHTTPError("HTTP 500", kind="server_error", url=url, status_code=500)
        sids = [cat * 1000 + page] if page == 1 else []
        return _FakeResponse(_list_html(sids), url)


@pytest.fixture(autouse=True)
def _fast_sleep(monkeypatch):
    async def _instant(_seconds: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _instant)


async def test_full_walk_reports_completed() -> None:
    collector = _WalkCollector()
    items = await collector.collect()

    report = collector.walk_report
    assert report["completed"] is True
    assert report["interrupted_reason"] is None
    assert report["failed_pages"] == []
    assert report["categories_completed"] == len(BAOKU_CATS) == report["categories"]
    assert len(items) == len(BAOKU_CATS)


async def test_failed_list_page_reports_incomplete() -> None:
    collector = _WalkCollector(fail_cat=BAOKU_CATS[1])
    await collector.collect()

    report = collector.walk_report
    assert report["completed"] is False
    assert report["interrupted_reason"] == "list_page_failed"
    assert len(report["failed_pages"]) == 1
    assert f"catId={BAOKU_CATS[1]}" in report["failed_pages"][0]
    assert report["categories_completed"] == len(BAOKU_CATS) - 1
