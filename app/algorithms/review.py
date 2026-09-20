from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from packaging.version import InvalidVersion, Version

from app.algorithms.evidence import FusionResult
from app.algorithms.versions import clean_version, normalize_version

ALGORITHM_VERSION = "update-risk-v1.0"


@dataclass(slots=True)
class ReviewAssessment:
    risk_score: float
    severity: str
    requires_review: bool
    reasons: list[dict[str, Any]]
    explanation: dict[str, Any]


def _add(reasons: list[dict[str, Any]], code: str, points: float, message: str, **details: Any) -> None:
    reasons.append({"code": code, "points": points, "message": message, "details": details})


def _semantic_jump(current: str | None, proposed: str | None) -> tuple[int | None, int | None]:
    try:
        old = Version(clean_version(current) or "")
        new = Version(clean_version(proposed) or "")
    except InvalidVersion:
        return None, None
    old_major = int(old.release[0]) if old.release else 0
    new_major = int(new.release[0]) if new.release else 0
    return old_major, new_major


def assess_update(current_version: str | None, proposed_version: str, fusion: FusionResult, *, threshold: float = 45.0, low_confidence: float = 0.72, low_identity: float = 0.68, low_trust: float = 0.70) -> ReviewAssessment:
    selected = fusion.selected
    if selected is None:
        return ReviewAssessment(100.0, "critical", True, [{"code": "no_selected_evidence", "points": 100, "message": "没有可用的选中证据", "details": {}}], {"algorithm": ALGORITHM_VERSION})

    reasons: list[dict[str, Any]] = []
    proposed_normalized = normalize_version(proposed_version)
    current_normalized = normalize_version(current_version)
    if not proposed_normalized:
        _add(reasons, "invalid_version", 45, "候选版本无法稳定归一化", proposed=proposed_version)

    if fusion.confidence < low_confidence:
        points = min(35.0, 12.0 + (low_confidence - fusion.confidence) * 80)
        _add(reasons, "low_confidence", points, "多来源融合置信度偏低", confidence=fusion.confidence, threshold=low_confidence)

    if selected.observation.identity_score < low_identity:
        points = min(30.0, 10.0 + (low_identity - selected.observation.identity_score) * 70)
        _add(reasons, "weak_identity", points, "软件身份匹配不足", identity_score=selected.observation.identity_score, threshold=low_identity)

    if selected.source_trust < low_trust:
        points = min(28.0, 8.0 + (low_trust - selected.source_trust) * 60)
        _add(reasons, "weak_source", points, "选中来源可信度较低", source_type=selected.observation.source_type, source_trust=selected.source_trust)

    # v1.3 fusion 在所有观测都未达可信底线时仍会选一条兜底并打出
    # credible_evidence=False：这里强制人工复核，避免基线场景被静默采纳。
    # 用 `is False` 严格判定——手工构造的 FusionResult（旧数据路径/旧测试）
    # 没有该键时不误触发。
    if (fusion.explanation or {}).get("credible_evidence") is False:
        _add(reasons, "no_credible_evidence", 45, "所有证据均未达到可信底线（综合分≥55%且身份≥48%），建议人工确认")

    selected_count = sum(1 for row in fusion.observations if row.normalized_version == selected.normalized_version)
    strong_single = {
        "official_json",
        "official_appcast",
        "github_release",
        "winget",
        "catalog_verified",
        "store_search",
        "catalog",
    }
    if selected_count == 1 and selected.observation.source_type not in strong_single:
        _add(reasons, "single_weak_evidence", 14, "只有一个非官方强证据支持该版本", source_type=selected.observation.source_type)
    elif (
        selected_count == 1
        and selected.observation.source_type in {"catalog", "store_search", "catalog_verified"}
        and selected.observation.identity_score < 0.75
    ):
        _add(reasons, "single_catalog_evidence", 6, "仅有一条商店目录证据，建议后续补充官方来源", source_type=selected.observation.source_type)

    # Credible conflict uses the same credibility bar as fusion (0.55): a
    # weaker source reporting a different version is still a signal that the
    # environment disagrees and must be reviewed, not silently ignored.
    credible_versions = {
        row.normalized_version
        for row in fusion.observations
        if row.final_score >= 0.55 and row.observation.identity_score >= 0.48
    }
    if len(credible_versions) >= 2:
        _add(reasons, "credible_conflict", min(35, 22 + 5 * len(credible_versions)), "多个较可信来源给出了不同版本", versions=sorted(credible_versions))

    # The fusion selected a version OLDER than another credible single-source
    # observation (stale-authority suppression). The selection itself is
    # intentional, but the review case must record that a newer release was
    # seen and not silently dropped.
    suppressed_newer = (fusion.explanation or {}).get("suppressed_newer_version")
    if suppressed_newer:
        _add(reasons, "newer_credible_suppressed", 12, "存在被权威来源压制的更新可信版本，建议人工确认", suppressed_version=suppressed_newer)

    old_major, new_major = _semantic_jump(current_version, proposed_version)
    if old_major is not None and new_major is not None:
        delta = new_major - old_major
        if delta >= 3:
            _add(reasons, "large_major_jump", min(35, 15 + delta * 3), "主版本跨度异常大", current_major=old_major, proposed_major=new_major)
        elif delta == 2:
            _add(reasons, "major_jump", 12, "跨越了两个主版本", current_major=old_major, proposed_major=new_major)

    metadata = selected.observation.metadata or {}
    if metadata.get("prerelease") or metadata.get("draft"):
        _add(reasons, "prerelease_or_draft", 35, "来源标记为预发布或草稿版本", prerelease=metadata.get("prerelease"), draft=metadata.get("draft"))

    if not selected.observation.source_url:
        _add(reasons, "missing_source_url", 8, "缺少可点击的原始证据地址")

    assets = metadata.get("assets") if isinstance(metadata, dict) else None
    if isinstance(assets, list) and assets:
        digests = [asset.get("digest") for asset in assets if isinstance(asset, dict) and asset.get("digest")]
        if not digests:
            _add(reasons, "assets_without_digest", 5, "发现安装包，但来源未提供可核对摘要")

    risk = round(min(100.0, sum(float(row["points"]) for row in reasons)), 2)
    severity = "critical" if risk >= 75 else "high" if risk >= 50 else "medium" if risk >= 30 else "low"
    return ReviewAssessment(
        risk_score=risk,
        severity=severity,
        requires_review=risk >= threshold,
        reasons=reasons,
        explanation={
            "algorithm": ALGORITHM_VERSION,
            "threshold": threshold,
            "current_version": current_version,
            "proposed_version": proposed_version,
            "current_normalized": current_normalized,
            "proposed_normalized": proposed_normalized,
            "selected_source": selected.observation.source_type,
            "evidence_count": len(fusion.observations),
            "credible_versions": sorted(credible_versions),
        },
    )
