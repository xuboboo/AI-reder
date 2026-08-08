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
