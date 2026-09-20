# v11 身份评分回归（app/algorithms/identity.py score_identity，纯函数）：
# 权重公式锚定、缺发布者的中性值、域名父/子/兄弟边界、后缀与 www 剥离。
from __future__ import annotations

from app.algorithms.identity import normalize_publisher, score_identity


def test_exact_match_with_official_domain_scores_full():
    result = score_identity(
        "Visual Studio Code",
        "Visual Studio Code",
        "Microsoft",
        "Microsoft",
        "https://microsoft.com",
        "https://microsoft.com/vscode",
    )
    assert result.score == 1.0
    assert result.name_score == 1.0
    assert result.publisher_score == 1.0
    assert result.domain_score == 1.0
    assert "官方域名一致" in result.reasons


def test_cross_vendor_same_name_loses_publisher_credit():
    same_vendor = score_identity("钉钉", "钉钉", "Alibaba", "Alibaba", "https://dingtalk.com", "https://dingtalk.com/download")
    cross_vendor = score_identity("钉钉", "钉钉", "Alibaba", "Tencent", "https://dingtalk.com", "https://dingtalk.com/download")
    assert same_vendor.publisher_score == 1.0
    assert cross_vendor.publisher_score == 0.0
    # 发布者权重 0.22 全部丢失：0.78 显著低于 1.0。
    assert cross_vendor.score < same_vendor.score - 0.1


def test_missing_publisher_falls_back_to_neutral_half():
    # 任一侧发布者缺失（无法比较）时取中性 0.5，而不是 0 或 1。
    result = score_identity("Example App", "Example App", None, "Somebody", "https://example.com", "https://example.com/download")
    assert result.publisher_score == 0.5


def test_parent_of_official_domain_is_not_a_match():
    """official=example.com 时 observed=example.com.evil.com 是“父域后缀冒充”，必须 0 分。

    只有“完全相等”或“observed 是 official 的子域名”才给满分（identity.py 域名分支注释锚定）。
    """
    result = score_identity("Example App", "Example App", "Example", "Evil", "https://example.com", "https://example.com.evil.com")
    assert result.domain_score == 0.0
    assert "域名不一致" in result.reasons


def test_subdomain_of_official_domain_is_a_match():
    result = score_identity("Example App", "Example App", "Example", "Example", "https://example.com", "https://cdn.example.com/downloads")
    assert result.domain_score == 1.0
    assert "官方域名一致" in result.reasons


def test_sibling_domain_and_missing_domain_stay_non_full():
    sibling = score_identity("Example App", "Example App", "Example", "Example", "https://example.com", "https://example.org")
    assert sibling.domain_score == 0.0
    assert "域名不一致" in sibling.reasons

    # 任一侧缺域名同样走中性值。
    half = score_identity("Example App", "Example App", "Example", "Example", "https://example.com", None)
    assert half.domain_score == 0.5


def test_score_is_the_documented_weighted_sum():
    # 分量字段按 round(…, 4) 存储，故用 4 位小数下精确的分量（1.0 / 0.5 / 1.0）
    # 锚定权重公式，使位级比较不受存储舍入影响。
    result = score_identity("Example App", "Example App", None, None, "https://example.com", "https://example.com/download")
    expected = round(0.65 * result.name_score + 0.22 * result.publisher_score + 0.13 * result.domain_score, 4)
    assert result.score == expected == 0.89


def test_publisher_corporate_suffixes_are_stripped():
    assert normalize_publisher("Example Inc.") == "example"
    result = score_identity("Example App", "Example App", "Example Inc.", "Example", "https://example.com", "https://example.com/download")
    assert result.publisher_score == 1.0
    assert any(row.startswith("发布者相似度") for row in result.reasons)


def test_www_prefix_is_stripped_before_domain_compare():
    result = score_identity("Example App", "Example App", "Example", "Example", "https://example.com", "https://www.example.com/download")
    assert result.domain_score == 1.0
    assert "官方域名一致" in result.reasons
