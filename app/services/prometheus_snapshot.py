from __future__ import annotations

import math
import time
from datetime import datetime, timezone
from typing import Iterable

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    ArtifactVerification,
    NotificationOutbox,
    ServiceHeartbeat,
    SourceState,
    TaskRecord,
    UpdateReviewCase,
)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)



def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _escape(value: object) -> str:
    return str(value).replace('\\', '\\\\').replace('\n', '\\n').replace('"', '\\"')


def _metric(name: str, value: int | float, labels: dict[str, object] | None = None) -> str:
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        value = 0
    suffix = ""
    if labels:
        suffix = "{" + ",".join(f'{key}="{_escape(val)}"' for key, val in sorted(labels.items())) + "}"
    return f"{name}{suffix} {value}"


def _enum_value(value: object) -> str:
    return str(getattr(value, "value", value))


async def _group_counts(session: AsyncSession, model, column) -> list[tuple[object, int]]:
    rows = await session.execute(select(column, func.count()).select_from(model).group_by(column))
    return [(key, int(count)) for key, count in rows.all()]


async def render_database_metrics(session: AsyncSession, *, stale_after_seconds: int = 90) -> str:
    """Render low-cardinality, cross-process metrics from the authoritative database.

    These metrics intentionally avoid workspace IDs, task IDs, URLs and other high-cardinality
    labels. They complement process-local counters that are not automatically shared between
    containers.
    """
    started = time.perf_counter()
    lines: list[str] = [
        "# HELP radar_db_snapshot_success Whether the authoritative database metric snapshot succeeded.",
        "# TYPE radar_db_snapshot_success gauge",
        _metric("radar_db_snapshot_success", 1),
        "# HELP radar_db_task_records Current task records grouped by status.",
        "# TYPE radar_db_task_records gauge",
    ]

    for status, count in await _group_counts(session, TaskRecord, TaskRecord.status):
        lines.append(_metric("radar_db_task_records", count, {"status": _enum_value(status)}))

    lines += [
        "# HELP radar_db_review_cases Current update review cases grouped by status and severity.",
        "# TYPE radar_db_review_cases gauge",
    ]
    review_rows = await session.execute(
        select(UpdateReviewCase.status, UpdateReviewCase.severity, func.count())
        .group_by(UpdateReviewCase.status, UpdateReviewCase.severity)
    )
    for status, severity, count in review_rows.all():
        lines.append(
            _metric(
                "radar_db_review_cases",
                int(count),
                {"status": _enum_value(status), "severity": _enum_value(severity)},
            )
        )

    lines += [
        "# HELP radar_db_artifact_verifications Current artifact verification records grouped by status.",
        "# TYPE radar_db_artifact_verifications gauge",
    ]
    for status, count in await _group_counts(session, ArtifactVerification, ArtifactVerification.status):
        lines.append(_metric("radar_db_artifact_verifications", count, {"status": _enum_value(status)}))

    lines += [
        "# HELP radar_db_notification_outbox Current notification outbox records grouped by status.",
        "# TYPE radar_db_notification_outbox gauge",
    ]
    for status, count in await _group_counts(session, NotificationOutbox, NotificationOutbox.status):
        lines.append(_metric("radar_db_notification_outbox", count, {"status": _enum_value(status)}))

    now = utcnow()
    cutoff = now.timestamp() - stale_after_seconds
    lines += [
        "# HELP radar_db_service_instances Service heartbeat instances grouped by service and liveness.",
        "# TYPE radar_db_service_instances gauge",
    ]
    heartbeat_rows = await session.execute(
        # exited_at IS NULL: tombstoned instances are forensic history, not
        # live gauge samples (the stale state bucket is for stalled writers).
        select(ServiceHeartbeat.service_name, ServiceHeartbeat.last_seen_at).where(
            ServiceHeartbeat.exited_at.is_(None)
        )
    )
    service_counts: dict[tuple[str, str], int] = {}
    for service_name, last_seen_at in heartbeat_rows.all():
        aware_last_seen = _aware(last_seen_at)
        timestamp = aware_last_seen.timestamp() if aware_last_seen else 0
        state = "healthy" if timestamp >= cutoff else "stale"
        key = (str(service_name), state)
        service_counts[key] = service_counts.get(key, 0) + 1
    for (service, state), count in sorted(service_counts.items()):
        lines.append(_metric("radar_db_service_instances", count, {"service": service, "state": state}))

    lines += [
        "# HELP radar_db_source_health_score Source health score from the shared state table.",
        "# TYPE radar_db_source_health_score gauge",
        "# HELP radar_db_source_cooldown_remaining_seconds Remaining source cooldown from shared state.",
        "# TYPE radar_db_source_cooldown_remaining_seconds gauge",
    ]
    source_rows = await session.execute(
        select(SourceState.source, SourceState.health_score, SourceState.cooldown_until)
    )
    for source, score, cooldown_until in source_rows.all():
        aware_cooldown = _aware(cooldown_until)
        remaining = max(0.0, (aware_cooldown - now).total_seconds()) if aware_cooldown else 0.0
        lines.append(_metric("radar_db_source_health_score", float(score or 0), {"source": source}))
        lines.append(_metric("radar_db_source_cooldown_remaining_seconds", remaining, {"source": source}))

    lines += [
        "# HELP radar_db_snapshot_duration_seconds Time spent generating the authoritative database metric snapshot.",
        "# TYPE radar_db_snapshot_duration_seconds gauge",
        _metric("radar_db_snapshot_duration_seconds", time.perf_counter() - started),
    ]
    return "\n".join(lines) + "\n"


def render_database_metrics_error(error: Exception) -> str:
    # Do not expose raw database URLs or credentials in Prometheus output.
    kind = type(error).__name__
    return "\n".join(
        [
            "# HELP radar_db_snapshot_success Whether the authoritative database metric snapshot succeeded.",
            "# TYPE radar_db_snapshot_success gauge",
            _metric("radar_db_snapshot_success", 0),
            "# HELP radar_db_snapshot_error Database snapshot failures grouped by exception type.",
            "# TYPE radar_db_snapshot_error gauge",
            _metric("radar_db_snapshot_error", 1, {"type": kind}),
            "",
        ]
    )
