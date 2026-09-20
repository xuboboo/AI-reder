# v11 复核评分回归（app/algorithms/review.py assess_update，纯函数无业务库）：
# 逐项风险编码的分值公式、来源/证据组合分支、阈值与严重度分档。
# 文件开头附带 conftest 基础设施（db_session / 工厂 / api_app）的冒烟用例。
from __future__ import annotations

import httpx
import pytest

from app.algorithms.evidence import CandidateObservation, fuse_observations
from app.algorithms.review import ReviewAssessment, assess_update
from app.models import SoftwareLibraryItem, UserRole
from conftest import make_item, make_user, make_workspace


def _obs(source_type: str, version: str, identity: float = 0.8, **kwargs) -> CandidateObservation:
    return CandidateObservation(
        source_type=source_type,
        source_name=source_type,
        version=version,
        identity_score=identity,
        **kwargs,
    )


def _points_by_code(assessment: ReviewAssessment) -> dict[str, float]:
    return {row["code"]: row["points"] for row in assessment.reasons}


def _single_official_fusion(
    *,
    identity: float,
    source_url: str | None = "https://example.com/update.json",
    metadata: dict | None = None,
):
    return fuse_observations(
        [_obs("official_json", "1.2.3", identity=identity, source_url=source_url, channel="stable", metadata=metadata or {})]
    )


# ---------------------------------------------------------------------------
# 0. conftest 基础设施冒烟
# ---------------------------------------------------------------------------


async def test_conftest_infrastructure_smoke(db_session, api_app):
    ws = await make_workspace(db_session, slug="smoke")
    admin = await make_user(db_session, ws, role=UserRole.ADMIN)
    item = await make_item(db_session, ws, name="Smoke App", publisher="Smoke Ltd")
    fetched = await db_session.get(SoftwareLibraryItem, item.id)
    assert fetched is not None and fetched.workspace_id == ws.id

    # api_app：替换鉴权与会话依赖后，quality 路由可直接调用。
    from app.db import get_session
    from app.security import get_current_user

    async def _fake_session():
        yield db_session

    def _fake_user():
        return admin

    api_app.dependency_overrides[get_current_user] = _fake_user
    api_app.dependency_overrides[get_session] = _fake_session
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api_app), base_url="http://test") as client:
        response = await client.get("/api/v1/quality/summary")
    assert response.status_code == 200
    assert response.json() == {"pending_reviews": 0, "high_risk_reviews": 0, "artifacts_in_progress": 0, "artifact_failures": 0}


# ---------------------------------------------------------------------------
# 1. 逐项风险编码
# ---------------------------------------------------------------------------


def test_weak_identity_penalty_formula():
    assessment = assess_update("1.0.0", "1.2.3", fuse_observations([_obs("catalog", "1.2.3", identity=0.5)]))
    points = _points_by_code(assessment)
    assert "weak_identity" in points
    # min(30, 10 + (0.68 - 0.5) * 70) == 22.6
    assert points["weak_identity"] == pytest.approx(22.6, abs=0.01)

    strong = assess_update("1.0.0", "1.2.3", fuse_observations([_obs("catalog", "1.2.3", identity=0.7)]))
    assert "weak_identity" not in _points_by_code(strong)


def test_weak_source_caps_at_28_for_manual():
    fusion = fuse_observations([_obs("manual", "1.2.3", identity=0.9, source_url="https://example.com/x")])
    points = _points_by_code(assess_update("1.0.0", "1.2.3", fusion))
    # min(28, 8 + (0.70 - 0.35) * 60) == 29 -> 封顶 28
    assert points["weak_source"] == 28

    trusted = fuse_observations([_obs("official_json", "1.2.3", identity=0.9, source_url="https://example.com/update.json")])
    assert "weak_source" not in _points_by_code(assess_update("1.0.0", "1.2.3", trusted))


def test_single_catalog_evidence_gets_soft_penalty_not_weak_evidence():
    # catalog 属于 strong_single，单条目录证据只吃软性提示，不吃 single_weak_evidence。
    points = _points_by_code(assess_update("1.0.0", "1.2.3", fuse_observations([_obs("catalog", "1.2.3", identity=0.70)])))
    assert points["single_catalog_evidence"] == 6
    assert "single_weak_evidence" not in points

    # identity >= 0.75：连软性提示也没有。
    points = _points_by_code(assess_update("1.0.0", "1.2.3", fuse_observations([_obs("catalog", "1.2.3", identity=0.80)])))
    assert "single_catalog_evidence" not in points
    assert "single_weak_evidence" not in points

    # identity < 0.68：软性提示与 weak_identity 并存。
    points = _points_by_code(assess_update("1.0.0", "1.2.3", fuse_observations([_obs("catalog", "1.2.3", identity=0.60)])))
    assert points["single_catalog_evidence"] == 6
    assert "weak_identity" in points


def test_single_html_evidence_counts_as_weak():
    fusion = fuse_observations([_obs("html", "1.2.3", identity=0.9, source_url="https://example.com/page")])
    assessment = assess_update("1.0.0", "1.2.3", fusion)
    assert _points_by_code(assessment)["single_weak_evidence"] == 14


def test_prerelease_or_draft_flags_flagged_metadata():
    base = dict(source_type="official_json", version="1.2.3", identity=0.9, channel="stable", source_url="https://example.com/update.json")
    for metadata in ({"prerelease": True}, {"draft": True}):
        fusion = fuse_observations([_obs(**base, metadata=metadata)])
        points = _points_by_code(assess_update("1.0.0", "1.2.3", fusion))
        assert points["prerelease_or_draft"] == 35

    clean = fuse_observations([_obs(**base, metadata={})])
    assert "prerelease_or_draft" not in _points_by_code(assess_update("1.0.0", "1.2.3", clean))


def test_missing_source_url_adds_small_penalty():
    fusion = fuse_observations([_obs("official_json", "1.2.3", identity=0.9)])
    assessment = assess_update("1.0.0", "1.2.3", fusion)
    assert _points_by_code(assessment)["missing_source_url"] == 8


def test_assets_without_digest_are_flagged():
    fusion = fuse_observations(
        [_obs("official_json", "1.2.3", identity=0.9, source_url="https://example.com/update.json", metadata={"assets": [{"name": "setup.exe"}, {"name": "setup.msi"}]})]
    )
    assert _points_by_code(assess_update("1.0.0", "1.2.3", fusion))["assets_without_digest"] == 5

    digested = fuse_observations(
        [_obs("official_json", "1.2.3", identity=0.9, source_url="https://example.com/update.json", metadata={"assets": [{"name": "setup.exe", "digest": "sha256:abc"}]})]
    )
    assert "assets_without_digest" not in _points_by_code(assess_update("1.0.0", "1.2.3", digested))


# ---------------------------------------------------------------------------
# 2. 阈值与严重度
# ---------------------------------------------------------------------------


def test_requires_review_is_monotonic_in_threshold():
    fusion = _single_official_fusion(identity=0.95)
    by_threshold = [assess_update("1.0.0", "1.2.3", fusion, threshold=t).requires_review for t in (0, 45, 1000)]
    assert by_threshold == [True, False, False]


def test_severity_bands_low_medium_high_critical():
    # risk=8（仅缺 source_url）→ low
    low = assess_update("1.0.0", "1.2.3", _single_official_fusion(identity=0.76, source_url=None))
    assert low.risk_score < 30
    assert low.severity == "low"

    # v1.3 语义：分档载体必须保持 identity>=0.48（否则 no_credible_evidence
    # +45 直接把场景推上 critical，见本测试末段）。identity=0.50 触发
    # weak_identity 22.6 + 缺 source_url 8 → ≈30.6 → medium
    medium = assess_update("1.0.0", "1.2.3", _single_official_fusion(identity=0.50, source_url=None))
    assert 30 <= medium.risk_score < 50
    assert medium.severity == "medium"

    # 再叠加 prerelease 35 分 → ≈65.6 → high
    high = assess_update(
        "1.0.0", "1.2.3", _single_official_fusion(identity=0.50, source_url=None, metadata={"prerelease": True})
    )
    assert 50 <= high.risk_score < 75
    assert high.severity == "high"

    # identity=0.0 属"无可信证据"：no_credible_evidence 45 + weak_identity 30
    # + 置信度封顶 0.60 触发 low_confidence → 必然 critical 且强制复核
    critical = assess_update("1.0.0", "1.2.3", _single_official_fusion(identity=0.0))
    assert critical.risk_score >= 75
    assert critical.severity == "critical"
    assert critical.requires_review is True
    assert "no_credible_evidence" in _points_by_code(critical)


def test_no_selected_evidence_is_critical_full_risk():
    assessment = assess_update("1.0.0", "1.2.3", fuse_observations([]))
    assert assessment.risk_score == 100
    assert assessment.severity == "critical"
    assert assessment.requires_review is True
    assert [row["code"] for row in assessment.reasons] == ["no_selected_evidence"]
