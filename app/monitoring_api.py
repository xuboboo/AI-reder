from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any, Iterable

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db import get_session
from app.models import NotificationOutbox, SourceHealthSample, TaskRecord, User, UserRole
from app.security import get_current_user
from app.services.runtime_monitoring import (
    bucket_runtime_timeline,
    build_runtime_alerts,
    collect_database_health,
    collect_nats_health,
    collect_notification_health,
    collect_quality_health,
    collect_service_health,
    collect_source_health,
    collect_task_health,
    derive_overall_status,
)

from app.source_registry import ACTIVE_SOURCE_KEYS
from app.timeutil import utcnow

router = APIRouter(prefix="/api/v1/system/monitoring", tags=["runtime-monitoring"])


def require_admin_user(user: User) -> None:
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")


def _rows_as_objects(rows: Iterable[Any], fields: list[str]) -> list[SimpleNamespace]:
    """Map multi-column SQLAlchemy rows into attribute objects for timeline bucketing.

    session.scalars(select(col_a, col_b)) only yields the first column and must not be used here.
    """
    return [SimpleNamespace(**{name: row[index] for index, name in enumerate(fields)}) for row in rows]


@router.get("/summary")
async def runtime_monitoring_summary(
    hours: int = Query(24, ge=1, le=168),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    require_admin_user(user)
    # AsyncSession does not support concurrent operations. Database snapshots are
    # collected sequentially; the NATS probe is an independent internal HTTP call.
    messaging = await collect_nats_health(settings)
    services = await collect_service_health(session, settings)
    tasks = await collect_task_health(session, user, hours)
    notifications = await collect_notification_health(session, user, hours)
    sources = await collect_source_health(session)
    quality = await collect_quality_health(session, user, hours)
    database = await collect_database_health(session, settings)
    summary: dict[str, Any] = {
        "generated_at": utcnow(),
        "window_hours": hours,
        "services": services,
        "tasks": tasks,
        "notifications": notifications,
        "sources": sources,
        "quality": quality,
        "database": database,
        "messaging": messaging,
    }
    alerts = build_runtime_alerts(summary)
    summary["alerts"] = alerts
    summary["overall_status"] = derive_overall_status(alerts)
    return summary


@router.get("/timeline")
async def runtime_monitoring_timeline(
    hours: int = Query(24, ge=1, le=168),
    bucket_minutes: int = Query(30, ge=5, le=360),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    require_admin_user(user)
    now = utcnow()
    cutoff = now - timedelta(hours=hours)
    task_scope = or_(TaskRecord.workspace_id == user.workspace_id, TaskRecord.workspace_id.is_(None))
    task_result = await session.execute(
        select(TaskRecord.created_at, TaskRecord.finished_at, TaskRecord.status)
        .where(task_scope, or_(TaskRecord.created_at >= cutoff, TaskRecord.finished_at >= cutoff))
        .order_by(TaskRecord.created_at.desc())
        .limit(50000)
    )
    tasks = _rows_as_objects(task_result.all(), ["created_at", "finished_at", "status"])
    notification_result = await session.execute(
        select(NotificationOutbox.created_at, NotificationOutbox.sent_at, NotificationOutbox.status)
        .where(
            NotificationOutbox.workspace_id == user.workspace_id,
            or_(NotificationOutbox.created_at >= cutoff, NotificationOutbox.sent_at >= cutoff),
        )
        .order_by(NotificationOutbox.created_at.desc())
        .limit(50000)
    )
    notifications = _rows_as_objects(notification_result.all(), ["created_at", "sent_at", "status"])
    probe_result = await session.execute(
        select(SourceHealthSample.created_at, SourceHealthSample.success)
        .where(SourceHealthSample.source.in_(ACTIVE_SOURCE_KEYS), SourceHealthSample.created_at >= cutoff)
        .order_by(SourceHealthSample.created_at.desc())
        .limit(50000)
    )
    probes = _rows_as_objects(probe_result.all(), ["created_at", "success"])
    points = bucket_runtime_timeline(
        now=now,
        hours=hours,
        bucket_minutes=bucket_minutes,
        tasks=tasks,
        notifications=notifications,
        probes=probes,
    )
    return {
        "generated_at": now,
        "hours": hours,
        "bucket_minutes": bucket_minutes,
        "points": points,
        "truncated": len(tasks) >= 50000 or len(notifications) >= 50000 or len(probes) >= 50000,
    }