from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.messaging import publish_json
from app.metrics import TASKS_CREATED
from app.models import TaskRecord, TaskStatus
from app.services.runtime_monitoring import ensure_utc

logger = logging.getLogger(__name__)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


async def create_task(
    session: AsyncSession,
    *,
    task_type: str,
    subject: str,
    dedupe_key: str,
    payload: dict[str, Any],
    workspace_id: str | None,
    priority: int = 50,
    not_before: datetime | None = None,
    max_attempts: int | None = None,
) -> tuple[TaskRecord, bool]:
    existing = await session.scalar(select(TaskRecord).where(TaskRecord.dedupe_key == dedupe_key))
    if existing:
        return existing, False
    task = TaskRecord(
        task_type=task_type,
        subject=subject,
        dedupe_key=dedupe_key,
        payload_json=payload,
        workspace_id=workspace_id,
        priority=priority,
        not_before=not_before or utcnow(),
        max_attempts=max_attempts or get_settings().task_max_attempts,
    )
    try:
        async with session.begin_nested():
            session.add(task)
            await session.flush()
            TASKS_CREATED.labels(task_type).inc()
    except IntegrityError:
        existing = await session.scalar(select(TaskRecord).where(TaskRecord.dedupe_key == dedupe_key))
        if existing is None:
            raise
        return existing, False
    return task, True


async def dispatch_once(session: AsyncSession, nc, settings: Settings | None = None) -> int:
    settings = settings or get_settings()
    now = utcnow()
    # SQLite stores naive UTC; comparisons against aware datetimes crash the
    # ORM's post-synchronize evaluation (offset-naive vs offset-aware).
    # PostgreSQL timestamptz requires aware UTC: binding a naive UTC value is
    # re-interpreted in the session timezone (e.g. Asia/Shanghai, -8h) and
    # every not_before comparison silently misses new tasks.
    if session.get_bind().dialect.name == "sqlite":
        now_naive = now.replace(tzinfo=None)
    else:
        now_naive = now
    statement = (
        select(TaskRecord)
        .where(
            TaskRecord.status.in_([TaskStatus.QUEUED, TaskStatus.RETRY]),
            TaskRecord.not_before <= now_naive,
            or_(TaskRecord.lease_expires_at.is_(None), TaskRecord.lease_expires_at < now_naive),
        )
        .order_by(TaskRecord.priority.desc(), TaskRecord.created_at)
        .limit(settings.worker_fetch_batch * 5)
        .with_for_update(skip_locked=True)
    )
    rows = list((await session.scalars(statement)).all())
    dispatched = 0
    # Self-heal: tasks dispatched long ago that no worker ever claimed (e.g. a
    # missing lane) would otherwise rotate RETRY -> DISPATCHED forever. Legacy
    # tasks stuck in DISPATCHED without a dispatch timestamp (dispatched_at IS
    # NULL, created before this build) are failed by creation time instead.
    unclaimed_before = now_naive - timedelta(minutes=settings.task_unclaimed_failure_minutes)
    await session.execute(
        update(TaskRecord)
        .where(
            TaskRecord.status.in_([TaskStatus.QUEUED, TaskStatus.DISPATCHED, TaskStatus.RETRY]),
            TaskRecord.attempt_count == 0,
            or_(
                and_(TaskRecord.dispatched_at.is_not(None), TaskRecord.dispatched_at < unclaimed_before),
                and_(TaskRecord.dispatched_at.is_(None), TaskRecord.created_at < unclaimed_before),
            ),
        )
        .values(
            status=TaskStatus.FAILED,
            finished_at=now,
            last_error="任务多次投递后仍无消费者领取，已自动失败",
        )
        # Skip the ORM post-synchronize evaluate: its naive-vs-aware datetime
        # comparison raises on SQLite rows read back as naive.
        .execution_options(synchronize_session=False)
    )
    for task in rows:
        dispatch_id = f"{task.id}:{task.attempt_count}:{int(task.not_before.timestamp())}"
        await publish_json(nc, task.subject, {"task_id": task.id, "task_type": task.task_type}, message_id=dispatch_id)
        task.status = TaskStatus.DISPATCHED
        task.dispatched_at = now
        task.lease_owner = None
        task.lease_expires_at = None
        dispatched += 1
    await session.commit()
    return dispatched


async def claim_task(session: AsyncSession, task_id: str, worker_id: str, settings: Settings | None = None) -> TaskRecord | None:
    settings = settings or get_settings()
    now = utcnow()
    task = await session.scalar(select(TaskRecord).where(TaskRecord.id == task_id).with_for_update())
    if task is None or task.status in {TaskStatus.SUCCEEDED, TaskStatus.CANCELED, TaskStatus.FAILED}:
        return None
    not_before = ensure_utc(task.not_before)
    if not_before is not None and not_before > now:
        return None
    lease_expires = ensure_utc(task.lease_expires_at)
    if task.status == TaskStatus.RUNNING and lease_expires and lease_expires > now:
        return None
    task.status = TaskStatus.RUNNING
    task.dispatched_at = task.dispatched_at or now
    task.attempt_count += 1
    task.started_at = task.started_at or now
    task.lease_owner = worker_id
    task.lease_expires_at = now + timedelta(seconds=settings.task_lease_seconds)
    await session.commit()
    await session.refresh(task)
    return task


async def renew_task_lease(session: AsyncSession, task_id: str, worker_id: str, settings: Settings | None = None) -> bool:
    settings = settings or get_settings()
    now = utcnow()
    task = await session.scalar(select(TaskRecord).where(TaskRecord.id == task_id).with_for_update())
    if task is None or task.status != TaskStatus.RUNNING or task.lease_owner != worker_id:
        return False
    task.lease_expires_at = now + timedelta(seconds=settings.task_lease_seconds)
    await session.commit()
    return True


async def complete_task(
    session: AsyncSession, task: TaskRecord, result: dict[str, Any] | None = None, worker_id: str | None = None
) -> bool:
    # CAS completion: ownership must be proven against the DATABASE row, not
    # the in-memory object (expire_on_commit=False keeps task.lease_owner
    # stale — it always matches this worker even after maintenance reclaimed
    # the task and a second worker took over). The conditional UPDATE only
    # lands while this worker still owns a RUNNING lease.
    now = utcnow()
    predicate = [TaskRecord.id == task.id, TaskRecord.status == TaskStatus.RUNNING]
    if worker_id is not None:
        predicate.append(TaskRecord.lease_owner == worker_id)
    # no_autoflush matters: an ORM-enabled UPDATE flushes pending session
    # changes first, so any in-memory drift on the task row (the very stale
    # state this CAS exists to defeat) would be written to the database
    # BEFORE the WHERE clause ran, making the guard vacuous.
    with session.no_autoflush:
        claim = await session.execute(
            update(TaskRecord)
            .where(*predicate)
            .values(
                status=TaskStatus.SUCCEEDED,
                result_json=result or {},
                last_error=None,
                lease_owner=None,
                lease_expires_at=None,
                finished_at=now,
            )
            .execution_options(synchronize_session=False)
        )
    won = bool(claim.rowcount)
    if won:
        await session.commit()
        # Mirror the authoritative row so a later flush cannot resurrect stale values.
        task.status = TaskStatus.SUCCEEDED
        task.result_json = result or {}
        task.last_error = None
        task.lease_owner = None
        task.lease_expires_at = None
        task.finished_at = now
    else:
        # Lost the race: discard every uncommitted in-session change (they
        # belong to a side effect the new owner is already re-running) and
        # reload the authoritative state.
        await session.rollback()
        await session.refresh(task)
    return won


async def fail_or_retry_task(
    session: AsyncSession, task: TaskRecord, error: Exception, settings: Settings | None = None, worker_id: str | None = None
) -> bool:
    settings = settings or get_settings()
    now = utcnow()
    # Same CAS contract as complete_task: only the worker that still owns the
    # RUNNING lease may decide the outcome; a reclaimed task is not ours to
    # fail or reschedule.
    predicate = [TaskRecord.id == task.id, TaskRecord.status == TaskStatus.RUNNING]
    if worker_id is not None:
        predicate.append(TaskRecord.lease_owner == worker_id)
    last_error = str(error)[:8000]
    if task.attempt_count >= task.max_attempts:
        values = {
            "status": TaskStatus.FAILED,
            "finished_at": now,
            "lease_owner": None,
            "lease_expires_at": None,
            "last_error": last_error,
        }
        will_retry = False
    else:
        delay = min(30 * (2 ** max(task.attempt_count - 1, 0)), 3600)
        values = {
            "status": TaskStatus.RETRY,
            "lease_owner": None,
            "lease_expires_at": None,
            "last_error": last_error,
            "not_before": now + timedelta(seconds=delay),
            "dispatched_at": None,
            "finished_at": None,
        }
        will_retry = True
    # no_autoflush for the same reason as complete_task: never let pending
    # in-memory state leak into the database ahead of the ownership WHERE.
    with session.no_autoflush:
        claim = await session.execute(
            update(TaskRecord).where(*predicate).values(**values).execution_options(synchronize_session=False)
        )
    won = bool(claim.rowcount)
    if won:
        await session.commit()
        task.status = values["status"]
        task.lease_owner = None
        task.lease_expires_at = None
        task.last_error = last_error
        for field in ("finished_at", "not_before", "dispatched_at"):
            if field in values:
                setattr(task, field, values[field])
    else:
        await session.rollback()
        await session.refresh(task)
    return won
