"""Watch-list import and matching: map operator-curated names onto store listings.

The operator maintains a plain-text list of popular software names. Each name
is normalized and matched against both catalogs (tencent + qihoo360) using a
wide-recall ladder so store-side spelling variants still glue together:

  1. exact canonical match
  2. containment (query is a substring of a store name, or vice versa)
  3. prefix match
  4. fuzzy (>=90) over the full pool with length pre-filter (no first-char
     bucketing — variants may share no first character at all)
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from rapidfuzz import fuzz

from app.services.normalization import normalize_name

FUZZY_THRESHOLD = 90
MIN_UNIQUE_ANCHOR = 2  # containment/prefix matches need more than 2 chars to matter
MAX_MATCHES_PER_NAME = 5

# Descriptor words that mark a store entry as a DIFFERENT artifact from the
# curated name. Only strict different-products (mini-game shells) are filtered:
# "微信" must not merge with "微信小程序母版", but "微信输入法" and common
# sibling utilities stay recallable.
_ARTIFACT_BLACKLIST = re.compile(
    r"微信小游戏|小游戏|母版|评测|专题|合集|周边|礼包|CDK|攻略"
)

# Decoration suffixes/prefixes that commonly separate one store entry from
# its display variants (Firefox 标准版 vs Firefox火狐浏览器, 微信 vs 微信PC版).
# Stripped before exact/fuzzy matching so variants still glue together.
_DECOR_PATTERN = re.compile(
    r"(标准版|多功能版|正式版|官方版|专业版|升级版|专版|极速版|旗舰版|豪华版|绿色版|便携版|"
    r"纯净版|去广告版|流畅版|清爽版|体验版|内测版|试用版|免费版|经典版|高清版|全能版|"
    r"浏览器版|网页版|电脑版|桌面版|PC版|简体中文版|中文版|"
    r"手机版|单机版|官方正版|客户端|家庭版|个人版|企业版|社区版|测试版|稳定版|"
    r"64位|32位|x64|x86)"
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


def raw_name_key(name: str) -> str:
    """Key used for alias-table lookups: trimmed, lowercased."""
    return name.strip().lower()


def _index_by_normalized(listings: list[ListingHit]) -> dict[str, list[ListingHit]]:
    idx: dict[str, list[ListingHit]] = defaultdict(list)
    for hit in listings:
        idx[_canonicalize(hit.name)].append(hit)
    return idx


def _load_aliases() -> dict[str, list[tuple[str, str]]]:
    """Load operator-verified name -> (source, sid) mappings.

    data/watch_aliases.txt: one line per mapping, format
    <curated-name><TAB><source>:<sid>(<store-name>). These skip the fuzzy
    ladder outright: the operator manually confirmed the store entry.
    """
    path = Path(__file__).resolve().parent.parent.parent / "data" / "watch_aliases.txt"
    aliases: dict[str, list[tuple[str, str]]] = defaultdict(list)
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "\t" not in line:
                continue
            name, rest = line.split("\t", 1)
            name = name.strip()
            m = re.match(r"^(\w+):([\w]+)", rest.strip())
            if m:
                aliases[name].append((m.group(1), m.group(2)))
    except OSError:
        pass
    return aliases


def match_names(
    names: list[str],
    listings: list[ListingHit],
    aliases: dict[str, list[tuple[str, str]]] | None = None,
) -> tuple[list[MatchResult], list[dict[str, str]]]:
    """Return (matches, unmatched). One MatchResult per unique curated name.

    aliases: operator-verified name -> [(source, sid)] mappings; pass an empty
    dict from tests to isolate fixture behaviour from data/watch_aliases.txt.
    """
    if aliases is None:
        aliases = _load_aliases()
    index = _index_by_normalized(listings)
    listing_by_key = {(h.source, h.store_item_id): h for h in listings}
    # Full canonical pool for fuzzy/containment ladder (no first-char buckets:
    # variants like "DefenderUI" vs "Defender UI" still share enough).
    pool: list[tuple[str, ListingHit]] = [
        (hn, hit) for hit in listings
        if (hn := _canonicalize(hit.name))
    ]
    pool_by_len = sorted(pool, key=lambda t: len(t[0]))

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
        # 0) operator-verified alias mapping (bypasses fuzzy ladder)
        alias_hits = [
            listing_by_key[(src, sid)]
            for src, sid in aliases.get(raw_name_key(name), [])
            if (src, sid) in listing_by_key
        ]
        hits = alias_hits
        fuzzy_used = bool(alias_hits)

        if not hits and normalized:
            # 2) containment: name side is substring of store side or vice versa
            for hn, hit in pool:
                if min(len(normalized), len(hn)) < MIN_UNIQUE_ANCHOR:
                    continue
                if normalized in hn or hn in normalized:
                    if _ARTIFACT_BLACKLIST.search(hit.name):
                        continue
                    hits.append(hit)
                    fuzzy_used = True
            # 3) prefix match: one side starts with the other (>= 3 chars)
            if not hits and len(normalized) >= MIN_UNIQUE_ANCHOR:
                for hn, hit in pool:
                    if len(hn) < MIN_UNIQUE_ANCHOR:
                        continue
                    if hn.startswith(normalized) or normalized.startswith(hn):
                        if _ARTIFACT_BLACKLIST.search(hit.name):
                            continue
                        hits.append(hit)
                        fuzzy_used = True
            # 4) fuzzy over full pool with length pre-filter
            if not hits:
                lo, hi = max(1, len(normalized) - 6), len(normalized) + 6
                scored = [
                    (fuzz.ratio(normalized, hn), hit)
                    for hn, hit in pool
                    if lo <= len(hn) <= hi
                ]
                strong = sorted(scored, key=lambda s: -s[0])
                for score, hit in strong:
                    if score >= FUZZY_THRESHOLD:
                        hits.append(hit)
                if hits:
                    fuzzy_used = True

        if not hits:
            unmatched.append({"name": name, "reason": classify_unmatched(name)})
            continue

        hits = hits[:MAX_MATCHES_PER_NAME]
        matches.append(MatchResult(name=name, fuzzy_used=fuzzy_used, hits=hits))

    return matches, unmatched
