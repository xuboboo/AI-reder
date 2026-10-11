"""UTC datetime helpers for storage, comparison, and JSON output."""

from __future__ import annotations

import re
from datetime import date, datetime, timezone
from typing import Any

# Pydantic/FastAPI often emits bare ISO like 2026-08-06T03:18:00.222499 (UTC wall clock, no Z).
_NAIVE_ISO_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?$"
)


def utcnow() -> datetime:
    """Return an aware UTC timestamp for storage and deterministic patching."""
    return datetime.now(timezone.utc)


def ensure_utc(value: datetime | None) -> datetime | None:
    """Normalize to timezone-aware UTC. SQLite often returns naive datetimes."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def to_iso_utc(value: datetime | None) -> str | None:
    """Serialize as RFC3339 UTC with trailing Z so browsers parse correctly."""
    aware = ensure_utc(value)
    if aware is None:
        return None
    text = aware.isoformat(timespec="microseconds")
    if text.endswith("+00:00"):
        return text[:-6] + "Z"
    return text


def _normalize_iso_string(value: str) -> str:
    text = value.strip()
    if not text:
        return value
    if text.endswith("+00:00"):
        return text[:-6] + "Z"
    if _NAIVE_ISO_RE.match(text):
        return text.replace(" ", "T", 1) + "Z"
    return value


def json_safe(value: Any) -> Any:
    """Recursively convert datetimes/dates (and bare ISO strings) for JSON payloads."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return to_iso_utc(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        return _normalize_iso_string(value)
    if isinstance(value, dict):
        return {key: json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    # Pydantic models / enums already dumped by FastAPI still need recursive walk when nested.
    if hasattr(value, "model_dump"):
        try:
            return json_safe(value.model_dump(mode="python"))
        except TypeError:
            return json_safe(value.model_dump())
    return value