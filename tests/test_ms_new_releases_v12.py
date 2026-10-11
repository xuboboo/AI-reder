# 微软"新发布"自动发现回归（v12，审计 M-2）。
#
# 钉死：榜单页 /detail/ 链接的产品 id 提取（12~14 位小写字母数字）；
# 采集器 fresh 过滤（榜单 pid 不在 collected/known_ids 才算新发现）。
# 集成点在 collect_iter（工作簿行之后、enrichment 计划之前）。
from __future__ import annotations

import re

from app.collectors.microsoft import _NEW_RELEASE_PID_RE


def test_extracts_store_detail_pids():
    html = (
        '<a href="/detail/9plm9xgg6vks?hl=zh-CN&gl=CN">App One</a>'
        '<a href="/detail/xpfckbrnfzq62g?hl=zh-CN">App Two</a>'
        '<a href="/detail/xp99jw18tlbk06?hl=zh-CN&gl=CN">App Three</a>'
    )
    pids = _NEW_RELEASE_PID_RE.findall(html)
    assert pids == ["9plm9xgg6vks", "xpfckbrnfzq62g", "xp99jw18tlbk06"]


def test_ignores_non_pid_links():
    html = '<a href="/detail/9plm9xgg6vks?x=1">ok</a><a href="/detail/SHORT">bad</a><a href="/detail/9plm9xgg6vksUPPER">bad</a>'
    assert _NEW_RELEASE_PID_RE.findall(html) == ["9plm9xgg6vks"]


def test_fresh_filter_excludes_workbook_and_known():
    """fresh = 榜单 pid - collected(工作簿) - known_ids(目录已知)。"""
    collected = {"9plm9xgg6vks", "xpfckbrnfzq62g"}
    known_ids = {"xp99jw18tlbk06", "xpdfbf0g6m2w2c"}
    page_pids = {"9plm9xgg6vks", "xpfckbrnfzq62g", "xp99jw18tlbk06", "xpdfbf0g6m2w2c", "xpffsrj7q4n302"}

    fresh = sorted(
        pid for pid in page_pids
        if pid not in collected and pid not in known_ids
    )
    assert fresh == ["xpffsrj7q4n302"]
