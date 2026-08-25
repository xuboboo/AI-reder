"""Soft-404 guard for tencent detail pages (v7).

pc.qq.com serves its custom error page with HTTP 200 and <title>404</title>.
Parsing those pages minted junk catalog rows (name="404", version copied from
the error layout's recommended-apps section) — 73 rows were found in the
catalog. parse_detail_page must raise so enrich() falls back to list data and
dead sids never re-enter the catalog.
"""
from __future__ import annotations

import pytest

from app.collectors.base import CollectedItem, CollectorError
from app.collectors.tencent import TencentCollector
from app.config import Settings


def _parse(html: str):
    collector = TencentCollector(settings=Settings(tencent_request_delay_seconds=0))
    base = CollectedItem(source="tencent", store_item_id="60449", name="404", version_claimed="2.8")
    return collector.parse_detail_page(html, "https://pc.qq.com/detail/9/detail_60449.html", base)


def test_soft404_title_raises() -> None:
    html = "<html><head><title>404</title></head><body>腾讯软件中心 推荐应用 版本2.8</body></html>"
    with pytest.raises(CollectorError, match="soft-404"):
        _parse(html)


def test_chinese_notfound_title_raises() -> None:
    html = "<html><head><title>页面不存在</title></head></html>"
    with pytest.raises(CollectorError, match="soft-404"):
        _parse(html)


def test_normal_page_still_parses() -> None:
    html = "<html><head><title>微信 腾讯软件中心</title></head><body>版本：4.1.13.7</body></html>"
    item = _parse(html)
    assert item.version_claimed == "4.1.13.7"
