# Baoku detail-page parser for the qihoo360 collector (v7).
#
# baoku.360.cn show pages render labeled attribute pairs (span.type-name /
# span.type-info). The parser maps 版本/更新时间 into version_claimed and
# store_date, rejects prose versions, and raises on soft-404 shells so dead
# appids fall back to list data instead of minting junk rows.
from __future__ import annotations

from pathlib import Path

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
    html = Path("tests/fixtures/qihoo360_detail.html").read_text(encoding="utf-8")
    item = _parse(html)
    assert item.version_claimed == "5.3.5"
    assert item.store_date is not None and item.store_date.year == 2026


def test_soft404_shell_raises() -> None:
    html = "<html><head><title>404</title></head><body>error</body></html>"
    with pytest.raises(CollectorError, match="soft-404"):
        _parse(html)


def test_generic_soft404_shell_without_product_block_raises() -> None:
    html = '<html><title>360软件管家</title>' + ('x' * 7500) + '</html>'
    with pytest.raises(CollectorError, match="soft-404 baoku shell"):
        _parse(html)


def test_redirected_soft404_url_raises_even_with_product_block() -> None:
    collector = Qihoo360Collector(settings=Settings(qihoo360_request_delay_seconds=0))
    base = CollectedItem(source="qihoo360", store_item_id="600003261", name="WorkBuddy")
    html = ('<html><title>360软件管家</title><h1 class="soft-name">推荐软件</h1>'
            + ('x' * 7500) + '</html>')
    with pytest.raises(CollectorError, match="soft-404 baoku shell"):
        collector.parse_detail_page(html, "https://baoku.360.cn/404.html", base)


def test_prose_version_is_rejected() -> None:
    html = ("<html><head><title>某软件下载</title></head><body>"
            "<span class=\"type-name\">版本</span>"
            "<span class=\"type-info\">2026年最新官方正式</span></body></html>")
    with pytest.raises(CollectorError):
        _parse(html)

def test_list_row_without_icon_does_not_crash_the_walk() -> None:
    """A baoku list row missing img.mainListIcon must parse, not raise.

    Every other optional field in parse_list_page is None-guarded; the icon
    lookup was not, so one malformed row raised AttributeError out of
    collect_iter and failed the whole crawl run.
    """
    collector = Qihoo360Collector(settings=Settings(qihoo360_request_delay_seconds=0))
    html = '<html><body><ul><li sid="600003261"><h1 title="WorkBuddy">WorkBuddy</h1></li></ul></body></html>'
    items, _ = collector.parse_list_page(html, "https://baoku.360.cn/soft/list?catId=0&page=1")
    assert len(items) == 1
    assert items[0].store_item_id == "600003261"
    assert items[0].icon_url is None
    assert items[0].detail_url == "https://baoku.360.cn/xtgj/600003261.html"


def test_2026_redesign_hero_meta_parses_version_and_date() -> None:
    """360 baoku 2026-12 redesign: .bk-hero-meta-item label/value pairs, h1 name."""
    html = (
        '<html><head><title>打印机纸张自定义工具官方下载-360软件宝库</title></head><body>'
        '<h1>打印机纸张自定义工具</h1>'
        '<div class="bk-hero-meta">'
        '<div class="bk-hero-meta-item"><div class="bk-hero-meta-label">版本</div>'
        '<div class="bk-hero-meta-value">1.0.0.1</div></div>'
        '<div class="bk-hero-meta-item"><div class="bk-hero-meta-label">更新时间</div>'
        '<div class="bk-hero-meta-value">2017-05-09</div></div>'
        '<div class="bk-hero-meta-item"><div class="bk-hero-meta-label">大小</div>'
        '<div class="bk-hero-meta-value">1.59 MB</div></div>'
        '</div>' + ('x' * 4000) + '</body></html>'
    )
    item = _parse(html)
    assert item.version_claimed == "1.0.0.1"
    assert item.name == "打印机纸张自定义工具"
    assert item.store_date is not None and item.store_date.year == 2017
