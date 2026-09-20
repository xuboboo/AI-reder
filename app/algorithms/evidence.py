from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from packaging.version import InvalidVersion, Version

from app.algorithms.versions import ComparableVersion, is_prerelease, normalize_version

ALGORITHM_VERSION = "evidence-fusion-v1.3"
SOURCE_TRUST = {
    "official_json": 0.98,
    "official_appcast": 0.97,
    "github_release": 0.92,
    "github_candidate": 0.68,
    "winget": 0.82,
    "catalog_verified": 0.78,
    "store_search": 0.74,  # live 360/name search — good for Chinese desktop apps
    "catalog": 0.70,  # crawled store listings; primary name-only path
    "html": 0.48,
    "manual": 0.35,
}


@dataclass(slots=True)
class CandidateObservation:
    source_type: str
    source_name: str
    version: str
    source_url: str | None = None
    observed_name: str | None = None
    observed_publisher: str | None = None
    published_at: datetime | None = None
    fetched_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    identity_score: float = 0.7
    channel: str = "stable"
    metadata: dict[str, Any] = field(default_factory=dict)
    content_sha256: str | None = None


@dataclass(slots=True)
class ScoredObservation:
    observation: CandidateObservation
    normalized_version: str
    source_trust: float
    freshness_score: float
    consensus_score: float
    final_score: float
    reasons: list[str]


@dataclass(slots=True)
class FusionResult:
    selected: ScoredObservation | None
    observations: list[ScoredObservation]
    confidence: float
    explanation: dict[str, Any]


def _freshness_score(observation: CandidateObservation, now: datetime) -> float:
    when = observation.published_at or observation.fetched_at
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    age_days = max((now - when).total_seconds() / 86400, 0)
    return max(0.35, math.exp(-age_days / 730))


def _sort_time(observation: CandidateObservation) -> datetime:
    """Tie-break key, tz-normalized: a naive published_at (appcast pubDate
    with -0000, ISO strings without offset) next to an aware one would raise
    TypeError inside max()/sorted() and fail the whole resolution."""
    when = observation.published_at or observation.fetched_at
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when


def _override_plausible(best_scored: ScoredObservation, newest_rows: list[ScoredObservation]) -> bool:
    """Magnitude sanity for the consensus override: two name-search echo
    families (catalog + store_search) can agree on the same junk version
    (9026.5.18). Only a newest version whose leading release segment stays
    within a sane multiple of the best-scored one may override a stale
    authoritative source; wild jumps stay suppressed and surface through the
    risk review's `newer_credible_suppressed` signal instead. Non-numeric
    pairs have no magnitude to compare and rely on trust/identity alone."""
    try:
        best_major = Version(best_scored.normalized_version).release[0]
    except (InvalidVersion, IndexError):
        return True
    for row in newest_rows:
        try:
            if Version(row.normalized_version).release[0] <= best_major * 3 + 5:
                return True
        except (InvalidVersion, IndexError):
            continue
    return False


def fuse_observations(observations: list[CandidateObservation], *, stable_only: bool = True) -> FusionResult:
    now = datetime.now(timezone.utc)
    valid = [o for o in observations if normalize_version(o.version)]
    if stable_only:
        stable = [o for o in valid if o.channel == "stable" and not is_prerelease(o.version)]
        if stable:
            valid = stable
    counts = Counter(normalize_version(o.version) for o in valid)
    independent = Counter((normalize_version(o.version), o.source_type) for o in valid)
    # 每个版本的“独立来源类型数”，与下方 agreeing_sources 判定同源（都派生自
    # independent 的 (version, source_type) 对）：同源多行是回声，不算共识。
    agreeing_by_version = {
        version: len({source for (ver, source), count in independent.items() if ver == version and count})
        for version in counts
    }
    scored: list[ScoredObservation] = []
    for observation in valid:
        normalized = normalize_version(observation.version) or observation.version
        trust = SOURCE_TRUST.get(observation.source_type, 0.45)
        fresh = _freshness_score(observation, now)
        agreeing_sources = agreeing_by_version[normalized]
        # 只按独立来源类型计共识：删除旧的 +0.05*(counts-1) 回声项，避免单一
        # 来源重复抓取的多行观测把 consensus/confidence 推高绕过审核阈值。
        consensus = min(1.0, 0.55 + 0.15 * max(agreeing_sources - 1, 0))
        prerelease_penalty = 0.12 if is_prerelease(observation.version) else 0.0
        final = max(0.0, min(1.0, 0.42 * trust + 0.28 * observation.identity_score + 0.15 * fresh + 0.15 * consensus - prerelease_penalty))
        reasons = [
            f"来源可信度 {trust:.0%}",
            f"身份匹配 {observation.identity_score:.0%}",
            f"新鲜度 {fresh:.0%}",
            f"跨源共识 {consensus:.0%}",
        ]
        if prerelease_penalty:
            reasons.append("预发布版本降权")
        scored.append(ScoredObservation(observation, normalized, trust, fresh, consensus, round(final, 4), reasons))
    if not scored:
        return FusionResult(None, [], 0.0, {"algorithm": ALGORITHM_VERSION, "reason": "没有得到有效版本证据"})

    # Name-only monitoring often yields a single solid catalog/store hit.
    # Keep a floor so weak random matches cannot win, but do not demand multi-source proof.
    credible = [
        row
        for row in scored
        if row.final_score >= 0.55 and row.observation.identity_score >= 0.48
    ]
    has_credible = bool(credible)
    if not has_credible:
        # 无可信证据时仍选一条用于落库展示，但置信度封顶并显式标低可信，
        # 交由审核门 no_credible_evidence 强制人工复核，而不是静默采纳。
        credible = scored
    distinct_versions = {row.normalized_version for row in credible}
    best_scored = max(
        credible,
        key=lambda row: (row.final_score, _sort_time(row.observation)),
    )
    newest_version = max((ComparableVersion(row.normalized_version) for row in credible), default=None)
    newest_rows = [row for row in credible if ComparableVersion(row.normalized_version) == newest_version]
    newest_source_types = {row.observation.source_type for row in newest_rows}
    # Stale-authority override: when credible sources CONFLICT, trusting the
    # best-scored evidence keeps bogus catalog versions (e.g. 9026.05.18)
    # from winning — but if the numerically newest credible version is agreed
    # on by >=2 independent source types, that consensus describes a real
    # release and must not be silently suppressed by a single stale
    # authoritative feed. With only one agreeing source type the newer
    # version stays suppressed (single-source spikes are exactly what the
    # best-scored rule defends against) and is surfaced as
    # `suppressed_newer_version` for the risk review.
    selected = best_scored
    suppressed_newer: str | None = None
    if len(distinct_versions) > 1 and newest_version is not None and newest_version > ComparableVersion(best_scored.normalized_version):
        if len(newest_source_types) >= 2 and _override_plausible(best_scored, newest_rows):
            selected = max(
                newest_rows,
                key=lambda row: (row.final_score, _sort_time(row.observation)),
            )
        else:
            suppressed_newer = newest_version.raw
    confidence = min(1.0, selected.final_score + 0.04 * max(agreeing_by_version[selected.normalized_version] - 1, 0))
    if not has_credible:
        confidence = min(confidence, 0.60)
    return FusionResult(
        selected,
        sorted(scored, key=lambda row: (ComparableVersion(row.normalized_version), row.final_score), reverse=True),
        round(confidence, 4),
        {
            "algorithm": ALGORITHM_VERSION,
            "selected_version": selected.normalized_version,
            "evidence_count": len(scored),
            "agreement_count": counts[selected.normalized_version],
            "credible_evidence": has_credible,
            "selection_reasons": selected.reasons,
            "suppressed_newer_version": suppressed_newer,
        },
    )
