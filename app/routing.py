from __future__ import annotations

from app.models import MonitorSourceType

WINDOWS_SOURCE_TYPES = {MonitorSourceType.WINGET.value}


def source_value(source_type: MonitorSourceType | str) -> str:
    return source_type.value if isinstance(source_type, MonitorSourceType) else str(source_type)


def monitor_subject(source_type: MonitorSourceType | str) -> str:
    value = source_value(source_type)
    # auto name-only checks should hit Windows lane so WinGet name search is available.
    lane = "windows" if value in WINDOWS_SOURCE_TYPES or value == MonitorSourceType.AUTO.value else "default"
    return f"radar.task.monitor.{lane}"


def search_subject(source_type: MonitorSourceType | str) -> str:
    value = source_value(source_type)
    lane = "windows" if value in WINDOWS_SOURCE_TYPES or value == MonitorSourceType.AUTO.value else "default"
    return f"radar.task.search.{lane}"


def subject_matches_lane(subject: str, lane: str) -> bool:
    # 近似 NATS 通配语义已够用：lane 值来自 worker 心跳（runtime.py 写入的
    # 就是订阅 subject），只需判断"该任务是否落在某个存活 worker 的订阅范围"。
    # "*" 按前缀匹配会放过跨层级的情况（如 a.b.* 匹配到 a.b.c.d），但任务
    # subject 层级固定，这里宁可保持简单。
    if lane.endswith("*") or lane.endswith(">"):
        return subject.startswith(lane[:-1])
    return subject == lane
