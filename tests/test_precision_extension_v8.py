"""Precision-extension guard for store version-change events (v8).

v11 语义变更：guard 现在镜像 versions._truncation_equivalent —— 只有当更长
拼写的首个扩展段为 0（纯补零，4.34 -> 4.34.0.8979、6.5 -> 6.5.0.8）时才算
同一发布。首扩展段非零（1.8 -> 1.8.85.127、11.178 -> 11.178.5334.0、
6.5 -> 6.5.5.22）是真实 patch：过去在这里被静默收养、永久无声；现在返回
False，_upsert_item 落回 changed_fields -> version_changed，走 bump 窗口
二次确认而不是永久静默。
"""
from __future__ import annotations

from app.services.collector_runner import _precision_extended


def test_precision_reveals_are_flagged() -> None:
    # v11: only zero-padded extensions count as the same release.
    assert _precision_extended("4.34", "4.34.0.8979")
    assert _precision_extended("6.5", "6.5.0.8")


def test_nonzero_first_extension_is_a_real_patch() -> None:
    # v11 flip（v8 时为 True）: 首扩展段非零 = 真实 patch，不是显示形式的
    # 补零——现在走 bump 窗口二次确认，而不是被永久静默吞掉。
    assert not _precision_extended("1.8", "1.8.85.127")
    assert not _precision_extended("11.178", "11.178.5334.0")
    assert not _precision_extended("6.5", "6.5.5.22")


def test_real_updates_pass_through() -> None:
    assert not _precision_extended("7.0.0.764", "7.0.6.771")  # same length bump
    assert not _precision_extended("5.6.4.1014", "5.6.4.1015")
    assert not _precision_extended("1.8", "1.9")              # real minor bump
    assert not _precision_extended("45", "46")
    assert not _precision_extended("2.3", "3.0")              # different prefix


def test_reversed_or_malformed_never_match() -> None:
    assert not _precision_extended("1.8.85.127", "1.8")       # shrink, not extend
    assert not _precision_extended("1.8", "2.8.1")            # diverges at seg 1
    assert not _precision_extended("1.8 beta", "banana")      # unparseable
    assert not _precision_extended(None, "1.0")
    assert not _precision_extended("1.0", None)
    assert not _precision_extended("1.0", "")                 # empty new side
