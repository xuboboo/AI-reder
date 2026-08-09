from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from app.algorithms.versions import ComparableVersion, is_prerelease, normalize_version

ALGORITHM_VERSION = "evidence-fusion-v1.1"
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


def fuse_observations(observations: list[CandidateObservation], *, stable_only: bool = True) -> FusionResult:
    now = datetime.now(timezone.utc)
    valid = [o for o in observations if normalize_version(o.version)]
    if stable_only:
        stable = [o for o in valid if o.channel == "stable" and not is_prerelease(o.version)]
        if stable:
            valid = stable
    counts = Counter(normalize_version(o.version) for o in valid)
    independent = Counter((normalize_version(o.version), o.source_type) for o in valid)
    scored: list[ScoredObservation] = []
    for observation in valid:
        normalized = normalize_version(observation.version) or observation.version
        trust = SOURCE_TRUST.get(observation.source_type, 0.45)
        fresh = _freshness_score(observation, now)
        agreeing_sources = len({source for (version, source), count in independent.items() if version == normalized and count})
        consensus = min(1.0, 0.55 + 0.15 * max(agreeing_sources - 1, 0) + 0.05 * max(counts[normalized] - 1, 0))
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
    ] or scored
    distinct_versions = {row.normalized_version for row in credible}
    if len(distinct_versions) > 1:
        # Conflicting credible versions: trust the best-scored evidence instead
        # of the numerically largest — bogus catalog versions (e.g. 9026.05.18)
        # are usually the largest and would otherwise always win the "newest"
        # selection.
        selected = max(
            credible,
            key=lambda row: (row.final_score, row.observation.published_at or row.observation.fetched_at),
        )
    else:
        newest_version = max((ComparableVersion(row.normalized_version) for row in credible), default=None)
        newest_rows = [row for row in credible if ComparableVersion(row.normalized_version) == newest_version]
        selected = max(newest_rows, key=lambda row: (row.final_score, row.observation.published_at or row.observation.fetched_at))
    confidence = min(1.0, selected.final_score + 0.04 * max(counts[selected.normalized_version] - 1, 0))
    return FusionResult(
        selected,
        sorted(scored, key=lambda row: (ComparableVersion(row.normalized_version), row.final_score), reverse=True),
        round(confidence, 4),
        {
            "algorithm": ALGORITHM_VERSION,
            "selected_version": selected.normalized_version,
            "evidence_count": len(scored),
            "agreement_count": counts[selected.normalized_version],
            "selection_reasons": selected.reasons,
        },
    )
