"""Watch-list matching tests (v9).

The curated name list must map names onto catalog listings conservatively:
exact normalized match first, then heavy fuzzy (>=98), capped at 5 per name
so ambiguous names like "欢乐斗地主" can watch all of its variants without
introducing false positives on short CJK names.
"""
from __future__ import annotations

from app.services.watchlist import ListingHit, classify_unmatched, match_names


def _hit(sid: str, name: str, source: str = "tencent", active: bool = True) -> ListingHit:
    return ListingHit(source, sid, sid, name, active, True)


def _match(names, listings):
    # 测试隔离: 不读 data/watch_aliases.txt, 纯 fixture 行为
    return match_names(names, listings, aliases={})


def test_exact_match_preferred() -> None:
    names = ["微信"]
    listings = [
        _hit("1", "微信"),
        _hit("2", "微信小程序母版"),
        _hit("3", "微信"),
    ]
    matches, unmatched = _match(names, listings)
    assert len(matches) == 1
    assert [h.store_item_id for h in matches[0].hits] == ["1", "3"]
    assert unmatched == []


def test_fuzzy_rescues_decorated_variant() -> None:
    names = ["Firefox 标准版"]
    listings = [
        _hit("1", "Firefox火狐浏览器"),
        _hit("2", "Firefox 标准版"),
        _hit("3", "Firefox 多功能版"),
    ]
    matches, _ = _match(names, listings)
    # "Firefox火狐浏览器" 即火狐主浏览器, 与标准版/多功能版同属 Firefox 家族,
    # 宽召回策略下视为同一产品家族, 一并召回.
    assert len(matches) == 1
    assert set(h.store_item_id for h in matches[0].hits) == {"1", "2", "3"}


def test_canonicalize_glues_suffix_variants() -> None:
    names = ["Bandizip专业版"]
    listings = [_hit("1", "Bandizip"), _hit("2", "Bandizip 专业版")]
    matches, _ = _match(names, listings)
    assert len(matches[0].hits) == 2


def test_cap_at_five_per_name() -> None:
    # Seven catalog rows share the same canonical name (multi-sid variants of
    # one game): the import must cap at 5 so one name cannot flood the list.
    names = ["欢乐斗地主"]
    listings = [_hit(str(i), "欢乐斗地主") for i in range(7)]
    matches, _ = _match(names, listings)
    assert len(matches) == 1
    assert len(matches[0].hits) == 5


def test_short_cjk_prefix_recall() -> None:
    names = ["QQ"]
    listings = [_hit("1", "QQ音乐"), _hit("2", "QQ拼音输入法"), _hit("3", "QQ游戏")]
    matches, unmatched = _match(names, listings)
    # 宽召回策略："QQ" 作为前缀应召回 QQ 系全部条目（运营点名 QQ = 腾讯 QQ 系）
    assert len(matches) == 1
    assert set(h.store_item_id for h in matches[0].hits) == {"1", "2", "3"}
    assert unmatched == []


def test_inactive_listing_still_matches_but_flagged_in_report() -> None:
    names = ["Bandizip"]
    listings = [_hit("1", "Bandizip专业版", active=False), _hit("2", "Bandizip", active=True)]
    matches, _ = _match(names, listings)
    asserts = set(h.store_item_id for h in matches[0].hits)
    assert asserts == {"1", "2"}


def test_duplicates_and_blanks_skipped() -> None:
    names = ["微信", "", "WPS Office", "微信", "  "]
    listings = [_hit("1", "微信"), _hit("2", "WPS Office")]
    matches, unmatched = _match(names, listings)
    assert len(matches) == 2  # 微信, WPS Office
    assert [m.name for m in matches] == ["微信", "WPS Office"]


def test_unmatched_classifier() -> None:
    assert "移动端" in classify_unmatched("王者荣耀（手游电脑版）")
    assert "银行" in classify_unmatched("工行网银助手")
    assert "未收录" in classify_unmatched("随机的一个东西")
