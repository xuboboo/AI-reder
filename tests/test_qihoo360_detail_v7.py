# Baoku detail-page parser for the qihoo360 collector (v7).
#
# baoku.360.cn show pages render labeled attribute pairs (span.type-name /
# span.type-info). The parser maps 版本/更新时间 into version_claimed and
# store_date, rejects prose versions, and raises on soft-404 shells so dead
# appids fall back to list data instead of minting junk rows.
from __future__ import annotations

import pytest

from app.collectors.base import CollectedItem, CollectorError
from app.collectors.qihoo360 import Qihoo360Collector
from app.config import Settings


def _parse(html: str):
    collector = Qihoo360Collector(settings=Settings(qihoo360_request_delay_seconds=0))
    base = CollectedItem(source=
                         "qihoo360",
                         store_item_id="600003261",
                         name="WorkBuddy",
                         version_claimed=None)
    return collector.parse_detail_page(html, "https://baoku.360.cn/soft/show/appid/600003261", base)


def test_real_fixture_parses_version_and_date() -> None:
    html = open("tests/fixtures/qihoo360_detail.html", encoding="utf-8").read()
    item = _parse(html)
    assert item.version_claimed == "5.3.5"
    assert item.store_date is not None and item.store_date.year == 2026


def test_soft404_shell_raises() -> None:
    html = "<html><head><title>404</title></head><body>error</body></html>"
    with pytest.raises(CollectorError, match="soft-404"):
        _parse(html)


def test_prose_version_is_rejected() -> None:
    html = ("<html><head><title>某软件下载</title></head><body>"
            "<span class=\"type-name\">版本</span>"
            "<span class=\"type-info\">2026年最新官方正式</span></body></html>")
    with pytest.raises(CollectorError):
        _parse(html)