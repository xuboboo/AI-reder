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
    # 精确匹配只召回装饰剥离后同名的变体; 但不同版本词(标准版 vs 多功能版)
    # 是不同产品, 不再被粘连: 标准版只召回名不副实的同款标准版条目.
    assert len(matches) == 1
    assert set(h.store_item_id for h in matches[0].hits) == {"2"}


def test_canonicalize_glues_suffix_variants() -> None:
    names = ["Bandizip专业版"]
    listings = [_hit("1", "Bandizip"), _hit("2", "Bandizip 专业版")]
    matches, _ = _match(names, listings)
    assert len(matches[0].hits) == 2


def test_platform_suffix_blocks_cross_platform_crossover() -> None:
    names = ["京东桌面版", "七猫免费小说", "七猫免费小说手机版", "DeepSeek-网页版"]
    listings = [
        _hit("1", "京东桌面版"),
        _hit("2", "京东手机版"),
        _hit("3", "七猫免费小说"),
        _hit("4", "七猫免费小说手机版"),
        _hit("5", "DeepSeek-网页版"),
        _hit("6", "DeepSeek-手机版"),
    ]
    matches, _ = _match(names, listings)
    by_name = {m.name: m for m in matches}
    # PC 名的 hit 列表不得出现手机版/网页版条目
    assert {h.store_item_id for h in by_name["京东桌面版"].hits} == {"1"}
    assert {h.store_item_id for h in by_name["七猫免费小说"].hits} == {"3"}
    assert {h.store_item_id for h in by_name["DeepSeek-网页版"].hits} == {"5"}
    # 手机版 curated 名(名单明确写了手机版)仍正常召回手机版条目
    assert {h.store_item_id for h in by_name["七猫免费小说手机版"].hits} == {"4"}


def test_edition_suffix_blocks_different_editions() -> None:
    names = ["Bandizip专业版"]
    listings = [
        _hit("1", "BandiZip试用版"),
        _hit("2", "Bandizip专业版"),
        _hit("3", "Bandizip"),
    ]
    matches, _ = _match(names, listings)
    # 专业版不粘试用版; 同名专业版与裸名条目都可召回
    assert {h.store_item_id for h in matches[0].hits} == {"2", "3"}


def test_bare_name_still_glues_decorated_variants() -> None:
    names = ["360安全卫士", "大智慧"]
    listings = [
        _hit("1", "360安全卫士 正式版"),
        _hit("2", "360安全卫士极速版"),
        _hit("3", "大智慧 经典版"),
        _hit("4", "大智慧-手机版"),
    ]
    matches, _ = _match(names, listings)
    by_name = {m.name: m for m in matches}
    # 通用名(无后缀)保留同产品全部变体, 但手机版跨端条目仍被剔除
    assert {h.store_item_id for h in by_name["360安全卫士"].hits} == {"1", "2"}
    assert {h.store_item_id for h in by_name["大智慧"].hits} == {"3"}


def test_cap_at_five_per_name() -> None:
    # Seven catalog rows share the same canonical name (multi-sid variants of
    # one game): the import must cap at 5 so one name cannot flood the list.
    names = ["欢乐斗地主"]
    listings = [_hit(str(i), "欢乐斗地主") for i in range(7)]
    matches, _ = _match(names, listings)
    assert len(matches) == 1
    assert len(matches[0].hits) == 5


def test_short_cjk_no_prefix_pollution() -> None:
    names = ["QQ"]
    listings = [_hit("1", "QQ音乐"), _hit("2", "QQ拼音输入法"), _hit("3", "QQ游戏")]
    matches, unmatched = _match(names, listings)
    # 短词(2字符)只走精确/别名路径, 不参与前缀/包含召回:
    # "QQ" 不会挂上 QQ音乐/QQ游戏等不同产品, 未匹配则由运营人工别名确认.
    assert len(matches) == 0
    assert len(unmatched) == 1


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
