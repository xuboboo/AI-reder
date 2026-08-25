"""Prose-in-version-slot guard (v7).

Legacy parser damage captured marketing copy in the version slot —
"15继承了这一传统", "2026年最新官方正式", "64位". Thirteen events ever fired
from those flips; 14 catalog rows still carry prose and would fire once more
while healing. Both ingestion and comparison are now guarded.
"""
from __future__ import annotations

from bs4 import BeautifulSoup

from app.collectors.tencent import TencentCollector
from app.services.collector_runner import _prose_version_flip
from app.services.normalization import has_cjk


def test_has_cjk() -> None:
    assert has_cjk("15继承了这一传统")
    assert has_cjk("2026年最新官方正式")
    assert not has_cjk("15.0.0.373")
    assert not has_cjk(None)
    assert not has_cjk("2012-02-14")


def test_prose_flip_guard() -> None:
    # real incidents, both directions
    assert _prose_version_flip("15继承了这一传统", "15.0")
    assert _prose_version_flip("2026年最新官方正式", "1.0")
    assert _prose_version_flip("64位", "5.0")
    assert _prose_version_flip("2是最有意思的", "2.0")
    # clean-to-clean never trips
    assert not _prose_version_flip("17.0", "17.0.387")
    assert not _prose_version_flip(None, "1.0")


def test_extractor_rejects_prose_candidates() -> None:
    text = "版本：15继承了这一传统\nVEGAS Pro 15 官方下载"
    # without rejection the old pattern captured the whole sentence
    raw = TencentCollector._match_labeled_value(text, [r"版本(?:号)?"], r"[vV]?\d[\w.+_-]{0,80}")
    assert raw == "15继承了这一传统"
    # with the CJK rejection nothing prose-shaped survives
    clean = TencentCollector._match_labeled_value(
        text, [r"版本(?:号)?"], r"[vV]?\d[\w.+_-]{0,80}", reject=has_cjk
    )
    assert clean is None


def test_extractor_still_accepts_real_versions() -> None:
    html = "<div>版本：15.0</div>"
    soup = BeautifulSoup(html, "html.parser")
    value = TencentCollector._match_labeled_value(
        soup.get_text(), [r"版本(?:号)?"], r"[vV]?\d[\w.+_-]{0,80}", reject=has_cjk
    )
    assert value == "15.0"
