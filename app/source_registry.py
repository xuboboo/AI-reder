"""Canonical lifecycle and display metadata for store collectors.

Runtime surfaces must use ACTIVE_SOURCE_KEYS. Retired entries remain here so
historical records can be recognized without being scheduled or exposed as a
live source.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


Lifecycle = Literal["active", "retired"]


@dataclass(frozen=True, slots=True)
class SourceDefinition:
    key: str
    name: str
    short_name: str
    lifecycle: Lifecycle
    enabled_setting: str
    interval_setting: str

    @property
    def is_active(self) -> bool:
        return self.lifecycle == "active"


SOURCE_REGISTRY: dict[str, SourceDefinition] = {
    "tencent": SourceDefinition(
        key="tencent",
        name="腾讯软件中心",
        short_name="腾讯",
        lifecycle="active",
        enabled_setting="tencent_enabled",
        interval_setting="tencent_interval_minutes",
    ),
    "qihoo360": SourceDefinition(
        key="qihoo360",
        name="360 软件开放平台",
        short_name="360",
        lifecycle="active",
        enabled_setting="qihoo360_enabled",
        interval_setting="qihoo360_interval_minutes",
    ),
    "lenovo": SourceDefinition(
        key="lenovo",
        name="联想应用商店",
        short_name="联想",
        lifecycle="active",
        enabled_setting="lenovo_enabled",
        interval_setting="lenovo_interval_minutes",
    ),
    "yingyongbao": SourceDefinition(
        key="yingyongbao", name="应用宝（定向版本监控）", short_name="应用宝",
        lifecycle="active", enabled_setting="yingyongbao_enabled",
        interval_setting="yingyongbao_interval_minutes",
    ),
    # Microsoft Store was retired operationally on 2026-10-11. Keep its
    # metadata so old database rows and archived reports remain identifiable.
    "microsoft": SourceDefinition(
        key="microsoft",
        name="微软应用商店（已下线）",
        short_name="微软（已下线）",
        lifecycle="retired",
        enabled_setting="microsoft_enabled",
        interval_setting="microsoft_interval_minutes",
    ),
}

ACTIVE_SOURCE_KEYS: tuple[str, ...] = tuple(
    key for key, definition in SOURCE_REGISTRY.items() if definition.is_active
)
RETIRED_SOURCE_KEYS: tuple[str, ...] = tuple(
    key for key, definition in SOURCE_REGISTRY.items() if not definition.is_active
)
ACTIVE_SOURCES: tuple[SourceDefinition, ...] = tuple(
    SOURCE_REGISTRY[key] for key in ACTIVE_SOURCE_KEYS
)


def is_active_source(source: str) -> bool:
    definition = SOURCE_REGISTRY.get(source)
    return bool(definition and definition.is_active)


def active_source_names() -> dict[str, str]:
    return {definition.key: definition.name for definition in ACTIVE_SOURCES}


def active_source_short_names() -> dict[str, str]:
    return {definition.key: definition.short_name for definition in ACTIVE_SOURCES}
