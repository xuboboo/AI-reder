# v11 证据融合与审核门回归（audit 2026-09 G1 修复）：
#   1. fusion 共识只按独立来源类型计数——同 catalog 多行回声簇不再抬分（v1.3）
#   2. 全弱证据兜底：置信度封顶 0.60 + explanation.credible_evidence=False
#   3. review 强制复核信号 no_credible_evidence（严格 `is False` 判定）
#   4. store_search 抬分收紧为仅精确同名（嵌套匹配保留原始分，对齐 catalog）
#   5. quality approve 放行确认型 case（proposed == current），降级仍 409
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.algorithms.evidence import (
    CandidateObservation,
    FusionResult,
    ScoredObservation,
    fuse_observations,
)
from app.algorithms.identity import score_identity
from app.algorithms.review import assess_update
from app.algorithms.versions import normalize_version
from app.config import Settings
from app.models import MonitoringCheck, UpdateReviewCase, UserRole
from app.resolvers.base import ResolverContext
from app.resolvers.store_search import StoreSearchResolver
from conftest import make_item, make_user, make_workspace


def _obs(source_type: str, version: str, identity: float = 0.8, **kwargs) -> CandidateObservation:
    return CandidateObservation(
        source_type=source_type,
        source_name=source_type,
        version=version,
        identity_score=identity,
        **kwargs,
    )


def _codes(assessment) -> set[str]:
    return {row["code"] for row in assessment.reasons}


# ---------------------------------------------------------------------------
# 1. fusion：共识按独立来源类型计数（v1.3）
# ---------------------------------------------------------------------------


def test_catalog_echo_cluster_no_consensus_boost():
    # 5 条同 catalog 同版本：对外口径 agreement_count==5 不变，但 consensus
    # 停在基线 0.55，confidence 无回声加成（== selected.final_score）。
    fusion = fuse_observations([_obs("catalog", "3.0.0", identity=0.8) for _ in range(5)])
    selected = fusion.selected
    assert selected.consensus_score == 0.55
    assert fusion.confidence == selected.final_score
    assert fusion.explanation["agreement_count"] == 5
    assert fusion.explanation["credible_evidence"] is True


def test_three_distinct_sources_still_gain_full_consensus():
    # winget + catalog + store_search 三源同版本：共识 0.85，confidence
    # == final + 0.04*(3-1)（独立来源加成保留）。
    fusion = fuse_observations(
        [
            _obs("winget", "2.0.0", identity=0.8),
            _obs("catalog", "2.0.0", identity=0.8),
            _obs("store_search", "2.0.0", identity=0.8),
        ]
    )
    selected = fusion.selected
    assert selected.observation.source_type == "winget"
    assert selected.consensus_score == pytest.approx(0.85)
    assert fusion.confidence == pytest.approx(selected.final_score + 0.08)


def test_echo_cluster_confidence_stays_below_review_threshold():
    # 审计回归场景：catalog 回声簇（8 行，120 天前抓取）identity 0.75。
    # 新公式 confidence≈0.7138 < 0.72 → assess_update 产生 low_confidence；
    # 旧公式（+0.05*(counts-1) 与 +0.04*(counts-1)）同样数据会到 1.0 静默通过。
    stale = datetime.now(timezone.utc) - timedelta(days=120)
    fusion = fuse_observations(
        [_obs("catalog", "9.9.9", identity=0.75, published_at=stale, fetched_at=stale) for _ in range(8)]
    )
    assert fusion.explanation["credible_evidence"] is True
    assert fusion.confidence < 0.72
    assessment = assess_update("1.0.0", "9.9.9", fusion)
    assert "low_confidence" in _codes(assessment)


# ---------------------------------------------------------------------------
# 2. fusion：可信底线与兜底标记
# ---------------------------------------------------------------------------


def test_all_weak_evidence_capped_and_marked_not_credible():
    # 全弱观测（html，identity 0.4×3）：综合分 0.5461 < 0.55 → 无可信证据。
    # 仍选出一条兜底用于落库展示，但 confidence 封顶 0.60 且显式标低可信。
    fusion = fuse_observations(
        [_obs("html", "1.1.0", identity=0.4, source_url="https://example.com/download") for _ in range(3)]
    )
    assert fusion.selected is not None
    assert fusion.explanation["credible_evidence"] is False
    assert fusion.confidence <= 0.60


def test_official_plus_catalog_normal_combination_not_capped():
    # 反例：official_json + catalog 正常组合 → credible_evidence True，
    # confidence 不吃 0.60 封顶。
    fusion = fuse_observations(
        [
            _obs("official_json", "1.0.0", identity=0.8),
            _obs("catalog", "1.0.0", identity=0.8),
        ]
    )
    assert fusion.explanation["credible_evidence"] is True
    assert fusion.confidence > 0.60


def test_no_credible_evidence_forces_review():
    # 接全弱 fusion：风险分含 no_credible_evidence(45) → 强制进复核。
    fusion = fuse_observations(
        [_obs("html", "1.1.0", identity=0.4, source_url="https://example.com/download") for _ in range(3)]
    )
    assessment = assess_update("1.0.0", "1.1.0", fusion)
    assert assessment.requires_review is True
    assert "no_credible_evidence" in _codes(assessment)
    assert assessment.risk_score >= 45


def test_manual_fusion_result_without_key_not_flagged():
    # 兼容反例：手工构造的 FusionResult 没有 credible_evidence 键（旧测试/
    # 旧数据路径），`is False` 严格判定下不误触发。
    observation = _obs("official_json", "1.2.3", identity=0.95, source_url="https://example.com/update.json")
    selected = ScoredObservation(observation, "1.2.3", 0.98, 1.0, 0.55, 0.9, [])
    fusion = FusionResult(selected, [selected], 0.9, {})
    assessment = assess_update("1.0.0", "1.2.3", fusion)
    assert "no_credible_evidence" not in _codes(assessment)


# ---------------------------------------------------------------------------
# 3. store_search：抬分收紧为仅精确同名
# ---------------------------------------------------------------------------

_DETAIL_URL = "https://baoku.360.cn/soft/show/appid/123"


def _search_row(name: str, version: str = "15.2.0") -> dict:
    return {"softname": name, "version": version, "softid": 123, "date": "2026-08-01", "size": "82MB"}


async def _run_store_search(db_session, *, name: str, rows: list[dict]):
    workspace = await make_workspace(db_session)
    item = await make_item(db_session, workspace, name=name)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": {"list": rows}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        context = ResolverContext(session=db_session, settings=Settings(_env_file=None), client=client, item=item)
        observations = await StoreSearchResolver().resolve(context)
    return item, observations


async def test_store_search_contained_match_keeps_raw_identity(db_session):
    # 金山词霸 → 金山词霸企业版：包含匹配保留 score_identity 原始分，
    # 不再强抬 0.86（对齐 catalog 的嵌套不加分原则）。
    item, observations = await _run_store_search(db_session, name="金山词霸", rows=[_search_row("金山词霸企业版")])
    assert len(observations) == 1
    expected = score_identity(item.name, "金山词霸企业版", item.publisher, None, item.official_url, _DETAIL_URL).score
    assert observations[0].identity_score == expected
    assert expected < 0.68
    assert observations[0].identity_score != 0.86


async def test_store_search_exact_match_still_boosted(db_session):
    # 精确同名仍享受 0.86 底线。
    _, observations = await _run_store_search(db_session, name="金山词霸", rows=[_search_row("金山词霸")])
    assert len(observations) == 1
    assert observations[0].identity_score >= 0.86


async def test_store_search_short_nest_query_dropped_not_boosted(db_session):
    # 反例：微信 命中 企业微信——短查询嵌套准入门槛（0.62，保持不变）直接
    # 过滤，绝不产出 0.86 的假身份。
    _, observations = await _run_store_search(db_session, name="微信", rows=[_search_row("企业微信")])
    assert observations == []


async def test_store_search_weak_identity_end_to_end_review(db_session):
    # 端到端：⑧ 的原始分观测单独 fusion 后，weak_identity 信号必须命中。
    _, observations = await _run_store_search(db_session, name="金山词霸", rows=[_search_row("金山词霸企业版")])
    fusion = fuse_observations(observations)
    assessment = assess_update("1.0.0", observations[0].version, fusion)
    assert "weak_identity" in _codes(assessment)


# ---------------------------------------------------------------------------
# 4. quality approve：确认型 case 放行
# ---------------------------------------------------------------------------


async def _seed_pending_case(db_session, *, proposed: str, current: str):
    workspace = await make_workspace(db_session)
    admin = await make_user(db_session, workspace, role=UserRole.ADMIN)
    item = await make_item(db_session, workspace, name="基线软件")
    item.current_version = current
    item.normalized_version = normalize_version(current)
    check = MonitoringCheck(workspace_id=workspace.id, library_item_id=item.id)
    db_session.add_all([item, check])
    await db_session.flush()
    case = UpdateReviewCase(
        workspace_id=workspace.id,
        library_item_id=item.id,
        check_id=check.id,
        proposed_version=proposed,
        current_version=current,
        risk_score=45.0,
        confidence=0.55,
        selected_source_type="catalog",
        selected_source_name="目录",
    )
    db_session.add(case)
    await db_session.commit()
    return admin, item, case


def _install_quality_overrides(api_app, db_session, admin) -> None:
    from app.db import get_session
    from app.security import require_csrf

    async def _fake_session():
        yield db_session

    api_app.dependency_overrides[get_session] = _fake_session
    api_app.dependency_overrides[require_csrf] = lambda: admin


async def test_approve_allows_confirmation_case(db_session, api_app, monkeypatch):
    # proposed == current（人工确认基线）：放行 200，item 版本保持不变。
    admin, item, case = await _seed_pending_case(db_session, proposed="1.0.0", current="1.0.0")

    async def fake_notify(session, event, item, settings=None):
        return 0

    monkeypatch.setattr("app.quality_api.enqueue_monitor_event_notifications", fake_notify)
    _install_quality_overrides(api_app, db_session, admin)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api_app), base_url="http://test") as client:
        response = await client.post(f"/api/v1/quality/reviews/{case.id}/approve", json={"note": "人工确认基线"})

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "approved"
    assert body["new_version"] == "1.0.0"
    await db_session.refresh(item)
    assert item.current_version == "1.0.0"


async def test_approve_still_blocks_downgrade(db_session, api_app, monkeypatch):
    # 降级（proposed < current 且不同）仍走 409 拦截。
    admin, _, case = await _seed_pending_case(db_session, proposed="0.9.0", current="1.0.0")

    async def fake_notify(session, event, item, settings=None):
        return 0

    monkeypatch.setattr("app.quality_api.enqueue_monitor_event_notifications", fake_notify)
    _install_quality_overrides(api_app, db_session, admin)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api_app), base_url="http://test") as client:
        response = await client.post(f"/api/v1/quality/reviews/{case.id}/approve", json={"note": ""})

    assert response.status_code == 409
