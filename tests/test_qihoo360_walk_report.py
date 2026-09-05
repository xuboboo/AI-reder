"""Walk completeness reporting for the qihoo360 (baoku) collector.

The runner reads `collector.walk_report` to decide whether a run gets
SUCCEEDED or PARTIAL and whether a first crawl may close the notification
baseline. The baoku collector published no report at all, so a walk truncated
by list-page failures looked exactly like full coverage.

Now the walk is driven by the official per-category data-total: a category is
complete only when its rows sum to the store-reported count, and a walk that
stopped early (empty pages before the total) is reported truncated.
"""
from __future__ import annotations

import asyncio
import re

import pytest

from app.collectors.base import CollectorError, SourceHTTPError
from app.collectors.qihoo360 import BAOKU_CATEGORIES, Qihoo360Collector
from app.config import Settings

DETAIL_RE = re.compile(r"baoku\.360\.cn/[a-z0-9]{4,8}/\d+\.html")


class _FakeResponse:
    def __init__(self, html: str, url: str) -> None:
        self.text = html
        self.content = html.encode("utf-8")
        self.status_code = 200
        self.headers = {"content-type": "text/html"}
        self.url = url


def _legacy_html(sids: list[int]) -> str:
    rows = "".join(
        f'<li sid="{sid}"><h1 title="soft{sid}">soft{sid}</h1></li>' for sid in sids
    )
    return f"<html><body><ul>{rows}</ul></body></html>"


class _WalkCollector(Qihoo360Collector):
    """Offline collector walking the aggregate /soft/list channel.

    One full page then one empty page stands in for the 380-page real walk;
    !fail walk completes with exactly one row per fake page.
    """

    def __init__(self) -> None:
        super().__init__(settings=Settings(qihoo360_request_delay_seconds=0.0))
        self.list_calls: list[str] = []

    async def fetch(self, url: str):
        if "soft/list" not in url:
            raise CollectorError(f"offline detail fetch: {url}")
        self.list_calls.append(url)
        page = int(url.split("page=")[1])
        sids = [page] if page == 1 else []
        return _FakeResponse(_legacy_html(sids), url)


class _TruncatedCollector(Qihoo360Collector):
    """Aggregate page claims a total but serves no rows at all (page 1 empty)."""

    async def fetch(self, url: str):
        if "soft/list" not in url:
            raise CollectorError(f"offline detail fetch: {url}")
        slug = url.split("baoku.360.cn/")[1].split("/")[0]
        html = (
            '<html><body><ul class="mainList indexNormalList" data-total="50" '
            'data-current-page="1" data-type="%s"></ul></body></html>' % slug
        )
        return _FakeResponse(html, url)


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
    assert len(items) == 1


async def test_empty_pages_before_reported_total_mark_truncated() -> None:
    collector = _TruncatedCollector()
    await collector.collect()

    report = collector.walk_report
    assert report["completed"] is False
    assert report["interrupted_reason"] == "category_truncated"
    assert any("incomplete" in page for page in report["failed_pages"])
