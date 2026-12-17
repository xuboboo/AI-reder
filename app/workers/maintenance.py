from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from sqlalchemy import String, cast, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.source_patterns import APPID_RE
from app.config import get_settings
from app.db import SessionLocal, init_db
from app.models import ApiRequestLog, ArtifactVerification, CrawlStatus, DiscoveryEvent, EventType, CrawlRun, TencentVersionObservation, VersionChangeCandidate, CrawlStatus, ImportBatch, ImportStatus, LoginAttempt, MonitoringCheck, NotificationOutbox, ReviewStatus, SearchRequest, ServiceHeartbeat, SourceExclusion, SourceHealthEvent, SourceHealthSample, SourceState, StoreListing, TaskRecord, TaskStatus, UpdateReviewCase
from app.models import Workspace
from app.services.api_log_cleanup import prune_api_logs
from app.services.process_identity import _lease_owner_alive
from app.services.heartbeat import heartbeat_context
from app.services.process_lock import ProcessLock
from app.services.url_safety import PublicNetworkTransport
from app.timeutil import ensure_utc, utcnow

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger(__name__)


BACKUP_DIR = Path(os.getenv("RADAR_BACKUP_DIR", "E:\\backup\\radar"))
BACKUP_STALE_HOURS = 36


async def check_backup_freshness() -> int:
    """Alert when the newest nightly pg_dump archive is missing or stale.

    The E:\\ backup job runs independently of this service (Windows scheduled
    task). Freshness is judged by the newest radar_*.dump file, so a missing
    task, crashed run, or changed password all surface here. Cooldown via
    channel_key prevents one noisy alert per minute.
    """
    settings = get_settings()
    now = utcnow()
    files = sorted(BACKUP_DIR.glob("radar_*.dump"), key=lambda p: p.stat().st_mtime, reverse=True)
    if files:
        latest_mtime = files[0].stat().st_mtime
        age_hours = (now.timestamp() - latest_mtime) / 3600.0
        if age_hours <= BACKUP_STALE_HOURS:
            return 0
        latest = files[0].name
    else:
        age_hours = None
        latest = "无备份"
    payload = {
        "event_type": "backup_stale",
        "name": "数据库备份",
        "detected_at": now.isoformat(),
        "message": (
            f"数据库备份已超过 {BACKUP_STALE_HOURS} 小时未更新（最新: {latest}"
            + (f"，年龄: {age_hours:.1f} 小时" if age_hours is not None else "，无法读取年龄")
            + f"）。请检查 E:\\backup\\radar 与计划任务 RadarDB_DailyBackup"
        ),
        "dashboard_url": (settings.dashboard_base_url or "").rstrip("/") + "/#settings",
    }
    created = 0
    for channel_type in settings.enabled_notification_channels():
        key = f"backup:stale:env:{channel_type}"
        existing = await session_scalar_or_none(key)
        if existing:
            continue
        async with SessionLocal() as session:
            session.add(
                NotificationOutbox(
                    event_id=None,
                    workspace_id=None,
                    channel_id=None,
                    channel_key=key,
                    channel=channel_type,
                    payload_json=payload,
                )
            )
            await session.commit()
            created += 1
    # 系统内配置的飞书/Telegram/ntfy/Webhook 渠道同样收到该告警。
    from app.models import NotificationChannel
    async with SessionLocal() as session:
        db_channels = list(
            (await session.scalars(
                select(NotificationChannel).where(NotificationChannel.is_enabled.is_(True))
            )).all()
        )
        for channel in db_channels:
            key = f"backup:stale:db:{channel.id}"
            existing = await session.scalar(
                select(NotificationOutbox.id).where(
                    NotificationOutbox.channel_key == key,
                    NotificationOutbox.status.in_(["pending", "retry", "sending"]),
                )
            )
            if existing:
                continue
            session.add(
                NotificationOutbox(
                    event_id=None,
                    workspace_id=channel.workspace_id,
                    channel_id=channel.id,
                    channel_key=key,
                    channel=channel.channel_type.value,
                    payload_json=payload,
                )
            )
            created += 1
        await session.commit()
    return created


async def prune_version_observations() -> int:
    """审计 V3（2026-10-10）：版本观测表保留策略——删除超过
    version_observation_retention_days（默认 90 天）的观测行。增速约
    1,500 条/天（≈45k/月），不清理会无限膨胀。随每日维护循环执行。"""
    settings = get_settings()
    retention = max(7, settings.version_observation_retention_days)
    cutoff = utcnow() - timedelta(days=retention)
    async with SessionLocal() as session:
        result = await session.execute(
            delete(TencentVersionObservation).where(
                TencentVersionObservation.observed_at < cutoff
            )
        )
        await session.commit()
        return result.rowcount or 0

# ============================================================ 播报质量日报
async def _compute_quality_stats(session: AsyncSession, start: datetime, end: datetime) -> dict:
    """近窗口播报质量指标（审计整改后续，2026-10-10）。

    指标口径（全部基于 discovery_events + store_listings）：
    - announced            窗口内 STORE_FIRST_SEEN 播报数
    - dead_at_announce     播报当时详情页已两轮确认 404 的条数（质量核心指标）
    - dead_now             其中当前仍为死链的条数（存活口径）
    - duplicate_extra      同源同 normalized_name 同窗播报 >1 次的多余条数
    - latency_median_h/p95_h/max_h  行出生 → 播报 的时延分布
    - version_events       同窗 STORE_VERSION_CHANGED 数
    - crawls               同窗各源轮次 ok/partial/failed 与 item 错误合计
    - conflict/pending     shadow 候选现状快照
    - silenced             D1 死链静默归档数（raw_metadata.first_seen_dead_silenced_at 落在窗口）
    """
    stats: dict = {
        "announced": 0,
        "dead_at_announce": 0,
        "dead_now": 0,
        "duplicate_extra": 0,
        "latency_median_h": None,
        "latency_max_h": None,
        "version_events": 0,
        "crawls_ok": 0,
        "crawls_partial": 0,
        "crawls_failed": 0,
        "crawl_item_errors": 0,
        "conflict": 0,
        "pending": 0,
        "silenced": 0,
    }

    rows = (
        await session.execute(
            select(
                DiscoveryEvent.created_at,
                StoreListing.source,
                StoreListing.normalized_name,
                StoreListing.first_seen_at,
                StoreListing.detail_url,
                StoreListing.raw_metadata,
            )
            .join(StoreListing, StoreListing.id == DiscoveryEvent.listing_id)
            .where(
                DiscoveryEvent.event_type == EventType.STORE_FIRST_SEEN,
                DiscoveryEvent.created_at >= start,
                DiscoveryEvent.created_at < end,
            )
        )
    ).all()
    stats["announced"] = len(rows)

    dup_groups: dict = {}
    latencies: list = []
    for created_at, source, normalized_name, first_seen_at, detail_url, raw in rows:
        raw = raw or {}
        dead_marked = raw.get("tencent_dead_detail") is not None
        if dead_marked and not detail_url:
            stats["dead_now"] += 1
        if dead_marked:
            try:
                if ensure_utc(datetime.fromisoformat(str(raw["tencent_dead_detail"]))) <= ensure_utc(created_at):
                    stats["dead_at_announce"] += 1
            except (TypeError, ValueError):
                pass
        key = (source, (normalized_name or "").strip().lower())
        dup_groups.setdefault(key, 0)
        dup_groups[key] += 1
        if first_seen_at is not None:
            latencies.append((ensure_utc(created_at) - ensure_utc(first_seen_at)).total_seconds() / 3600.0)

    stats["duplicate_extra"] = sum(n - 1 for n in dup_groups.values() if n > 1)
    if latencies:
        latencies.sort()
        mid = latencies[len(latencies) // 2] if len(latencies) % 2 else (
            latencies[len(latencies) // 2 - 1] + latencies[len(latencies) // 2]
        ) / 2
        stats["latency_median_h"] = round(mid, 1)
        stats["latency_max_h"] = round(latencies[-1], 1)

    stats["version_events"] = await session.scalar(
        select(func.count())
        .select_from(DiscoveryEvent)
        .where(
            DiscoveryEvent.event_type == EventType.STORE_VERSION_CHANGED,
            DiscoveryEvent.created_at >= start,
            DiscoveryEvent.created_at < end,
        )
    ) or 0

    runs = (
        await session.execute(
            select(CrawlRun.status, func.count(), func.coalesce(func.sum(CrawlRun.error_count), 0))
            .where(CrawlRun.started_at >= start, CrawlRun.started_at < end)
            .group_by(CrawlRun.status)
        )
    ).all()
    for status, count, errors in runs:
        name = status.name if hasattr(status, "name") else str(status)
        if name == "SUCCEEDED":
            stats["crawls_ok"] += count
        elif name == "PARTIAL":
            stats["crawls_partial"] += count
        elif name == "FAILED":
            stats["crawls_failed"] += count
        stats["crawl_item_errors"] += int(errors or 0)

    for status_name, key in (("conflict", "conflict"), ("pending", "pending")):
        stats[key] = await session.scalar(
            select(func.count()).select_from(VersionChangeCandidate).where(
                VersionChangeCandidate.status == status_name
            )
        ) or 0

    # 累计口径（跨库可移植：JSON 转文本匹配键名），日增量由两次日报相减可推。
    stats["silenced"] = await session.scalar(
        select(func.count()).select_from(StoreListing).where(
            cast(StoreListing.raw_metadata, String).like('%"first_seen_dead_silenced_at"%'),
        )
    ) or 0
    return stats


async def daily_quality_report() -> int:
    """播报质量日报（审计整改后续，2026-10-10）：近 24 小时四项核心指标经现有
    渠道每日推送一条，channel_key 按天去重。quality_report_enabled=false 关闭。"""
    settings = get_settings()
    if not settings.quality_report_enabled:
        return 0
    end = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    start = end - timedelta(days=1)
    async with SessionLocal() as session:
        stats = await _compute_quality_stats(session, start, end)
    rate = round(stats["dead_at_announce"] * 100 / stats["announced"]) if stats["announced"] else 0
    flag = "⚠️" if rate >= 20 else "✅"
    lines = [
        "【播报质量日报】近 24 小时（按 UTC 日切）",
        f"新软件播报 {stats['announced']} 条 | 播报时已失效 {stats['dead_at_announce']} 条（{flag} 死链率 {rate}%）",
        f"重复播报 {stats['duplicate_extra']} 条 | 版本更新 {stats['version_events']} 条",
        f"发现时延 中位 {stats['latency_median_h']}h / 最大 {stats['latency_max_h']}h",
        f"shadow 候选 pending {stats['pending']} / conflict {stats['conflict']} | 死链静默归档 {stats['silenced']} 条",
        f"采集：成功 {stats['crawls_ok']} / 部分 {stats['crawls_partial']} / 失败 {stats['crawls_failed']}，item 错误 {stats['crawl_item_errors']}",
        (settings.dashboard_base_url or "").rstrip("/") + "/#events",
    ]
    payload = {
        "event_type": "quality_daily",
        "name": "播报质量日报",
        "detected_at": utcnow().isoformat(),
        "message": chr(10).join(lines),
        "dashboard_url": (settings.dashboard_base_url or "").rstrip("/") + "/#events",
    }
    day_key = "quality:daily:" + utcnow().strftime("%Y%m%d")
    created = 0
    for channel_type in settings.enabled_notification_channels():
        key = day_key + ":env:" + channel_type
        if await session_scalar_or_none(key):
            continue
        async with SessionLocal() as session:
            session.add(
                NotificationOutbox(
                    event_id=None, workspace_id=None, channel_id=None,
                    channel_key=key, channel=channel_type, payload_json=payload,
                )
            )
            await session.commit()
            created += 1
    from app.models import NotificationChannel
    async with SessionLocal() as session:
        db_channels = list(
            (await session.scalars(
                select(NotificationChannel).where(NotificationChannel.is_enabled.is_(True))
            )).all()
        )
        for channel in db_channels:
            key = day_key + ":db:" + channel.id
            if await session_scalar_or_none(key):
                continue
            session.add(
                NotificationOutbox(
                    event_id=None, workspace_id=channel.workspace_id, channel_id=channel.id,
                    channel_key=key, channel=channel.channel_type.value, payload_json=payload,
                )
            )
            created += 1
        await session.commit()
    if created:
        logger.info("quality daily report dispatched to %d channel(s): %s", created, lines[1:3])
    return created


async def alert_dead_letters() -> int:
    """审计 D14（2026-10-09）：通知死信告警——outbox 出现 status=DEAD 时经
    现有渠道告警，channel_key 按天去重（同一天只告一次）。"""
    settings = get_settings()
    async with SessionLocal() as session:
        dead_count = await session.scalar(
            select(func.count()).select_from(NotificationOutbox).where(
                NotificationOutbox.status == "DEAD",
                NotificationOutbox.created_at >= utcnow() - timedelta(days=1),
            )
        )
        if not dead_count:
            return 0
        day_key = "outbox:dead:" + utcnow().strftime("%Y%m%d")
        payload = {
            "event_type": "outbox_dead",
            "name": "通知死信",
            "detected_at": utcnow().isoformat(),
            "message": (
                f"过去 24 小时内有 {dead_count} 条通知进入死信状态（连续重试后放弃）。"
                f"请到管理后台发送历史排查渠道配置。"
            ),
            "dashboard_url": (settings.dashboard_base_url or "").rstrip("/") + "/#settings",
        }
        created = 0
        for channel_type in settings.enabled_notification_channels():
            key = day_key + ":env:" + channel_type
            if await session_scalar_or_none(key):
                continue
            session.add(
                NotificationOutbox(
                    event_id=None,
                    workspace_id=None,
                    channel_id=None,
                    channel_key=key,
                    channel=channel_type,
                    payload_json=payload,
                )
            )
            created += 1
        from app.models import NotificationChannel
        db_channels = list(
            (await session.scalars(
                select(NotificationChannel).where(NotificationChannel.is_enabled.is_(True))
            )).all()
        )
        for channel in db_channels:
            key = day_key + ":db:" + channel.id
            if await session_scalar_or_none(key):
                continue
            session.add(
                NotificationOutbox(
                    event_id=None,
                    workspace_id=channel.workspace_id,
                    channel_id=channel.id,
                    channel_key=key,
                    channel=channel.channel_type.value,
                    payload_json=payload,
                )
            )
            created += 1
        await session.commit()
        if created:
            logger.warning("outbox dead-letter alert dispatched to %d channel(s) (dead=%d)", created, dead_count)
        return created

async def session_scalar_or_none(key: str):
    """按 key 判断告警是否已存在。审计 D24 热修（2026-10-10）：过滤条件
    必须包含 sent——原实现只查 pending/retry/sending，行一旦被 notifier
    置为 sent，去重即失效，按分钟循环的告警会无限重发（今日质量日报
    以此方式向飞书重发 527 条）。DEAD 不拦：投递失败的同日告警允许重试。"""
    async with SessionLocal() as session:
        row = await session.scalar(
            select(NotificationOutbox.id).where(
                NotificationOutbox.channel_key == key,
                NotificationOutbox.status.in_(["pending", "retry", "sending", "sent"]),
            )
        )
        return row is not None


async def recover_stale_tasks() -> int:
    settings = get_settings()
    now = utcnow()
    dispatched_before = now - timedelta(seconds=settings.task_dispatch_timeout_seconds)
    # RUNNING without lease_expires_at can never trip the old "lease < now" predicate and
    # permanently inflates "oldest backlog" alerts after worker crashes or scripted runs.
    running_orphan_before = now - timedelta(seconds=max(settings.task_lease_seconds * 2, 600))
    statement = (
        select(TaskRecord)
        .where(
            or_(
                (TaskRecord.status == TaskStatus.DISPATCHED) & (TaskRecord.dispatched_at < dispatched_before),
                (TaskRecord.status == TaskStatus.RUNNING) & (TaskRecord.lease_expires_at.is_not(None)) & (TaskRecord.lease_expires_at < now),
                (TaskRecord.status == TaskStatus.RUNNING)
                & (TaskRecord.lease_expires_at.is_(None))
                & (
                    ((TaskRecord.started_at.is_not(None)) & (TaskRecord.started_at < running_orphan_before))
                    | ((TaskRecord.started_at.is_(None)) & (TaskRecord.created_at < running_orphan_before))
                ),
            )
        )
        .order_by(TaskRecord.created_at)
        .limit(settings.maintenance_batch_size)
        .with_for_update(skip_locked=True)
    )
    async with SessionLocal() as session:
        rows = list((await session.scalars(statement)).all())
        for task in rows:
            if task.attempt_count >= task.max_attempts:
                task.status = TaskStatus.FAILED
                task.finished_at = now
                task.last_error = task.last_error or "任务租约过期且已达到最大重试次数"
            else:
                task.status = TaskStatus.RETRY
                task.not_before = now
                task.last_error = task.last_error or "任务投递或执行租约过期，已由维护进程恢复"
            task.lease_owner = None
            task.lease_expires_at = None
            task.dispatched_at = None
        await session.commit()
        return len(rows)


async def recover_stale_monitor_checks() -> int:
    """Close MonitoringCheck rows stuck in RUNNING after a worker crash.

    process_monitor_task 先以 RUNNING 提交 check，只有终态路径写
    SUCCEEDED/FAILED；硬杀/OOM/事件循环取消会让行永久 RUNNING——条目历史 UI
    永远显示未完成检查。与 recover_stale_tasks 同哲学：超过两倍 item lease
    的年龄即定性（活检查被 monitor_item_lease_seconds 硬界住，到期后任务本
    就会被重派，不可能是活检查）。
    """
    settings = get_settings()
    now = utcnow()
    orphan_before = now - timedelta(seconds=max(settings.monitor_item_lease_seconds * 2, 600))
    statement = (
        select(MonitoringCheck)
        .where(
            MonitoringCheck.status == TaskStatus.RUNNING,
            MonitoringCheck.created_at < orphan_before,
        )
        .order_by(MonitoringCheck.created_at)
        .limit(settings.maintenance_batch_size)
        .with_for_update(skip_locked=True)
    )
    async with SessionLocal() as session:
        rows = list((await session.scalars(statement)).all())
        for check in rows:
            check.status = TaskStatus.FAILED
            check.error = check.error or "检查执行中断（进程崩溃或重启），由维护进程收敛"
            check.finished_at = now
        await session.commit()
        return len(rows)


async def recover_source_leases() -> int:
    """Reclaim expired collector leases and close orphaned RUNNING crawl runs.

    Killing the collector scheduler mid-run leaves SourceState.lease_* set and a
    CrawlRun stuck in RUNNING; the next scheduled run then skips for up to the
    full lease window. Compare timestamps in Python (ensure_utc) because SQLite
    may hand back naive datetimes.
    """
    settings = get_settings()
    now = utcnow()
    # Runs older than the lease length plus grace are definitively orphaned.
    # The lease covers a full crawl (list + detail poll + upsert can take
    # 1.5-2h), so a live crawl must never be reclaimed mid-run.
    orphan_before = now - timedelta(minutes=settings.collector_lease_minutes + 10)
    reclaimed_sources: set[str] = set()
    recovered = 0
    async with SessionLocal() as session:
        states = list((await session.scalars(select(SourceState))).all())
        for state in states:
            lease_expires = ensure_utc(state.lease_expires_at) if state.lease_expires_at else None
            if lease_expires and lease_expires < now:
                state.lease_owner = None
                state.lease_expires_at = None
                reclaimed_sources.add(state.source)
                recovered += 1
            elif (
                lease_expires
                and state.lease_owner
                and _lease_owner_alive(state.lease_owner) is False
            ):
                # The owner process is *verifiably* dead (hard kill / restart):
                # reclaim now instead of stalling the scheduled run chain until
                # the natural expiry (2026-09-03 incident: a 02:17 orphan lease
                # blocked every full run until 04:47). 三态: 探测失败（None，
                # 受保护进程 / GetProcessTimes 失败 / /proc 不可读）不构成
                # 死亡证据——曾经的布尔判定把探测失败当死亡，抢走活 owner 的
                # 150min 租约并把仍 RUNNING 的 CrawlRun 判孤儿 → 双爬。
                # Remote-host owners keep waiting for expiry.
                state.lease_owner = None
                state.lease_expires_at = None
                reclaimed_sources.add(state.source)
                recovered += 1
        runs = list((await session.scalars(select(CrawlRun).where(CrawlRun.status == CrawlStatus.RUNNING))).all())
        for run in runs:
            # A source whose lease was reclaimed above has no live owner and
            # its outstanding RUNNING rows are orphans by definition (a live
            # crawl holds a live owner). Run-based age remains as a backstop
            # for ambiguous cases.
            if run.source in reclaimed_sources:
                run.status = CrawlStatus.FAILED
                run.finished_at = now
                run.message = "orphaned run reclaimed by maintenance worker"
                recovered += 1
                continue
            # The run's OWN owner may be verifiably dead even though the
            # source lease has since been taken over by a live process (the
            # 2026-09-26 restart: the killed scheduler's RUNNING row waited
            # out the full 160-min backstop because its source lease had a
            # new, live holder). The crawl died with its process — reclaim
            # immediately instead of letting the row masquerade as progress.
            run_owner = (run.metadata_json or {}).get("lease_owner")
            if run_owner and _lease_owner_alive(str(run_owner)) is False:
                run.status = CrawlStatus.FAILED
                run.finished_at = now
                run.message = "orphaned run reclaimed by maintenance worker"
                recovered += 1
                continue
            started = ensure_utc(run.started_at) if run.started_at else None
            if started and started < orphan_before:
                run.status = CrawlStatus.FAILED
                run.finished_at = now
                run.message = "orphaned run reclaimed by maintenance worker"
                recovered += 1
        if recovered:
            await session.commit()
    return recovered


async def cleanup_history() -> dict[str, int]:
    settings = get_settings()
    now = utcnow()
    task_before = now - timedelta(days=settings.task_retention_days)
    search_before = now - timedelta(days=settings.search_retention_days)
    import_before = now - timedelta(days=settings.import_file_retention_days)
    heartbeat_before = now - timedelta(days=settings.service_heartbeat_retention_days)
    source_sample_before = now - timedelta(days=settings.source_health_sample_retention_days)
    source_event_before = now - timedelta(days=settings.source_health_event_retention_days)
    artifact_before = now - timedelta(days=settings.artifact_retention_days)
    api_log_before = now - timedelta(days=max(1, settings.open_api_log_retention_days))
    cleaned_files = 0
    async with SessionLocal() as session:
        batches = list(
            (
                await session.scalars(
                    select(ImportBatch)
                    .where(
                        ImportBatch.finished_at.is_not(None),
                        ImportBatch.finished_at < import_before,
                        ImportBatch.status.in_([ImportStatus.SUCCEEDED, ImportStatus.PARTIAL, ImportStatus.FAILED]),
                    )
                    .limit(settings.maintenance_batch_size)
                )
            ).all()
        )
        for batch in batches:
            path = Path(batch.storage_path)
            if path.exists():
                path.unlink(missing_ok=True)
                cleaned_files += 1
            options = dict(batch.options_json or {})
            if not options.get("source_file_deleted_at"):
                options["source_file_deleted_at"] = now.isoformat()
                batch.options_json = options

        artifacts = list((await session.scalars(select(ArtifactVerification).where(ArtifactVerification.finished_at.is_not(None), ArtifactVerification.finished_at < artifact_before).limit(settings.maintenance_batch_size))).all())
        artifact_files = 0
        for artifact in artifacts:
            metadata = dict(artifact.metadata_json or {})
            storage_path = metadata.get("storage_path")
            if storage_path:
                path = Path(str(storage_path))
                if path.exists():
                    path.unlink(missing_ok=True)
                    artifact_files += 1
                try:
                    path.parent.rmdir()
                except OSError:
                    pass
                metadata["file_deleted_at"] = now.isoformat()
                metadata.pop("storage_path", None)
                artifact.metadata_json = metadata

        expired_reviews = await session.execute(
            UpdateReviewCase.__table__.update()
            .where(UpdateReviewCase.status == ReviewStatus.PENDING, UpdateReviewCase.expires_at.is_not(None), UpdateReviewCase.expires_at < now)
            .values(status=ReviewStatus.EXPIRED, decided_at=now, resolution_note="超过复核有效期，自动过期")
        )

        search_result = await session.execute(
            delete(SearchRequest).where(
                SearchRequest.created_at < search_before,
                SearchRequest.status.in_([TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.CANCELED]),
            )
        )
        task_result = await session.execute(
            delete(TaskRecord).where(
                TaskRecord.created_at < task_before,
                TaskRecord.status.in_([TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.CANCELED]),
            )
        )
        # Long retention kept forensic noise: every worker restart left a dead row and
        # "stale instance" alerts stayed red for days. Prune anything past the live cutoff
        # plus a short grace, while still sweeping ancient rows via retention.
        # Deliberately decoupled from runtime_monitoring's stale window
        # (service_heartbeat_stale_seconds = 45s): that window only classifies
        # heartbeats stale/healthy for alerting, this one decides row deletion.
        # The old max(3x stale, 180s)=3min threshold deleted live processes whose
        # heartbeat writes stalled behind a congested DB, flipping prometheus
        # absent checks into false "service down" alerts until re-registration;
        # 900s (~20x the stale window, ~60 missed heartbeat periods) tolerates a
        # stall without ever hiding a genuinely dead process for long.
        heartbeat_stale_before = now - timedelta(seconds=settings.service_heartbeat_delete_after_seconds)
        # Tombstone instead of delete: a dead (or restart-replaced) process's
        # row keeps its start/stop window queryable for outage forensics — the
        # 2026-09-24 scheduler outage was invisible because the v11 hard
        # DELETE erased every row within 900s of its last heartbeat. Live-view
        # queries filter exited_at IS NULL, so tombstoned rows never surface
        # as stale instances or alert pollution; the 7d retention sweep below
        # still hard-deletes ancient rows. The 900s threshold itself remains
        # the "tolerate a congested-DB write stall" guard it was in v11.
        heartbeat_result = await session.execute(
            update(ServiceHeartbeat)
            .where(
                # Tombstone only rows still inside the retention window; rows
                # past the 7d horizon go straight to the hard delete below, so
                # the tombstone count means "rows entering the tombstone state
                # this pass" instead of double-counting the retention sweep.
                ServiceHeartbeat.last_seen_at >= heartbeat_before,
                ServiceHeartbeat.last_seen_at < heartbeat_stale_before,
                ServiceHeartbeat.exited_at.is_(None),
            )
            .values(exited_at=now)
        )
        heartbeat_retention_result = await session.execute(
            delete(ServiceHeartbeat).where(ServiceHeartbeat.last_seen_at < heartbeat_before)
        )
        source_sample_result = await session.execute(
            delete(SourceHealthSample).where(SourceHealthSample.created_at < source_sample_before)
        )
        source_event_result = await session.execute(
            delete(SourceHealthEvent).where(SourceHealthEvent.created_at < source_event_before)
        )
        login_attempt_result = await session.execute(
            delete(LoginAttempt).where(LoginAttempt.created_at < source_sample_before)
        )
        # 开放 API 访问日志（管控面板数据源）：按 open_api_log_retention_days 保留。
        # Each scope is bounded; the next scheduled pass continues any backlog.
        api_logs_deleted = await prune_api_logs(session, api_log_before, anonymous_only=True)
        for workspace in (await session.scalars(select(Workspace))).all():
            retention = workspace.api_log_retention_days or max(1, settings.open_api_log_retention_days)
            api_logs_deleted += await prune_api_logs(
                session, now - timedelta(days=retention), workspace_id=workspace.id)
            workspace.api_log_last_cleanup_at = now
        await session.commit()
        return {
            "import_files": cleaned_files,
            "artifact_files": artifact_files,
            "expired_reviews": int(expired_reviews.rowcount or 0),
            "search_requests": int(search_result.rowcount or 0),
            "tasks": int(task_result.rowcount or 0),
            "service_heartbeats": int(heartbeat_result.rowcount or 0),
            "service_heartbeats_deleted": int(heartbeat_retention_result.rowcount or 0),
            "source_health_samples": int(source_sample_result.rowcount or 0),
            "source_health_events": int(source_event_result.rowcount or 0),
            "login_attempts": int(login_attempt_result.rowcount or 0),
            "api_request_logs": api_logs_deleted,
        }


async def verify_source_detail_links() -> int:
    """NULL out store detail URLs that resolve to a 404 page.

    baoku.360.cn serves a 200 redirect to 404.html for delisted software, so a
    well-formed appid can still be a dead link. Probe listings touched within
    the window once per interval and clear the dead ones.
    """
    settings = get_settings()
    now = utcnow()
    window = now - timedelta(days=settings.source_link_verify_window_days)
    async with SessionLocal() as session:
        rows = list(
            (
                await session.execute(
                    select(StoreListing.id, StoreListing.detail_url).where(
                        StoreListing.source == "qihoo360",
                        StoreListing.detail_url.is_not(None),
                        StoreListing.detail_url != "",
                        StoreListing.last_seen_at >= window,
                    )
                )
            ).all()
        )
    if not rows:
        return 0

    sem = asyncio.Semaphore(settings.source_link_verify_concurrency)
    suspects: list[tuple[str, str]] = []
    dead: list[str] = []
    client = httpx.AsyncClient(
        timeout=settings.source_link_verify_timeout_seconds,
        transport=PublicNetworkTransport(allow_private_networks=settings.allow_private_source_urls),
        trust_env=False,
        follow_redirects=True,
        headers={"User-Agent": settings.user_agent},
        limits=httpx.Limits(
            max_connections=settings.source_link_verify_concurrency,
            max_keepalive_connections=settings.source_link_verify_concurrency,
        ),
    )

    async def probe(url: str) -> bool | None:
        """True=confirmed dead, False=alive, None=inconclusive network error."""
        try:
            response = await client.get(url)
        except Exception:
            # Network failures (timeout, DNS, reset) are NOT evidence the
            # link is dead — clearing on those would mass-kill healthy links
            # during a source outage. Skip and re-probe next round.
            return None
        final = str(response.url)
        if response.status_code == 404 or "404.html" in final or "404.htm" in final:
            return True
        return False

    async def check(rid: str, url: str) -> None:
        async with sem:
            if await probe(url) is True:
                suspects.append((rid, url))

    try:
        await asyncio.gather(*(check(rid, url) for rid, url in rows))
        # A single 404 read must not null a link: mobile/CDN shells and
        # anti-crawl throttling intermittently redirect live pages to
        # 404.html. The 2026-12-16 sweep cleared 6355 links in one pass and
        # hundreds of them were verified live again the very next day. Confirm
        # every suspect with a delayed second probe and clear only if BOTH
        # reads say dead. One retry cannot hide a sustained outage of the
        # store, and a still-running maintenance worker simply waits a little.
        if suspects:
            delay = float(settings.source_link_verify_confirm_delay_seconds)
            if delay > 0:
                await asyncio.sleep(delay)
            confirm_sem = asyncio.Semaphore(max(1, min(2, settings.source_link_verify_concurrency)))

            async def confirm(rid: str, url: str) -> None:
                async with confirm_sem:
                    if await probe(url) is True:
                        dead.append(rid)

            await asyncio.gather(*(confirm(rid, url) for rid, url in suspects))
    finally:
        await client.aclose()
    if dead:
        async with SessionLocal() as session:
            await session.execute(update(StoreListing).where(StoreListing.id.in_(dead)).values(detail_url=None))
            await session.commit()
        logger.info(
            "source link verify cleared %d dead detail urls (checked %d, suspects %d)",
            len(dead), len(rows), len(suspects),
        )
    return len(dead)


async def recover_dead_detail_links() -> int:
    """Re-probe listings whose detail URL was cleared as dead and restore it
    when the store page comes back (delisted software can be re-listed).

    Walks a bounded batch of the oldest-touched listings per interval so the
    dead pool is re-checked over several rounds instead of one burst against
    the source site. Per-source candidate URL builders: the runner nulls
    detail_url on content-verified dead links (qihoo360 soft-404 shells,
    tencent 200+<title>404</title> shells), and the store-side list payloads
    must not resurrect them — only a live probe here can.
    """
    settings = get_settings()
    now = utcnow()
    window = now - timedelta(days=settings.source_link_verify_window_days)
    rows: list[tuple[str, str, str]] = []  # (listing_id, source, store_item_id)
    async with SessionLocal() as session:
        for source in ("qihoo360", "tencent"):
            # Excluded sids are catalog-remove decisions (placeholders,
            # ranking-only entries): the bounded recovery batch must not burn
            # its probes re-offering them — with ~9.8k excluded URL-less rows
            # on qihoo360 they would squat at the oldest-touched head of the
            # pool for weeks and starve real products out of the batch.
            excluded_ids = {
                row[0]
                for row in (
                    await session.execute(
                        select(SourceExclusion.store_item_id).where(
                            SourceExclusion.source == source
                        )
                    )
                ).all()
            }
            stmt = (
                select(StoreListing.id, StoreListing.source, StoreListing.store_item_id)
                .where(
                    StoreListing.source == source,
                    or_(StoreListing.detail_url.is_(None), StoreListing.detail_url == ""),
                    StoreListing.last_seen_at >= window,
                )
                .order_by(StoreListing.last_seen_at.asc())
                .limit(settings.source_link_recover_batch)
            )
            if excluded_ids:
                stmt = stmt.where(StoreListing.store_item_id.not_in(excluded_ids))
            rows.extend((await session.execute(stmt)).all())
    # Placeholder sids (short featured-slot ids) never had a public detail
    # page and have no candidate URL to probe; only well-formed ids do.
    candidates: list[tuple[str, str, str, str]] = []  # (listing_id, source, sid, url)
    for rid, source, sid in rows:
        url = _recover_candidate_url(source, sid)
        if url is not None:
            candidates.append((rid, source, sid, url))
    if not candidates:
        return 0

    sem = asyncio.Semaphore(settings.source_link_verify_concurrency)
    restored: list[tuple[str, str]] = []
    client = httpx.AsyncClient(
        timeout=settings.source_link_verify_timeout_seconds,
        transport=PublicNetworkTransport(allow_private_networks=settings.allow_private_source_urls),
        trust_env=False,
        follow_redirects=True,
        headers={"User-Agent": settings.user_agent},
        limits=httpx.Limits(
            max_connections=settings.source_link_verify_concurrency,
            max_keepalive_connections=settings.source_link_verify_concurrency,
        ),
    )

    async def check(rid: str, source: str, sid: str, url: str) -> None:
        async with sem:
            try:
                response = await client.get(url)
                if source == "qihoo360":
                    # /xtgj/{sid}.html is the live mainList detail route; the
                    # legacy /soft/show/appid/ form was retired upstream and
                    # 302s to 404.html for most products, which would never
                    # "recover" anything.
                    final = str(response.url)
                    alive = (
                        response.status_code == 200
                        and "404.html" not in final
                        and "404.htm" not in final
                    )
                else:
                    # pc.qq.com answers dead ids with HTTP 200 + a tiny error
                    # shell; only a page that no longer renders that shell is
                    # genuinely back.
                    body = response.text
                    alive = (
                        response.status_code == 200
                        and "<title>404</title>" not in body
                        and "页面不存在" not in body
                    )
            except Exception:
                alive = False  # transient failure; retry on a later round
            if alive:
                restored.append((rid, url))

    try:
        await asyncio.gather(*(check(rid, source, sid, url) for rid, source, sid, url in candidates))
    finally:
        await client.aclose()
    if restored:
        async with SessionLocal() as session:
            for rid, url in restored:
                await session.execute(
                    update(StoreListing).where(StoreListing.id == rid).values(detail_url=url)
                )
            await session.commit()
        logger.info("source link recover restored %d detail urls (probed %d)", len(restored), len(candidates))
    return len(restored)


def _recover_candidate_url(source: str, sid: str) -> str | None:
    """Candidate detail URL for a row whose link was cleared as dead, or None
    when the sid shape cannot have one.

    tencent pc.qq.com shards detail pages by sid % 20 — verified 37,599/37,599
    catalog rows on 2026-09-26 (detail/{sid%20}/detail_{sid}.html).
    """
    if source == "qihoo360":
        return f"https://baoku.360.cn/xtgj/{sid}.html" if APPID_RE.fullmatch(sid) else None
    if source == "tencent":
        return (
            f"https://pc.qq.com/detail/{int(sid) % 20}/detail_{sid}.html"
            if sid.isdigit()
            else None
        )
    return None


async def deactivate_duplicate_copies() -> int:
    """Deactivate pure duplicate sid copies (same source+name+version).

    Store catalogs legitimately expose the same software through multiple sids
    (QQ浏览器 x7, WorkBuddy x6). The collector faithfully keeps every sid so
    upstream changes are never missed; the UI merges by normalized name and
    CSV export dedups, but raw active rows still count as duplicates in
    statistics. This routine keeps only the newest listing of each
    (source, name, version) group active, picking up copies re-activated by
    the collector after it re-observes them on the store pages.
    """
    partition = select(
        StoreListing.id,
        func.row_number().over(
            partition_by=(
                StoreListing.source,
                StoreListing.name,
                func.coalesce(StoreListing.version_claimed, ""),
            ),
            order_by=(StoreListing.last_seen_at.desc(), StoreListing.store_item_id),
        ).label("rn"),
    ).subquery()
    async with SessionLocal() as session:
        count = 0
        rows = await session.stream_scalars(
            select(partition.c.id).where(partition.c.rn > 1).execution_options(yield_per=500)
        )
        try:
            async for ids in rows.partitions(500):
                count += len(ids)
                await session.execute(
                    update(StoreListing).where(StoreListing.id.in_(ids), StoreListing.is_active.is_(True))
                    .values(is_active=False)
                )
        finally:
            await rows.close()
        if count:
            await session.commit()
        return count



async def prune_snapshot_files() -> int:
    """Prune expired raw snapshots without blocking the service heartbeat."""
    settings = get_settings()
    cutoff = time.time() - settings.snapshot_retention_days * 86400
    stop = threading.Event()
    started = time.monotonic()
    logger.info("maintenance snapshot sweep started")
    try:
        removed = await asyncio.to_thread(
            _prune_snapshot_files_sync, settings.snapshot_dir, cutoff, stop
        )
    finally:
        # Cancelling the await does not stop its executor thread. Stop between
        # filesystem operations so shutdown does not continue a whole sweep.
        stop.set()
    logger.info(
        "maintenance snapshot sweep finished snapshots_pruned=%s elapsed_seconds=%.2f",
        removed,
        time.monotonic() - started,
    )
    return removed


def _prune_snapshot_files_sync(
    snapshot_dir: Path, cutoff: float, stop: threading.Event
) -> int:
    removed = 0
    if stop.is_set() or not snapshot_dir.is_dir():
        return 0
    if stop.is_set():
        return 0
    for root, _dirs, files in os.walk(snapshot_dir):
        if stop.is_set():
            break
        for name in files:
            if stop.is_set():
                return removed
            path = Path(root) / name
            try:
                if path.stat().st_mtime < cutoff:
                    if stop.is_set():
                        return removed
                    path.unlink()
                    removed += 1
            except PermissionError:
                pass  # collector is writing it right now; retry next round
            except OSError:
                pass
    return removed


async def reconcile_targeted_watch() -> int:
    """Refresh name bindings away from dashboard requests and their event loop."""
    from app.models import TargetedWatchEntry
    from app.services.targeted_watch import recompute_unmatched, _load_listing_hits
    async with SessionLocal() as session:
        workspaces = (await session.scalars(select(TargetedWatchEntry.workspace_id)
                     .where(TargetedWatchEntry.is_active.is_(True)).distinct())).all()
        listing_index = await _load_listing_hits(session) if workspaces else None
        for workspace_id in workspaces:
            await recompute_unmatched(session, workspace_id, listing_index=listing_index)
        return len(workspaces)


def rotate_logs() -> int:
    """Rotation belongs to service_launcher, never truncate another writer's file."""
    return 0


async def main() -> None:
        settings = get_settings()
        await init_db()
        logger.info("maintenance worker started")
        last_link_verify = datetime.min.replace(tzinfo=timezone.utc)
        last_link_recover = datetime.min.replace(tzinfo=timezone.utc)
        last_dup_clean = datetime.min.replace(tzinfo=timezone.utc)
        last_observation_clean = datetime.min.replace(tzinfo=timezone.utc)
        last_file_clean = datetime.min.replace(tzinfo=timezone.utc)
        last_backup_check = datetime.min.replace(tzinfo=timezone.utc)
        last_targeted_match = datetime.min.replace(tzinfo=timezone.utc)
        async with heartbeat_context("maintenance-worker", lane="control"):
            while True:
                try:
                    recovered = await recover_stale_tasks()
                    stale_checks = await recover_stale_monitor_checks()
                    leases = await recover_source_leases()
                    cleaned = await cleanup_history()
                    if recovered or leases or stale_checks or any(cleaned.values()):
                        logger.info(
                            "maintenance recovered=%s stale_checks=%s source_leases=%s cleaned=%s",
                            recovered,
                            stale_checks,
                            leases,
                            cleaned,
                        )
                    now = utcnow()
                    if now - last_targeted_match >= timedelta(hours=1):
                        refreshed = await reconcile_targeted_watch()
                        last_targeted_match = now
                        logger.info("maintenance targeted matching workspaces=%s", refreshed)
                    if now - last_link_verify >= timedelta(hours=settings.source_link_verify_interval_hours):
                        cleared = await verify_source_detail_links()
                        last_link_verify = now
                        if cleared:
                            logger.info("maintenance source link verify cleared=%s", cleared)
                    # Recovery is independent of the daily verify sweep and runs
                    # much more often: a cleared-but-alive page must not sit
                    # behind a 500-row/day queue for weeks.
                    if now - last_link_recover >= timedelta(hours=settings.source_link_recover_interval_hours):
                        restored = await recover_dead_detail_links()
                        last_link_recover = now
                        if restored:
                            logger.info("maintenance source link recover restored=%s", restored)
                    # 每日压平一次重复副本（同源同名同版本纯副本只留最新一条活跃）。
                    # 采集器会如实反映商店状态，被复活的副本在次日再压平，保证目录/导出干净。
                    if now - last_dup_clean >= timedelta(hours=24):
                        dup = await deactivate_duplicate_copies()
                        last_dup_clean = now
                        if dup:
                            logger.info("maintenance deactivated %d duplicate copy(ies)", dup)
                    # 每日核对夜间 pg_dump 备份的新鲜度（独立于 scheduled task 运行）。
                    if now - last_backup_check >= timedelta(hours=24):
                        alerts = await check_backup_freshness()
                        last_backup_check = now
                        if alerts:
                            logger.warning("maintenance backup freshness alert dispatched to %d channel(s)", alerts)
                    # 审计 D14：死信告警（按天去重，随每日备份检查一同执行）。
                    await alert_dead_letters()
                    # 播报质量日报（按天去重，UTC 日切）。
                    if settings.quality_report_enabled:
                        qr = await daily_quality_report()
                        if qr:
                            logger.info("quality daily report dispatched to %d channel(s)", qr)
                    # 审计 V3：版本观测表按保留期清理（每日，与副本压平同一节拍）。
                    if now - last_observation_clean >= timedelta(hours=24):
                        pruned_obs = await prune_version_observations()
                        last_observation_clean = now
                        if pruned_obs:
                            logger.info("maintenance pruned %d version observations (retention %sd)", pruned_obs, settings.version_observation_retention_days)
                    # 磁盘巡航：原始快照超保留期删除（每 12h 一轮，
                    # 扫描和删除在后台线程执行，避免阻塞心跳）。
                    if now - last_file_clean >= timedelta(hours=12):
                        pruned = await prune_snapshot_files()
                        rotated = rotate_logs()
                        last_file_clean = now
                        if pruned or rotated:
                            logger.info("maintenance disk sweep snapshots_pruned=%s logs_rotated=%s", pruned, rotated)
                except Exception:
                    logger.exception("maintenance iteration failed")
                await asyncio.sleep(settings.maintenance_interval_seconds)


if __name__ == "__main__":
    lock = ProcessLock(Path(__file__).resolve().parents[2] / "data" / "maintenance.instance.lock")
    if lock.acquire():
        try:
            asyncio.run(main())
        finally:
            lock.release()
    else:
        logger.info("maintenance already running; duplicate exits")
