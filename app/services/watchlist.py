"""Watch-list import and matching: map operator-curated names onto store listings.

Matching ladder (precision over recall — a wrong watch entry silently watches
the wrong software, which is worse than leaving a name unmatched for manual
alias mapping):

  1. operator-verified alias table (data/watch_aliases.txt)
  2. exact canonical match (normalized + decoration-stripped spelling)
  3. conservative fuzzy (>=97) only for names of 4+ canonical chars whose
     candidate length is within +-4 — too-close spellings only.

No containment/prefix/substring matching: those glue "微信" onto
"微信小程序母版", "QQ" onto "QQ游戏版", or short tokens like EA/EC/QQ/网络
onto unrelated entries.
"""

from __future__ import annotations

import re
import heapq
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from rapidfuzz import fuzz

from app.services.normalization import normalize_name

FUZZY_THRESHOLD = 97
FUZZY_MIN_NAME_LEN = 4       # shorter curated names only use exact/alias paths
FUZZY_MAX_LEN_DELTA = 4      # candidate length must be within +-4 chars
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

# Cross-platform suffixes: stripping them is fine for recall, but a curated
# PC name must never glue onto a mobile/web-version listing (京东桌面版 is NOT
# 京东手机版; DeepSeek-网页版 is NOT DeepSeek-手机版). Presence must match.
_PLATFORM_PATTERN = re.compile(
    r"手游电脑版|手机版|手机端|移动版|网页版|手游版|云手机|安卓版|安卓|苹果版|iOS版?",
    re.I,
)

# Edition suffixes: two different editions are different artifacts
# (Firefox 标准版 vs 多功能版, Bandizip专业版 vs BandiZip试用版). When the
# curated name carries an edition suffix, the hit must carry the same one —
# or be the bare undecorated name.
_EDITION_PATTERN = re.compile(
    r"多功能版|标准版|正式版|官方版|专业版|升级版|专版|极速版|旗舰版|豪华版|绿色版|便携版|"
    r"纯净版|去广告版|流畅版|清爽版|体验版|内测版|试用版|免费版|经典版|高清版|全能版|"
    r"家庭版|个人版|企业版|社区版|测试版|稳定版|简体中文版|精装版|怀旧版",
    re.I,
)


@dataclass(slots=True)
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


def variant_compatible(curated: str, listing_name: str) -> bool:
    """Post-hit variant gate: decor-suffixed names must not glue different products.

    Canonicalization strips decoration suffixes for recall, but the final hits
    must respect the suffix the operator actually wrote:
      - platform suffixes (手机版/网页版/手游版…) must match on both sides
        (京东桌面版 is NOT 京东手机版; DeepSeek-网页版 is NOT DeepSeek-手机版);
      - when the curated name carries an edition suffix (标准版/专业版/免费版…),
        the hit must carry the same one — different edition (Firefox 标准版 vs
        多功能版, Bandizip专业版 vs BandiZip试用版) or nothing at all
        (bare-name listings stay recallable from an edition-specific lookup).
    """
    if set(_PLATFORM_PATTERN.findall(curated)) != set(_PLATFORM_PATTERN.findall(listing_name)):
        return False
    curated_editions = set(_EDITION_PATTERN.findall(curated))
    listing_editions = set(_EDITION_PATTERN.findall(listing_name))
    return not (curated_editions and listing_editions and curated_editions != listing_editions)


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


@dataclass(slots=True)
class ListingIndex:
    exact: dict[str, list[ListingHit]] = field(default_factory=lambda: defaultdict(list))
    by_key: dict[tuple[str, str], ListingHit] = field(default_factory=dict)
    by_length: dict[int, list[tuple[str, ListingHit]]] = field(default_factory=lambda: defaultdict(list))

    def add(self, hit: ListingHit) -> None:
        canonical = _canonicalize(hit.name)
        self.exact[canonical].append(hit)
        self.by_key[(hit.source, hit.store_item_id)] = hit
        if canonical:
            self.by_length[len(canonical)].append((canonical, hit))


def build_listing_index(listings) -> ListingIndex:
    result = ListingIndex()
    for hit in listings:
        result.add(hit)
    return result


def match_names(
    names: list[str],
    listings: list[ListingHit] | ListingIndex,
    aliases: dict[str, list[tuple[str, str]]] | None = None,
) -> tuple[list[MatchResult], list[dict[str, str]]]:
    """Return (matches, unmatched). One MatchResult per unique curated name.

    aliases: operator-verified name -> [(source, sid)] mappings; pass an empty
    dict from tests to isolate fixture behaviour from data/watch_aliases.txt.
    """
    if aliases is None:
        aliases = _load_aliases()
    prepared = listings if isinstance(listings, ListingIndex) else build_listing_index(listings)
    index, listing_by_key, pool_by_len = prepared.exact, prepared.by_key, prepared.by_length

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
        # 0) operator-verified alias mapping
        alias_hits = [
            listing_by_key[(src, sid)]
            for src, sid in aliases.get(raw_name_key(name), [])
            if (src, sid) in listing_by_key
        ]
        hits = alias_hits
        fuzzy_used = bool(alias_hits)

        # 1) exact canonical match
        if not hits and normalized:
            hits = [
                hit
                for hit in index.get(normalized, [])
                if variant_compatible(name, hit.name)
            ]

        # 2) conservative fuzzy: 4+ char names, near-equal length only
        if not hits and normalized and len(normalized) >= FUZZY_MIN_NAME_LEN:
            lo = len(normalized) - FUZZY_MAX_LEN_DELTA
            hi = len(normalized) + FUZZY_MAX_LEN_DELTA
            def eligible():
                order = 0
                for length in range(lo, hi + 1):
                    for canonical, hit in pool_by_len.get(length, ()):
                        order += 1
                        score = fuzz.ratio(normalized, canonical, score_cutoff=FUZZY_THRESHOLD)
                        if score >= FUZZY_THRESHOLD and not _ARTIFACT_BLACKLIST.search(hit.name) and variant_compatible(name, hit.name):
                            yield score, -order, hit
            # The negative sequence number preserves stable ties from the old sort.
            hits = [row[2] for row in heapq.nlargest(MAX_MATCHES_PER_NAME, eligible(), key=lambda row: (row[0], row[1]))]
            if hits:
                fuzzy_used = True

        if not hits:
            unmatched.append({"name": name, "reason": classify_unmatched(name)})
            continue

        hits = hits[:MAX_MATCHES_PER_NAME]
        matches.append(MatchResult(name=name, fuzzy_used=fuzzy_used, hits=hits))

    return matches, unmatched
