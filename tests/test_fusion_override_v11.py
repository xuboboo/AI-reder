# v11 证据融合覆盖阈值回归（app/algorithms/evidence.py _override_plausible，直接导入单测）：
# 数值最新的可信版本想压过权威来源时，其主版本必须落在 best*3+5 以内。
from __future__ import annotations

from app.algorithms.evidence import CandidateObservation, ScoredObservation, _override_plausible


def _scored(version: str) -> ScoredObservation:
    return ScoredObservation(
        observation=CandidateObservation(source_type="catalog", source_name="目录", version=version),
        normalized_version=version,
        source_trust=0.70,
        freshness_score=1.0,
        consensus_score=0.55,
        final_score=0.60,
        reasons=[],
    )


def test_major_one_boundary_exactly_at_best_times_three_plus_five():
    best = _scored("1.0.0")
    # 1*3+5 == 8：恰好压线允许覆盖。
    assert _override_plausible(best, [_scored("8.0")]) is True
    # 8.9 的主版本仍是 8，同样允许。
    assert _override_plausible(best, [_scored("8.9")]) is True
    # 主版本 9 已越过边界。
    assert _override_plausible(best, [_scored("9.0")]) is False


def test_best_100_boundary():
    best = _scored("100.0")
    # 100*3+5 == 305：压线允许，超出拒绝。
    assert _override_plausible(best, [_scored("305")]) is True
    assert _override_plausible(best, [_scored("306")]) is False


def test_non_numeric_best_has_no_magnitude_to_compare():
    # best 无法解析出主版本时没有量级可比，交还信任度/身份分裁决（字面返回 True）。
    assert _override_plausible(_scored("banana"), [_scored("2.0")]) is True


def test_invalid_newest_rows_are_skipped_not_fatal():
    best = _scored("1.0.0")
    # 不可解析的行跳过后，后续合法行仍然参与判断。
    assert _override_plausible(best, [_scored("banana"), _scored("5.0")]) is True
    assert _override_plausible(best, [_scored("banana"), _scored("90.0")]) is False


def test_first_qualifying_row_short_circuits():
    assert _override_plausible(_scored("1.0.0"), [_scored("3.0"), _scored("90.0")]) is True


def test_empty_newest_rows_returns_false():
    """当前实现的字面行为：空列表返回 False。

    生产调用方 fuse_observations 用 credible 中数值最新的行构造 newest_rows，
    到达此处时必然非空；该分支仅是防御性兜底。
    """
    assert _override_plausible(_scored("1.0.0"), []) is False
