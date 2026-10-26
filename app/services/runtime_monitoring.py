from __future__ import annotations

import math
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

import httpx
from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models import (
    ArtifactStatus,
    ArtifactVerification,
    NotificationChannel,
    NotificationOutbox,
    NotificationStatus,
    ServiceHeartbeat,
    SourceHealthSample,
    SourceHealthStatus,
    SourceState,
    TaskRecord,
    TaskStatus,
    UpdateReviewCase,
    ReviewStatus,
    User,
)

from app.source_registry import ACTIVE_SOURCE_KEYS
from app.timeutil import ensure_utc, utcnow


ACTIVE_TASK_STATUSES = {
    TaskStatus.QUEUED,
    TaskStatus.DISPATCHED,
    TaskStatus.RUNNING,
    TaskStatus.RETRY,
}
CORE_SERVICES = (
    "api",
    "task-dispatcher",
    "import-worker",
    "bulk-worker",
    "monitor-default-worker",
    "search-default-worker",
    "artifact-worker",
    "monitor-scheduler",
    "collector-scheduler",
    "source-health-worker",
    "notifier",
    "maintenance-worker",
)


def seconds_since(value: datetime | None, now: datetime | None = None) -> float | None:
    value = ensure_utc(value)
    if value is None:
        return None
    return max(0.0, ((now or utcnow()) - value).total_seconds())


def percentile(values: Iterable[float], quantile: float) -> float | None:
    ordered = sorted(float(value) for value in values if value is not None and math.isfinite(float(value)))
    if not ordered:
        return None
    quantile = min(1.0, max(0.0, quantile))
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * quantile
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    weight = position - lower
    return ordered[lower] * (1 - weight) + ordered[upper] * weight


def _enum_value(value: Any) -> str:
    return getattr(value, "value", str(value))


def _task_scope(user: User):
    return or_(TaskRecord.workspace_id == user.workspace_id, TaskRecord.workspace_id.is_(None))


def _oldest_age(values: Iterable[datetime | None], now: datetime) -> float:
    ages = [seconds_since(value, now) for value in values]
    filtered = [age for age in ages if age is not None]
    return max(filtered, default=0.0)


async def collect_service_health(session: AsyncSession, settings: Settings) -> dict[str, Any]:
    now = utcnow()
    cutoff = now - timedelta(seconds=settings.service_heartbeat_stale_seconds)
    # exited_at IS NULL: tombstoned (dead/replaced) instances stay in the DB
    # for outage forensics but must not surface as stale instances here.
    rows = list((await session.scalars(select(ServiceHeartbeat).where(ServiceHeartbeat.exited_at.is_(None)).order_by(ServiceHeartbeat.service_name, ServiceHeartbeat.last_seen_at.desc()).limit(2000))).all())
    instances: list[dict[str, Any]] = []
    healthy_by_service: Counter[str] = Counter()
    stale_by_service: Counter[str] = Counter()
    for row in rows:
        last_seen = ensure_utc(row.last_seen_at)
        healthy = bool(last_seen and last_seen >= cutoff)
        if healthy:
            healthy_by_service[row.service_name] += 1
        else:
            stale_by_service[row.service_name] += 1
        instances.append(
            {
                "id": row.id,
                "service_name": row.service_name,
                "lane": row.lane,
                "hostname": row.hostname,
                "process_id": row.process_id,
                "metadata": row.metadata_json or {},
                "started_at": row.started_at,
                "last_seen_at": row.last_seen_at,
                "last_seen_age_seconds": seconds_since(row.last_seen_at, now),
                "healthy": healthy,
            }
        )
    missing = [name for name in CORE_SERVICES if healthy_by_service[name] == 0]
    return {
        "stale_after_seconds": settings.service_heartbeat_stale_seconds,
        "healthy_instance_count": sum(healthy_by_service.values()),
        "stale_instance_count": sum(stale_by_service.values()),
        "healthy_service_count": len(healthy_by_service),
        "expected_service_count": len(CORE_SERVICES),
        "missing_core_services": missing,
        "instances": instances,
    }


async def collect_task_health(session: AsyncSession, user: User, hours: int) -> dict[str, Any]:
    now = utcnow()
    cutoff = now - timedelta(hours=hours)
    scope = _task_scope(user)
    grouped = (await session.execute(select(TaskRecord.status, func.count()).where(scope).group_by(TaskRecord.status))).all()
    counts = {_enum_value(status): int(count) for status, count in grouped}
    exact_backlog = sum(counts.get(_enum_value(status), 0) for status in ACTIVE_TASK_STATUSES)

    # "Oldest wait" must reflect consumer lag, not historical created_at of a healthy backoff retry.
    # - QUEUED: waiting since created_at
    # - RETRY due now: waiting since not_before
    # - RETRY scheduled later: not waiting yet (excluded)
    # - DISPATCHED/RUNNING: waiting/running since dispatched_at/started_at/created_at
    active_rows = list(
        (
            await session.execute(
                select(
                    TaskRecord.status,
                    TaskRecord.created_at,
                    TaskRecord.not_before,
                    TaskRecord.dispatched_at,
                    TaskRecord.started_at,
                    TaskRecord.lease_expires_at,
                ).where(scope, TaskRecord.status.in_(list(ACTIVE_TASK_STATUSES)))
            )
        ).all()
    )
    wait_ages: list[float] = []
    orphan_running = 0
    for status, created_at, not_before, dispatched_at, started_at, lease_expires_at in active_rows:
        status_value = _enum_value(status)
        if status_value == TaskStatus.RETRY.value:
            due = ensure_utc(not_before) or ensure_utc(created_at)
            if due and due > now:
                continue
            anchor = due or ensure_utc(created_at)
        elif status_value == TaskStatus.QUEUED.value:
            anchor = ensure_utc(created_at)
        elif status_value == TaskStatus.DISPATCHED.value:
            anchor = ensure_utc(dispatched_at) or ensure_utc(created_at)
        else:  # RUNNING
            lease = ensure_utc(lease_expires_at)
            if lease is None:
                orphan_running += 1
            anchor = ensure_utc(started_at) or ensure_utc(dispatched_at) or ensure_utc(created_at)
        age = seconds_since(anchor, now)
        if age is not None:
            wait_ages.append(age)
    oldest_backlog_age = max(wait_ages, default=0.0)
    expired_leases = int(
        (
            await session.execute(
                select(func.count()).select_from(TaskRecord).where(
                    scope,
                    TaskRecord.status.in_([TaskStatus.RUNNING, TaskStatus.DISPATCHED]),
                    TaskRecord.lease_expires_at.is_not(None),
                    TaskRecord.lease_expires_at < now,
                )
            )
        ).scalar_one()
        or 0
    ) + orphan_running

    recent_grouped = (
        await session.execute(
            select(TaskRecord.status, func.count())
            .where(scope, TaskRecord.created_at >= cutoff)
            .group_by(TaskRecord.status)
        )
    ).all()
    recent_counts = {_enum_value(status): int(count) for status, count in recent_grouped}
    completed = recent_counts.get("succeeded", 0)
    failed = recent_counts.get("failed", 0)
    created_in_window = sum(recent_counts.values())

    duration_rows = (
        await session.execute(
            select(TaskRecord.started_at, TaskRecord.finished_at)
            .where(
                scope,
                TaskRecord.finished_at >= cutoff,
                TaskRecord.started_at.is_not(None),
                TaskRecord.finished_at.is_not(None),
                TaskRecord.status.in_([TaskStatus.SUCCEEDED, TaskStatus.FAILED]),
            )
            .order_by(TaskRecord.finished_at.desc())
            .limit(10000)
        )
    ).all()
    duration_values: list[float] = []
    for started_at, finished_at in duration_rows:
        started = ensure_utc(started_at)
        finished = ensure_utc(finished_at)
        if started and finished and finished >= started:
            duration_values.append((finished - started).total_seconds())

    queue_rows = (
        await session.execute(
            select(TaskRecord.subject, TaskRecord.status, func.count(), func.min(TaskRecord.created_at))
            .where(scope, TaskRecord.status.in_(list(ACTIVE_TASK_STATUSES)))
            .group_by(TaskRecord.subject, TaskRecord.status)
        )
    ).all()
    by_subject: dict[str, dict[str, Any]] = {}
    for subject, status, count, oldest in queue_rows:
        item = by_subject.setdefault(subject, {"subject": subject, "total": 0, "statuses": {}, "oldest": oldest})
        item["total"] += int(count)
        item["statuses"][_enum_value(status)] = int(count)
        if oldest and (item["oldest"] is None or oldest < item["oldest"]):
            item["oldest"] = oldest
    queue_subjects = sorted(
        (
            {
                "subject": item["subject"],
                "total": item["total"],
                "statuses": item["statuses"],
                "oldest_age_seconds": seconds_since(item["oldest"], now) or 0.0,
            }
            for item in by_subject.values()
        ),
        key=lambda item: (-item["total"], item["subject"]),
    )[:30]

    finished_total = completed + failed
    return {
        "counts": counts,
        "backlog": exact_backlog,
        "oldest_backlog_age_seconds": oldest_backlog_age,
        "expired_lease_count": expired_leases,
        "created_in_window": created_in_window,
        "succeeded_in_window": completed,
        "failed_in_window": failed,
        "success_rate": (completed / finished_total * 100.0) if finished_total else None,
        "duration_p50_seconds": percentile(duration_values, 0.50),
        "duration_p95_seconds": percentile(duration_values, 0.95),
        "duration_max_seconds": max(duration_values, default=None),
        "duration_sample_count": len(duration_values),
        "queue_subjects": queue_subjects,
        "truncated": len(duration_rows) >= 10000,
    }


async def collect_notification_health(session: AsyncSession, user: User, hours: int) -> dict[str, Any]:
    now = utcnow()
    cutoff = now - timedelta(hours=hours)
    grouped = (
        await session.execute(
            select(NotificationOutbox.status, func.count())
            .where(or_(NotificationOutbox.workspace_id == user.workspace_id, NotificationOutbox.workspace_id.is_(None)))
            .group_by(NotificationOutbox.status)
        )
    ).all()
    counts = {_enum_value(status): int(count) for status, count in grouped}

    sent = int(
        (
            await session.execute(
                select(func.count()).select_from(NotificationOutbox).where(
                    or_(NotificationOutbox.workspace_id == user.workspace_id, NotificationOutbox.workspace_id.is_(None)),
                    NotificationOutbox.status == NotificationStatus.SENT,
                    NotificationOutbox.sent_at >= cutoff,
                )
            )
        ).scalar_one()
        or 0
    )
    dead = int(
        (
            await session.execute(
                select(func.count()).select_from(NotificationOutbox).where(
                    or_(NotificationOutbox.workspace_id == user.workspace_id, NotificationOutbox.workspace_id.is_(None)),
                    NotificationOutbox.status == NotificationStatus.DEAD,
                    NotificationOutbox.created_at >= cutoff,
                )
            )
        ).scalar_one()
        or 0
    )
    oldest_pending = (
        await session.execute(
            select(func.min(NotificationOutbox.created_at)).where(
                or_(NotificationOutbox.workspace_id == user.workspace_id, NotificationOutbox.workspace_id.is_(None)),
                NotificationOutbox.status.in_([NotificationStatus.PENDING, NotificationStatus.SENDING, NotificationStatus.RETRY]),
            )
        )
    ).scalar_one_or_none()
    channels = list(
        (
            await session.scalars(
                select(NotificationChannel).where(NotificationChannel.workspace_id == user.workspace_id).order_by(NotificationChannel.name)
            )
        ).all()
    )
    delivery_rows = (await session.execute(
        select(NotificationOutbox.created_at, NotificationOutbox.sent_at).where(
            or_(NotificationOutbox.workspace_id == user.workspace_id, NotificationOutbox.workspace_id.is_(None)),
            NotificationOutbox.status == NotificationStatus.SENT,
            NotificationOutbox.sent_at >= cutoff,
        ).order_by(NotificationOutbox.sent_at.desc()).limit(10001)
    )).all()
    delivery_seconds = [max(0.0, (ensure_utc(end) - ensure_utc(start)).total_seconds())
                        for start, end in delivery_rows[:10000] if start and end]
    total_final = sent + dead
    return {
        "counts": counts,
        "pending": sum(counts.get(name, 0) for name in ("pending", "sending", "retry")),
        "oldest_pending_age_seconds": seconds_since(oldest_pending, now) or 0.0,
        "sent_in_window": sent,
        "dead_in_window": dead,
        "delivery_success_rate": (sent / total_final * 100.0) if total_final else None,
        "enabled_channel_count": sum(1 for row in channels if row.is_enabled),
        "channel_count": len(channels),
        "channels": [
            {
                "id": row.id,
                "name": row.name,
                "type": _enum_value(row.channel_type),
                "enabled": row.is_enabled,
                "last_test_at": row.last_test_at,
                "last_test_status": row.last_test_status,
                "last_error": row.last_error,
            }
            for row in channels
        ],
        "delivery_latency_p95_seconds": percentile(delivery_seconds, 0.95),
        "delivery_latency_max_seconds": max(delivery_seconds, default=0.0),
        "delivery_over_60s": sum(value > 60 for value in delivery_seconds),
        "delivery_latency_sample_count": len(delivery_seconds),
        "delivery_latency_truncated": len(delivery_rows) > 10000,
        "truncated": False,
    }


async def collect_quality_health(session: AsyncSession, user: User, hours: int) -> dict[str, Any]:
    now = utcnow()
    cutoff = now - timedelta(hours=hours)
    review_rows = (
        await session.execute(
            select(UpdateReviewCase.status, func.count())
            .where(UpdateReviewCase.workspace_id == user.workspace_id)
            .group_by(UpdateReviewCase.status)
        )
    ).all()
    review_counts = {_enum_value(status): int(count) for status, count in review_rows}
    high_risk = int((await session.execute(select(func.count()).select_from(UpdateReviewCase).where(UpdateReviewCase.workspace_id == user.workspace_id, UpdateReviewCase.status == ReviewStatus.PENDING, UpdateReviewCase.risk_score >= 60))).scalar_one() or 0)
    oldest_review = (await session.execute(select(func.min(UpdateReviewCase.created_at)).where(UpdateReviewCase.workspace_id == user.workspace_id, UpdateReviewCase.status == ReviewStatus.PENDING))).scalar_one_or_none()
    artifact_rows = (
        await session.execute(
            select(ArtifactVerification.status, func.count())
            .where(ArtifactVerification.workspace_id == user.workspace_id)
            .group_by(ArtifactVerification.status)
        )
    ).all()
    artifact_counts = {_enum_value(status): int(count) for status, count in artifact_rows}
    recent_failed = int((await session.execute(select(func.count()).select_from(ArtifactVerification).where(ArtifactVerification.workspace_id == user.workspace_id, ArtifactVerification.status == ArtifactStatus.FAILED, ArtifactVerification.created_at >= cutoff))).scalar_one() or 0)
    return {
        "review_counts": review_counts,
        "pending_reviews": review_counts.get("pending", 0),
        "high_risk_pending": high_risk,
        "oldest_pending_age_seconds": seconds_since(oldest_review, now) or 0.0,
        "artifact_counts": artifact_counts,
        "artifact_in_progress": artifact_counts.get("queued", 0) + artifact_counts.get("downloading", 0),
        "artifact_failures_in_window": recent_failed,
    }


async def collect_source_health(session: AsyncSession) -> dict[str, Any]:
    rows = list((await session.scalars(
        select(SourceState).where(SourceState.source.in_(ACTIVE_SOURCE_KEYS)).order_by(SourceState.source)
    )).all())
    counts = Counter(_enum_value(row.health_status) for row in rows)
    return {
        "counts": dict(counts),
        "healthy_count": counts.get("healthy", 0),
        "unhealthy_count": sum(count for status, count in counts.items() if status not in {"healthy", "unknown", "disabled", "maintenance"}),
        "average_health_score": round(sum(float(row.health_score or 0) for row in rows) / len(rows), 1) if rows else None,
        "sources": [
            {
                "source": row.source,
                "status": _enum_value(row.health_status),
                "health_score": row.health_score,
                "last_success_at": row.last_success_at,
                "last_probe_at": row.last_probe_at,
                "last_http_status": row.last_http_status,
                "last_latency_ms": row.last_latency_ms,
                "cooldown_until": row.cooldown_until,
                "cooldown_reason": row.cooldown_reason,
                "last_error": row.last_error,
                "current_rpm_limit": row.current_rpm_limit,
                "current_concurrency": row.current_concurrency,
            }
            for row in rows
        ],
    }


def _pool_snapshot() -> dict[str, Any]:
    from app.db import engine
    pool = engine.sync_engine.pool
    result: dict[str, Any] = {"class": pool.__class__.__name__}
    for key, method_name in (
        ("size", "size"),
        ("checked_in", "checkedin"),
        ("checked_out", "checkedout"),
        ("overflow", "overflow"),
    ):
        method = getattr(pool, method_name, None)
        if callable(method):
            try:
                result[key] = int(method())
            except Exception:
                result[key] = None
    return result


async def collect_database_health(session: AsyncSession, settings: Settings) -> dict[str, Any]:
    from app.db import engine
    started = utcnow()
    result: dict[str, Any] = {
        "available": False,
        "dialect": engine.dialect.name,
        "latency_ms": None,
        "pool": _pool_snapshot(),
        "statistics": {},
        "activity": {},
        "error": None,
    }
    try:
        await session.execute(text("SELECT 1"))
        result["available"] = True
        result["latency_ms"] = round((utcnow() - started).total_seconds() * 1000.0, 2)
        if engine.dialect.name == "postgresql":
            stat_row = (
                await session.execute(
                    text(
                        """
                        SELECT numbackends, xact_commit, xact_rollback, blks_read, blks_hit,
                               tup_returned, tup_fetched, tup_inserted, tup_updated, tup_deleted,
                               temp_files, temp_bytes, deadlocks, stats_reset
                        FROM pg_stat_database WHERE datname = current_database()
                        """
                    )
                )
            ).mappings().first()
            if stat_row:
                stats = dict(stat_row)
                reads = int(stats.get("blks_read") or 0)
                hits = int(stats.get("blks_hit") or 0)
                stats["cache_hit_ratio"] = round(hits / (hits + reads) * 100.0, 3) if hits + reads else None
                result["statistics"] = stats
            activity_rows = (
                await session.execute(
                    text(
                        """
                        SELECT COALESCE(state, 'unknown') AS state, count(*) AS count
                        FROM pg_stat_activity
                        WHERE datname = current_database()
                        GROUP BY COALESCE(state, 'unknown')
                        """
                    )
                )
            ).mappings().all()
            result["activity"] = {str(row["state"]): int(row["count"]) for row in activity_rows}
            waiting = (
                await session.execute(
                    text("SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND state <> 'idle' AND wait_event IS NOT NULL")
                )
            ).scalar_one()
            result["waiting_connections"] = int(waiting or 0)
        elif settings.database_url.startswith("sqlite"):
            page_count = int((await session.execute(text("PRAGMA page_count"))).scalar_one() or 0)
            page_size = int((await session.execute(text("PRAGMA page_size"))).scalar_one() or 0)
            result["statistics"] = {
                "page_count": page_count,
                "page_size": page_size,
                "database_bytes": page_count * page_size,
            }
    except Exception as exc:
        result["error"] = f"{exc.__class__.__name__}: {exc}"
    return result


async def collect_nats_health(settings: Settings) -> dict[str, Any]:
    base = settings.nats_monitor_url.rstrip("/")
    result: dict[str, Any] = {
        "available": False,
        "monitor_url": base,
        "latency_ms": None,
        "server": {},
        "jetstream": {},
        "error": None,
    }
    started = utcnow()
    try:
        timeout = httpx.Timeout(settings.runtime_monitor_timeout_seconds)
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            health_response = await client.get(f"{base}/healthz")
            health_response.raise_for_status()
            varz_response, jsz_response = await _gather_monitor_responses(client, base)
        result["available"] = True
        result["latency_ms"] = round((utcnow() - started).total_seconds() * 1000.0, 2)
        varz = varz_response.json()
        jsz = jsz_response.json()
        result["server"] = {
            "name": varz.get("server_name") or varz.get("name"),
            "id": varz.get("server_id"),
            "version": varz.get("version"),
            "uptime": varz.get("uptime"),
            "connections": varz.get("connections", 0),
            "subscriptions": varz.get("subscriptions", 0),
            "in_msgs": varz.get("in_msgs", 0),
            "out_msgs": varz.get("out_msgs", 0),
            "in_bytes": varz.get("in_bytes", 0),
            "out_bytes": varz.get("out_bytes", 0),
            "slow_consumers": varz.get("slow_consumers", 0),
            "cpu": varz.get("cpu"),
            "memory_bytes": varz.get("mem"),
            "cores": varz.get("cores"),
        }
        result["jetstream"] = {
            "memory_bytes": jsz.get("memory", 0),
            "storage_bytes": jsz.get("storage", 0),
            "streams": jsz.get("streams", 0),
            "consumers": jsz.get("consumers", 0),
            "messages": jsz.get("messages", 0),
            "bytes": jsz.get("bytes", 0),
            "api": jsz.get("api", {}),
        }
    except Exception as exc:
        result["error"] = f"{exc.__class__.__name__}: {exc}"
    return result


async def _gather_monitor_responses(client: httpx.AsyncClient, base: str) -> tuple[httpx.Response, httpx.Response]:
    # Kept separate for easy unit testing and so the monitoring port never leaks to browsers.
    import asyncio

    varz_response, jsz_response = await asyncio.gather(
        client.get(f"{base}/varz"),
        client.get(f"{base}/jsz"),
    )
    varz_response.raise_for_status()
    jsz_response.raise_for_status()
    return varz_response, jsz_response


def build_runtime_alerts(summary: dict[str, Any]) -> list[dict[str, Any]]:
    alerts: list[dict[str, Any]] = []

    def add(code: str, severity: str, component: str, title: str, detail: str, action: str = "") -> None:
        alerts.append({"code": code, "severity": severity, "component": component, "title": title, "detail": detail, "action": action})

    services = summary.get("services", {})
    missing = services.get("missing_core_services") or []
    if missing:
        add("services.missing", "critical", "services", "核心服务缺失", "没有检测到健康实例：" + "、".join(missing), "检查容器状态和服务日志")
    if services.get("stale_instance_count", 0):
        add("services.stale", "warning", "services", "存在过期服务实例", f"{services['stale_instance_count']} 个实例已超过心跳阈值", "检查主机、进程和数据库连接")

    tasks = summary.get("tasks", {})
    backlog = int(tasks.get("backlog") or 0)
    if backlog >= 5000:
        add("tasks.backlog.critical", "critical", "tasks", "任务严重积压", f"当前积压 {backlog} 个任务", "扩容对应 Worker，并检查 NATS 和数据库")
    elif backlog >= 500:
        add("tasks.backlog.warning", "warning", "tasks", "任务队列积压", f"当前积压 {backlog} 个任务", "检查处理吞吐和最慢任务通道")
    oldest = float(tasks.get("oldest_backlog_age_seconds") or 0)
    if oldest >= 3600:
        add("tasks.oldest", "critical", "tasks", "最老任务等待过久", f"最老任务已等待 {round(oldest / 60)} 分钟", "检查消费者、任务租约与重试队列")
    elif oldest >= 900:
        add("tasks.oldest", "warning", "tasks", "任务等待时间偏长", f"最老任务已等待 {round(oldest / 60)} 分钟", "检查 Worker 容量")
    if int(tasks.get("expired_lease_count") or 0):
        add("tasks.expired_leases", "critical", "tasks", "发现过期任务租约", f"{tasks['expired_lease_count']} 个运行任务租约已过期", "运行维护 Worker 或人工重试")
    success_rate = tasks.get("success_rate")
    if success_rate is not None and tasks.get("created_in_window", 0) >= 20 and success_rate < 90:
        add("tasks.failure_rate", "warning", "tasks", "任务成功率偏低", f"窗口内任务成功率 {success_rate:.1f}%", "查看失败任务与来源健康")

    notifications = summary.get("notifications", {})
    if int(notifications.get("dead_in_window") or 0):
        add("notifications.dead", "warning", "notifications", "通知存在死信", f"窗口内 {notifications['dead_in_window']} 条通知投递失败", "检查渠道凭证并重试死信")
    delivery_rate = notifications.get("delivery_success_rate")
    if delivery_rate is not None and notifications.get("sent_in_window", 0) + notifications.get("dead_in_window", 0) >= 10 and delivery_rate < 95:
        add("notifications.delivery", "warning", "notifications", "通知成功率下降", f"投递成功率 {delivery_rate:.1f}%", "检测通知渠道可用性")
    if int(notifications.get("delivery_over_60s") or 0):
        add("notifications.timeliness", "warning", "notifications", "通知曾延迟投递", f"窗口样本中 {notifications['delivery_over_60s']} 条通知等待超过 60 秒后才发出", "检查消费进程中断、恢复与渠道耗时；最终成功不代表及时")
    if float(notifications.get("oldest_pending_age_seconds") or 0) >= 900:
        add("notifications.delay", "warning", "notifications", "通知队列延迟", "最老待发送通知已超过 15 分钟", "检查 notifier 服务和渠道限流")

    sources = summary.get("sources", {})
    for row in sources.get("sources", []):
        status = row.get("status")
        if status == "blocked":
            add(f"source.{row['source']}.blocked", "critical", "sources", f"{row['source']} 已阻断", row.get("cooldown_reason") or row.get("last_error") or "来源拒绝访问", "人工确认后再进入半开探测")
        elif status == "cooldown":
            add(f"source.{row['source']}.cooldown", "warning", "sources", f"{row['source']} 正在冷却", row.get("cooldown_reason") or "自动熔断", "等待冷却结束或检查来源策略")
        elif status == "degraded":
            add(f"source.{row['source']}.degraded", "warning", "sources", f"{row['source']} 已降级", row.get("last_error") or "连续探测失败", "查看来源健康时间线")

    quality = summary.get("quality", {})
    if quality.get("high_risk_pending", 0):
        add("quality.high_risk", "warning", "quality", "存在高风险更新待复核", f"{quality['high_risk_pending']} 条高风险候选尚未处理", "进入质量与复核页面核对原始证据")
    if quality.get("oldest_pending_age_seconds", 0) > 86400:
        add("quality.review_age", "warning", "quality", "复核任务等待过久", f"最老复核已等待 {round(quality['oldest_pending_age_seconds']/3600)} 小时", "安排管理员处理或调整质量门禁阈值")
    if quality.get("artifact_failures_in_window", 0):
        add("quality.artifact_failed", "warning", "quality", "制品验证出现失败", f"监控窗口内失败 {quality['artifact_failures_in_window']} 次", "检查 URL、哈希、体积限制或 Windows 验证节点")

    database = summary.get("database", {})
    if not database.get("available"):
        add("database.unavailable", "critical", "database", "数据库不可用", database.get("error") or "连接检测失败", "检查 PostgreSQL 和连接池")
    else:
        cache_ratio = (database.get("statistics") or {}).get("cache_hit_ratio")
        if cache_ratio is not None and cache_ratio < 90:
            add("database.cache", "warning", "database", "数据库缓存命中率偏低", f"缓存命中率 {cache_ratio:.2f}%", "检查内存、索引和慢查询")
        if int(database.get("waiting_connections") or 0) >= 10:
            add("database.waiting", "warning", "database", "数据库等待连接偏多", f"{database['waiting_connections']} 个连接正在等待", "检查锁等待和慢查询")

    messaging = summary.get("messaging", {})
    if not messaging.get("available"):
        add("nats.unavailable", "critical", "messaging", "NATS 监控不可用", messaging.get("error") or "无法读取监控端点", "检查 NATS 服务和内部监控地址")
    elif int((messaging.get("server") or {}).get("slow_consumers") or 0):
        add("nats.slow_consumers", "warning", "messaging", "NATS 存在慢消费者", f"慢消费者数：{messaging['server']['slow_consumers']}", "检查 Worker 处理速度与 MaxAckPending")

    severity_order = {"critical": 0, "warning": 1, "info": 2}
    return sorted(alerts, key=lambda item: (severity_order.get(item["severity"], 9), item["component"], item["code"]))


def derive_overall_status(alerts: list[dict[str, Any]]) -> str:
    severities = {alert.get("severity") for alert in alerts}
    if "critical" in severities:
        return "critical"
    if "warning" in severities:
        return "degraded"
    return "healthy"


def bucket_runtime_timeline(
    *,
    now: datetime,
    hours: int,
    bucket_minutes: int,
    tasks: list[TaskRecord],
    notifications: list[NotificationOutbox],
    probes: list[SourceHealthSample],
) -> list[dict[str, Any]]:
    now = ensure_utc(now) or utcnow()
    bucket_seconds = bucket_minutes * 60
    end_epoch = int(now.timestamp())
    end_epoch -= end_epoch % bucket_seconds
    start_epoch = end_epoch - hours * 3600
    buckets: dict[int, dict[str, Any]] = {}
    for epoch in range(start_epoch, end_epoch + 1, bucket_seconds):
        buckets[epoch] = {
            "timestamp": datetime.fromtimestamp(epoch, timezone.utc),
            "tasks_created": 0,
            "tasks_succeeded": 0,
            "tasks_failed": 0,
            "notifications_sent": 0,
            "notifications_dead": 0,
            "source_probes_ok": 0,
            "source_probes_failed": 0,
        }

    def locate(value: datetime | None) -> dict[str, Any] | None:
        value = ensure_utc(value)
        if value is None:
            return None
        epoch = int(value.timestamp())
        bucket = epoch - epoch % bucket_seconds
        return buckets.get(bucket)

    for row in tasks:
        created_bucket = locate(row.created_at)
        if created_bucket:
            created_bucket["tasks_created"] += 1
        finished_bucket = locate(row.finished_at)
        if finished_bucket and row.status == TaskStatus.SUCCEEDED:
            finished_bucket["tasks_succeeded"] += 1
        elif finished_bucket and row.status == TaskStatus.FAILED:
            finished_bucket["tasks_failed"] += 1
    for row in notifications:
        sent_bucket = locate(row.sent_at or row.created_at)
        if sent_bucket and row.status == NotificationStatus.SENT:
            sent_bucket["notifications_sent"] += 1
        elif sent_bucket and row.status == NotificationStatus.DEAD:
            sent_bucket["notifications_dead"] += 1
    for row in probes:
        probe_bucket = locate(row.created_at)
        if probe_bucket:
            probe_bucket["source_probes_ok" if row.success else "source_probes_failed"] += 1
    return list(buckets.values())
