from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlparse

from rapidfuzz.fuzz import ratio, token_set_ratio

from app.services.normalization import normalize_name


def normalize_publisher(value: str | None) -> str:
    if not value:
        return ""
    text = normalize_name(value)
    for suffix in ("inc", "incorporated", "corp", "corporation", "ltd", "limited", "llc", "co", "company", "有限公司", "有限责任公司"):
        text = text.removesuffix(suffix)
    return text.strip()


def domain_of(url: str | None) -> str:
    if not url:
        return ""
    value = url if "://" in url else f"https://{url}"
    host = (urlparse(value).hostname or "").casefold()
    return host.removeprefix("www.")


@dataclass(slots=True)
class IdentityScore:
    score: float
    name_score: float
    publisher_score: float
    domain_score: float
    reasons: list[str]


def score_identity(
    expected_name: str,
    observed_name: str,
    expected_publisher: str | None = None,
    observed_publisher: str | None = None,
    official_url: str | None = None,
    observed_url: str | None = None,
) -> IdentityScore:
    left = normalize_name(expected_name)
    right = normalize_name(observed_name)
    name_score = max(ratio(left, right), token_set_ratio(left, right)) / 100 if left and right else 0.0
    expected_pub = normalize_publisher(expected_publisher)
    observed_pub = normalize_publisher(observed_publisher)
    publisher_score = max(ratio(expected_pub, observed_pub), token_set_ratio(expected_pub, observed_pub)) / 100 if expected_pub and observed_pub else 0.5
    expected_domain = domain_of(official_url)
    observed_domain = domain_of(observed_url)
    if expected_domain and observed_domain:
        # Only exact match or observed being a subdomain of the official domain
        # scores full marks; a parent/sibling domain of the official one must not.
        domain_score = 1.0 if expected_domain == observed_domain or observed_domain.endswith("." + expected_domain) else 0.0
    else:
        domain_score = 0.5
    score = 0.65 * name_score + 0.22 * publisher_score + 0.13 * domain_score
    reasons: list[str] = []
    reasons.append(f"名称相似度 {name_score:.0%}")
    if expected_pub and observed_pub:
        reasons.append(f"发布者相似度 {publisher_score:.0%}")
    if expected_domain and observed_domain:
        reasons.append("官方域名一致" if domain_score == 1 else "域名不一致")
    return IdentityScore(round(score, 4), round(name_score, 4), round(publisher_score, 4), round(domain_score, 4), reasons)
