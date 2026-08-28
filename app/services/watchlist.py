"""Watch-list import and matching: map operator-curated names onto store listings.

The operator maintains a plain-text list of popular software names. Each name
is normalized and matched against both catalogs (tencent + qihoo360):
exact match on normalized_name first, then conservative fuzzy (>=98) so
variants like "Firefox 标准版" can still glue to "Firefox火狐浏览器" without
false-positive merges on short CJK names.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field

from rapidfuzz import fuzz

from app.services.normalization import normalize_name

FUZZY_THRESHOLD = 98
MAX_MATCHES_PER_NAME = 5

# Decoration suffixes/prefixes that commonly separate one store entry from
# its display variants (Firefox 标准版 vs Firefox火狐浏览器, 微信 vs 微信PC版).
# Stripped before exact/fuzzy matching so variants still glue together.
_DECOR_PATTERN = re.compile(
    r"(标准版|多功能版|正式版|官方版|专业版|升级版|专版|极速版|旗舰版|豪华版|绿色版|便携版|"
    r"纯净版|去广告版|流畅版|清爽版|体验版|内测版|试用版|免费版|经典版|高清版|全能版|"
    r"浏览器版|网页版|电脑版|桌面版|PC版|简体中文版|中文版)"
)


@dataclass
class ListingHit:
    source: str
    store_item_id: str
    listing_id: str
    name: str
    is_active: bool
    has_detail_url: bool


@dataclass
class MatchResult:
    name: str
    fuzzy_used: bool
    hits: list[ListingHit] = field(default_factory=list)


def classify_unmatched(name: str) -> str:
    """Best-effort label explaining why a curated name matched nothing."""
    if re.search(r"手机版|手游|网页版|安卓|Android|iOS|移动版", name, re.I):
        return "疑似移动端(手机版/手游版等)"
    if re.search(r"驱动|银行|网银|控件|数字证书|Key|密钥|安全组件", name, re.I):
        return "疑似银行/驱动/安全控件类"
    return "商店目录中未收录"


def _canonicalize(name: str) -> str:
    """Match-spelling canonical form: normalize + strip decoration suffixes."""
    return _DECOR_PATTERN.sub("", normalize_name(name))


def _index_by_normalized(listings: list[ListingHit]) -> dict[str, list[ListingHit]]:
    idx: dict[str, list[ListingHit]] = defaultdict(list)
    for hit in listings:
        idx[_canonicalize(hit.name)].append(hit)
    return idx


def match_names(
    names: list[str],
    listings: list[ListingHit],
) -> tuple[list[MatchResult], list[dict[str, str]]]:
    """Return (matches, unmatched). One MatchResult per unique curated name."""
    index = _index_by_normalized(listings)
    # Fuzzy candidate index by first character; keeps long CJK names O(nearby)
    # instead of a full O(len(listings)) scan per unmatched name.
    pools: dict[str, list[tuple[str, ListingHit]]] = defaultdict(list)
    for hit in listings:
        hn = _canonicalize(hit.name)
        if not hn:
            continue
        pools[hn[0]].append((hn, hit))

    matches: list[MatchResult] = []
    unmatched: list[dict[str, str]] = []
    seen = set()

    for raw in names:
        name = raw.strip()
        if not name:
            continue
        if name in seen:
            continue
        seen.add(name)

        normalized = _canonicalize(name)
        exact_hits = index.get(normalized, [])
        fuzzy_used = False
        if exact_hits:
            hits = exact_hits
        else:
            candidates = pools.get(normalized[0] if normalized else "", []) if normalized else []
            scored = [(fuzz.ratio(normalized, hn), hit) for hn, hit in candidates]
            strong = [hit for score, hit in scored if score >= FUZZY_THRESHOLD]
            if strong:
                hits = strong
                fuzzy_used = True
            else:
                unmatched.append({"name": name, "reason": classify_unmatched(name)})
                continue

        hits = hits[:MAX_MATCHES_PER_NAME]
        matches.append(MatchResult(name=name, fuzzy_used=fuzzy_used, hits=hits))

    return matches, unmatched
