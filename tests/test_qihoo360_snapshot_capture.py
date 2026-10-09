from __future__ import annotations

from scripts.qihoo360_full_audit import (
    CATEGORIES,
    _categories_complete,
    _capture_sitemap_page,
    _category_page_urls_from_sitemap,
)


class _Response:
    def __init__(self, text: str, url: str, status: int = 200) -> None:
        self._text = text
        self.url = url
        self.status = status

    def text(self) -> str:
        return self._text


class _Request:
    def __init__(self, responses: dict[str, _Response]) -> None:
        self.responses = responses
        self.visited: list[str] = []

    def get(self, url: str, timeout: int = 0) -> _Response:
        self.visited.append(url)
        return self.responses[url]


class _ScriptedPage:
    def __init__(self, responses: dict[str, _Response]) -> None:
        self.request = _Request(responses)
        self.waits: list[int] = []

    def wait_for_timeout(self, milliseconds: int) -> None:
        self.waits.append(milliseconds)


def _html_page(sids: list[str], *, current: int, reported_total: int) -> str:
    anchors = "".join(
        f'<a href="/xtgj/{sid}.html"><h3 title="Software {sid}">Software {sid}</h3></a>'
        for sid in sids
    )
    return (
        f'<html><ul class="mainList" data-total="{reported_total}" '
        f'data-current-page="{current}">{anchors}</ul></html>'
    )


def test_sitemap_page_inventory_uses_published_pages_not_category_data_total() -> None:
    index = "https://baoku.360.cn/sitemap.xml"
    core = "https://baoku.360.cn/sitemap_core.xml"
    sitemap_index = (
        '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"<sitemap><loc>{core}</loc></sitemap></sitemapindex>"
    )
    sitemap_core = (
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        "<url><loc>https://baoku.360.cn/xtgj/</loc></url>"
        "<url><loc>https://baoku.360.cn/xtgj_2/</loc></url>"
        "<url><loc>https://baoku.360.cn/xtgj_new/</loc></url>"
        "<url><loc>https://baoku.360.cn/xtgj_new_2/</loc></url>"
        "<url><loc>https://baoku.360.cn/bgrj/</loc></url>"
        "<url><loc>https://baoku.360.cn/xtgj_287/</loc></url>"
        "</urlset>"
    )
    page = _ScriptedPage({
        index: _Response(sitemap_index, index),
        core: _Response(sitemap_core, core),
    })

    inventory = _category_page_urls_from_sitemap(page, CATEGORIES[:2])

    assert inventory["xtgj"] == [
        "https://baoku.360.cn/xtgj/",
        "https://baoku.360.cn/xtgj_2/",
        "https://baoku.360.cn/xtgj_287/",
        "https://baoku.360.cn/xtgj_new/",
        "https://baoku.360.cn/xtgj_new_2/",
    ]
    assert inventory["bgrj"] == ["https://baoku.360.cn/bgrj/"]


def test_category_capture_deduplicates_ids_across_sort_pages() -> None:
    url_a = "https://baoku.360.cn/xtgj/"
    url_b = "https://baoku.360.cn/xtgj_new/"
    page = _ScriptedPage({
        url_a: _Response(_html_page(["100", "200"], current=1, reported_total=17751), url_a),
        url_b: _Response(_html_page(["200", "300"], current=1, reported_total=17751), url_b),
    })
    catalog: dict[str, dict] = {}
    category_sids: set[str] = set()

    first_rows = _capture_sitemap_page(page, url_a, "xtgj", "系统工具", catalog, category_sids)
    second_rows = _capture_sitemap_page(page, url_b, "xtgj", "系统工具", catalog, category_sids)

    assert first_rows == 2
    assert second_rows == 2
    assert category_sids == {"100", "200", "300"}
    assert catalog["100"]["name"] == "Software 100"


def test_snapshot_completeness_requires_every_sitemap_page() -> None:
    snapshot = {
        "categories_requested": ["xtgj"],
        "expected_pages": {"xtgj": ["page-1", "page-2"]},
        "page_errors": [],
        "categories": {
            "xtgj": {"pages_expected": 2, "pages_captured": 2, "collected": 75},
        },
        "sids": {str(sid): {} for sid in range(75)},
    }
    assert _categories_complete(snapshot) is True

    snapshot["categories"]["xtgj"]["pages_captured"] = 1
    assert _categories_complete(snapshot) is False


def test_empty_sitemap_category_is_not_a_complete_inventory() -> None:
    snapshot = {
        "categories_requested": ["xtgj"],
        "expected_pages": {"xtgj": []},
        "page_errors": [],
        "categories": {
            "xtgj": {"pages_expected": 0, "pages_captured": 0, "collected": 0},
        },
        "sids": {},
    }
    assert _categories_complete(snapshot) is False
