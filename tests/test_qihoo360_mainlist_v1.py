"""mainList category-page parser for the qihoo360 collector (v1).

The official full catalog lives on per-category pages (/xtgj/, /bgrj/, ...)
that render 50 rows under ul.mainList with a data-total attribute. This pins
the parser against a real captured page: row anchors, ids, names, icons, and
the category total the walk uses as its completion criterion.
"""
from __future__ import annotations

from pathlib import Path

from app.collectors.qihoo360 import Qihoo360Collector
from app.config import Settings

FIXTURE = Path(__file__).parent / "fixtures" / "qihoo360_mainlist.html"


def _collector() -> Qihoo360Collector:
    return Qihoo360Collector(settings=Settings(qihoo360_request_delay_seconds=0.0))


def test_mainlist_page_parses_rows_and_total() -> None:
    html = FIXTURE.read_text(encoding="utf-8")
    collector = _collector()
    items, next_pages = collector.parse_list_page(html, "https://baoku.360.cn/xtgj/?page=1")
    assert len(items) >= 40
    assert items[0].store_item_id.isdigit()
    assert items[0].detail_url.startswith("https://baoku.360.cn/xtgj/")
    assert items[0].icon_url and items[0].icon_url.startswith("https://")
    assert items[0].name
    assert next_pages == []
    assert collector._total_from_html(html) == 12776


def test_mainlist_rows_never_share_name_with_page_chrome() -> None:
    html = FIXTURE.read_text(encoding="utf-8")
    items, _ = _collector().parse_list_page(html, "https://baoku.360.cn/xtgj/?page=1")
    names = {item.name for item in items}
    # Chrome labels (下载/首页/详情) must never be treated as software names.
    assert "下载" not in names
    assert "首页" not in names and "返回" not in names


def test_mainlist_zero_rows_falls_back_to_legacy_markup() -> None:
    """Regression: legacy ranking pages also carry the ul.mainList class
    (mainList indexNormalList) but render rows as li[sid], not anchor cards.
    If a future 360 layout reverts to that markup, the mainlist branch would
    parse zero rows and fail the whole crawl run — it must fall through to the
    li[sid] parser instead of returning an empty page."""
    html = (
        '<html><body><ul class="mainList indexNormalList">'
        '<li sid="600003261"><h1 title="WorkBuddy">WorkBuddy</h1></li>'
        '<li sid="2000008442"><h1 title="安全卫士">安全卫士</h1></li>'
        "</ul></body></html>"
    )
    items, _ = _collector().parse_list_page(
        html, "https://baoku.360.cn/xtgj/?page=1"
    )
    assert len(items) == 2
    assert {i.store_item_id for i in items} == {"600003261", "2000008442"}
    assert items[0].detail_url == "https://baoku.360.cn/soft/show/appid/600003261"
