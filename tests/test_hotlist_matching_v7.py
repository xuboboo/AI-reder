"""Display-bracket hygiene for store names and hot-list matching (v7).

Detail-page titles occasionally wrap the product name in a leading 【
(【抖音) while the list API reports the clean spelling (抖音). Stored
verbatim, that decoration silently breaks exact-name consumers such as the
manual hot list. These tests pin:

1. strip_display_brackets removes leading 【/[ only — inner parentheses,
   which carry real meaning, stay untouched.
2. _hot_name_variants matches both spellings so polluted rows keep their
   priority until they heal through rotation.
3. _extract_name emits the clean spelling at parse time (root fix).
"""
from __future__ import annotations

from bs4 import BeautifulSoup

from app.collectors.tencent import TencentCollector
from app.services.collector_runner import _hot_name_variants
from app.services.normalization import strip_display_brackets


def test_strip_removes_leading_fullwidth_bracket() -> None:
    assert strip_display_brackets("【微信") == "微信"
    assert strip_display_brackets("【抖音") == "抖音"


def test_strip_removes_leading_ascii_bracket_and_whitespace() -> None:
    assert strip_display_brackets("[Chrome") == "Chrome"
    assert strip_display_brackets(" 【QQ ") == "QQ"


def test_strip_keeps_meaningful_inner_parentheses() -> None:
    value = "雷电模拟器5(安卓64位版本)"
    assert strip_display_brackets(value) == value


def test_strip_handles_empty_and_none() -> None:
    assert strip_display_brackets(None) is None
    assert strip_display_brackets("【") is None
    assert strip_display_brackets("微信") == "微信"


def test_hot_name_variants_expand_decorated_forms() -> None:
    variants = _hot_name_variants({"微信", "【QQ"})
    # user-written clean name matches both spellings
    assert "微信" in variants
    assert "【微信" in variants
    # a decorated entry in the file still matches the clean catalog spelling
    assert "QQ" in variants
    assert "【QQ" in variants


def test_extract_name_returns_clean_spelling() -> None:
    html = '<a title="【抖音"><div><h1>【抖音</h1></div></a>'
    soup = BeautifulSoup(html, "html.parser")
    name = TencentCollector._extract_name(soup.find("a"), soup.find("div"))
    assert name == "抖音"
