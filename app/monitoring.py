from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import insert, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.algorithms.scheduling import adaptive_next_check
from app.algorithms.review import assess_update
from app.algorithms.versions import normalize_version, version_is_newer
from app.config import Settings, get_settings
from app.metrics import MONITOR_CHECKS, QUALITY_REVIEWS_CREATED
from app.models import (
    CheckTrigger,
    LibraryItemStatus,
    MonitorEvent,
    MonitoringCheck,
    SearchRequest,
    SoftwareLibraryItem,
    StoreListing,
    TaskRecord,
    TaskStatus,
    VersionObservation,
    UpdateReviewCase,
    ReviewStatus,
    ReviewSeverity,
)
from app.resolvers.engine import resolve_latest_version
from app.services.monitor_notifications import enqueue_monitor_event_notifications, enqueue_monitor_health_notification, enqueue_review_required_notification
from app.services.normalization import normalize_name, like_escape
from app.services.runtime_monitoring import ensure_utc

logger = logging.getLogger(__name__)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def monitor_event_dedupe_id(item_id: str, new_version: str, at: datetime, settings: Settings) -> str:
    """确定性事件 ID：同 (item, version, 时间窗) 永远派生同一个 uuid5。

    让 MonitorEvent 的主键本身成为幂等唯一约束——并发双执行（租约过期重投）
    无论谁先落库，第二个必然撞主键，从而复用既有事件而不是再宣布一次。
    """
    window = max(settings.monitor_event_dedupe_window_minutes, 1) * 60
    bucket = int(at.timestamp()) // window
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"radar:monitor-event:{item_id}:{new_version}:{bucket}"))


def _observation_dict(row) -> dict[str, Any]:
    observation = row.observation
    return {
        "source_type": observation.source_type,
        "source_name": observation.source_name,
        "source_url": observation.source_url,
        "version": observation.version,
        "normalized_version": row.normalized_version,
        "channel": observation.channel,
        "published_at": observation.published_at.isoformat() if observation.published_at else None,
        "fetched_at": observation.fetched_at.isoformat(),
        "source_trust": row.source_trust,
        "identity_score": observation.identity_score,
        "freshness_score": row.freshness_score,
        "consensus_score": row.consensus_score,
        "final_score": row.final_score,
        "reasons": row.reasons,
        "metadata": observation.metadata,
    }


async def process_monitor_task(session: AsyncSession, task: TaskRecord, settings: Settings | None = None) -> dict[str, Any]:
    settings = settings or get_settings()
    item_id = str(task.payload_json["library_item_id"])
    item = await session.scalar(
        select(SoftwareLibraryItem).where(SoftwareLibraryItem.id == item_id).with_for_update()
    )
    if item is None:
        raise ValueError("监控软件不存在")
    now = utcnow()
    check_lease_expires = ensure_utc(item.check_lease_expires_at)
    if (
        item.check_lease_owner
        and item.check_lease_owner != task.id
        and check_lease_expires
        and check_lease_expires > now
    ):
        skipped_item_id = item.id  # rollback 会把 ORM 对象全部过期，先取值
        await session.rollback()  # 释放 item 行锁（保留原语义）
        # rollback 使 session 内所有对象（含 task）过期；不 refresh 的话
        # complete_task 读 task.id 会抛 MissingGreenlet，任务空转直至 FAILED。
        await session.refresh(task)
        return {
            "item_id": skipped_item_id,
            "skipped": True,
            "reason": "another_check_is_running",
            "lease_expires_at": check_lease_expires.isoformat(),
        }
    item.check_lease_owner = task.id
    item.check_lease_expires_at = now + timedelta(seconds=settings.monitor_item_lease_seconds)
    trigger_value = str(task.payload_json.get("trigger") or "scheduled")
    try:
        trigger = CheckTrigger(trigger_value)
    except ValueError:
        trigger = CheckTrigger.SCHEDULED
    check = MonitoringCheck(
        workspace_id=item.workspace_id,
        library_item_id=item.id,
        task_id=task.id,
        trigger=trigger,
        status=TaskStatus.RUNNING,
        old_version=item.current_version,
    )
    session.add(check)
    item.status = LibraryItemStatus.RESOLVING
    item.last_checked_at = utcnow()
    await session.commit()
    await session.refresh(check)

    previous_failures = item.consecutive_failures
    try:
        fusion, diagnostics = await resolve_latest_version(
            session, settings, item, allow_discovery=settings.monitor_allow_github_discovery
        )
        if fusion.selected is None:
            raise RuntimeError("未找到可验证的版本证据")
        selected = fusion.selected
        for row in fusion.observations:
            observation = row.observation
            session.add(
                VersionObservation(
                    workspace_id=item.workspace_id,
                    library_item_id=item.id,
                    check_id=check.id,
                    source_type=observation.source_type,
                    source_name=observation.source_name,
                    source_url=observation.source_url,
                    observed_version=observation.version,
                    normalized_version=row.normalized_version,
                    channel=observation.channel,
                    published_at=observation.published_at,
                    fetched_at=observation.fetched_at,
                    source_trust=row.source_trust,
                    identity_score=observation.identity_score,
                    freshness_score=row.freshness_score,
                    consensus_score=row.consensus_score,
                    final_score=row.final_score,
                    is_selected=row is selected,
                    evidence_json={"metadata": observation.metadata, "reasons": row.reasons},
                    content_sha256=observation.content_sha256,
                )
            )
        previous = item.current_version
        selected_version = selected.observation.version
        changed = bool(previous and version_is_newer(selected_version, previous))
        baseline = not previous
        assessment = assess_update(
            previous,
            selected_version,
            fusion,
            threshold=settings.review_risk_threshold,
            low_confidence=settings.review_low_confidence_threshold,
            low_identity=settings.review_low_identity_threshold,
            low_trust=settings.review_low_trust_threshold,
        )
        # 基线门槛：首次基线没有旧版本可比，changed 恒为 False，历史实现直接
        # 落库 current_version，完全绕过审核门——错误身份匹配可静默污染基线。
        # 这里对基线场景复用审核阈值：置信度或选中证据身份分任一低于阈值，
        # 即视为弱证据，强制走人工复核。
        baseline_below_gate = baseline and (
            fusion.confidence < settings.review_low_confidence_threshold
            or selected.observation.identity_score < settings.review_low_identity_threshold
        )
        review_pending = bool(
            settings.review_enabled
            and ((changed and assessment.requires_review) or baseline_below_gate)
        )
        review_id = None
        if review_pending:
            existing_review = await session.scalar(
                select(UpdateReviewCase).where(
                    UpdateReviewCase.workspace_id == item.workspace_id,
                    UpdateReviewCase.library_item_id == item.id,
                    UpdateReviewCase.proposed_version == selected_version,
                    UpdateReviewCase.status == ReviewStatus.PENDING,
                ).order_by(UpdateReviewCase.created_at.desc())
            )
            if existing_review is None:
                review = UpdateReviewCase(
                    workspace_id=item.workspace_id,
                    library_item_id=item.id,
                    check_id=check.id,
                    status=ReviewStatus.PENDING,
                    severity=ReviewSeverity(assessment.severity),
                    risk_score=assessment.risk_score,
                    current_version=previous,
                    proposed_version=selected_version,
                    confidence=fusion.confidence,
                    selected_source_type=selected.observation.source_type,
                    selected_source_name=selected.observation.source_name,
                    selected_source_url=selected.observation.source_url,
                    reasons_json=assessment.reasons,
                    evidence_json={
                        "assessment": assessment.explanation,
                        "fusion": fusion.explanation,
                        "selected_metadata": selected.observation.metadata,
                        "observations": [_observation_dict(row) for row in fusion.observations],
                        "baseline_deferred": baseline_below_gate,
                    },
                    expires_at=utcnow() + timedelta(days=settings.review_expiry_days),
                )
                session.add(review)
                await session.flush()
                QUALITY_REVIEWS_CREATED.labels(assessment.severity).inc()
                await enqueue_review_required_notification(session, review, item, settings)
                review_id = review.id
            else:
                review_id = existing_review.id
        else:
            # 弱基线不落库（review_enabled 与否都一样）：保持 current_version=None，
            # 宁可无基线也不静默收养一次错误匹配，条目下次检查重试更强的证据。
            if not baseline_below_gate:
                item.current_version = selected_version if baseline or changed else previous
                item.normalized_version = normalize_version(item.current_version)
        item.confidence = fusion.confidence
        item.evidence_count = len(fusion.observations)
        item.last_success_at = utcnow()
        item.consecutive_failures = 0
        item.last_error = None
        if item.check_lease_owner == task.id:
            item.check_lease_owner = None
            item.check_lease_expires_at = None
        item.status = LibraryItemStatus.ACTIVE if item.is_enabled else LibraryItemStatus.PAUSED
        item.next_check_at = adaptive_next_check(
            item_id=item.id,
            base_minutes=item.check_interval_minutes,
            consecutive_failures=0,
            changed=changed and not review_pending,
            priority=item.priority,
            min_minutes=settings.monitor_min_interval_minutes,
            max_minutes=settings.monitor_max_interval_minutes,
        )
        check.status = TaskStatus.SUCCEEDED
        check.selected_version = selected_version
        check.changed = changed
        check.confidence = fusion.confidence
        check.evidence_summary = {
            **fusion.explanation,
            "diagnostics": diagnostics,
            "baseline": baseline,
            "baseline_deferred": baseline_below_gate,
            "review_pending": review_pending,
            "review_id": review_id,
            "risk_assessment": {
                "risk_score": assessment.risk_score,
                "severity": assessment.severity,
                "reasons": assessment.reasons,
                "algorithm": assessment.explanation,
            },
        }
        check.finished_at = utcnow()
        event_id = None
        if previous_failures >= settings.monitor_failure_notify_threshold:
            await enqueue_monitor_health_notification(
                session,
                check=check,
                item=item,
                event_type="library_check_recovered",
                error=None,
                failures=previous_failures,
                settings=settings,
            )
        if changed and not review_pending:
            # 执行级幂等：uuid5 确定性 ID 让 MonitorEvent 主键成为唯一约束，
            # 并发双执行（租约过期重投）无论谁先落库，同 (item, version, 窗口)
            # 只有一行事件、一套通知；后到者撞主键后复用既有事件再走通知入队
            # （outbox 的 channel_key 含 event.id，天然去重）。窗口默认 24h：
            # 同一次重投的双宣布被抑制属预期；同版本“回滚后再上线”落在窗口外
            # 仍会重新通知，抑制一次是可接受的防噪取舍。
            await session.flush()  # observations/item/check 先刷入外层事务，savepoint 回滚不丢
            dedupe_id = monitor_event_dedupe_id(item.id, selected_version, now, settings)
            try:
                async with session.begin_nested():
                    # Core INSERT 而非 ORM flush：ORM flush 失败会把 Session 事务
                    # 标记为 PendingRollback（只能整笔回滚，会丢掉本次执行的
                    # check/observations）；Core 语句失败只回滚 savepoint，外层事务
                    # 完好，可就地复用既有事件。
                    await session.execute(
                        insert(MonitorEvent).values(
                            id=dedupe_id,
                            workspace_id=item.workspace_id,
                            library_item_id=item.id,
                            check_id=check.id,
                            old_version=previous,
                            new_version=selected_version,
                            confidence=fusion.confidence,
                            payload_json={
                                "evidence_source": selected.observation.source_type,
                                "source_name": selected.observation.source_name,
                                "source_url": selected.observation.source_url,
                                "algorithm": fusion.explanation,
                                "risk_score": assessment.risk_score,
                            },
                        )
                    )
            except IntegrityError:
                pass  # 主键已存在：先到执行的事件在下方复用
            event = await session.get(MonitorEvent, dedupe_id)
            if event is None:
                # IntegrityError 但查无既有行（如 FK 违规）：不是幂等冲突，
                # 交给外层失败路径处理。
                raise RuntimeError("MonitorEvent 写入失败且无既有事件可复用")
            await enqueue_monitor_event_notifications(session, event, item, settings)
            event_id = event.id
        await session.commit()
        MONITOR_CHECKS.labels("succeeded", str(changed and not review_pending).lower()).inc()
        return {
            "item_id": item.id,
            "check_id": check.id,
            "event_id": event_id,
            "review_id": review_id,
            "review_pending": review_pending,
            "risk_score": assessment.risk_score,
            "baseline": baseline,
            "baseline_deferred": baseline_below_gate,
            "changed": changed,
            "old_version": previous,
            "selected_version": selected_version,
            "confidence": fusion.confidence,
            "evidence": [_observation_dict(row) for row in fusion.observations],
            "next_check_at": item.next_check_at.isoformat(),
        }
    except Exception as exc:
        item.consecutive_failures += 1
        if item.check_lease_owner == task.id:
            item.check_lease_owner = None
            item.check_lease_expires_at = None
        item.last_error = str(exc)[:8000]
        item.status = LibraryItemStatus.ERROR
        item.next_check_at = adaptive_next_check(
            item_id=item.id,
            base_minutes=item.check_interval_minutes,
            consecutive_failures=item.consecutive_failures,
            changed=False,
            priority=item.priority,
            min_minutes=settings.monitor_min_interval_minutes,
            max_minutes=settings.monitor_max_interval_minutes,
        )
        check.status = TaskStatus.FAILED
        check.error = str(exc)[:8000]
        check.finished_at = utcnow()
        if item.consecutive_failures == settings.monitor_failure_notify_threshold:
            await enqueue_monitor_health_notification(
                session,
                check=check,
                item=item,
                event_type="library_check_failed",
                error=check.error,
                failures=item.consecutive_failures,
                settings=settings,
            )
        await session.commit()
        MONITOR_CHECKS.labels("failed", "false").inc()
        raise


async def process_search_task(session: AsyncSession, task: TaskRecord, settings: Settings | None = None) -> dict[str, Any]:
    settings = settings or get_settings()
    request_id = str(task.payload_json["search_request_id"])
    request = await session.get(SearchRequest, request_id)
    if request is None:
        raise ValueError("搜索请求不存在")
    request.status = TaskStatus.RUNNING
    await session.commit()
    try:
        transient = SoftwareLibraryItem(
            workspace_id=request.workspace_id,
            name=request.query,
            normalized_name=normalize_name(request.query),
            publisher=request.publisher,
            official_url=request.official_url,
            source_type=request.source_type,
            source_ref=request.source_ref,
            source_config=task.payload_json.get("source_config") or {},
            check_interval_minutes=settings.monitor_default_interval_minutes,
        )
        fusion, diagnostics = await resolve_latest_version(session, settings, transient, allow_discovery=True)
        pattern = f"%{like_escape(normalize_name(request.query))}%"
        local = list((await session.scalars(
            select(StoreListing).where(or_(StoreListing.normalized_name.ilike(pattern, escape="\\"), StoreListing.name.ilike(f"%{like_escape(request.query)}%", escape="\\"))).order_by(StoreListing.last_seen_at.desc()).limit(20)
        )).all())
        result = {
            "query": request.query,
            "selected_version": fusion.selected.observation.version if fusion.selected else None,
            "confidence": fusion.confidence,
            "algorithm": fusion.explanation,
            "evidence": [_observation_dict(row) for row in fusion.observations],
            "diagnostics": diagnostics,
            "catalog_matches": [
                {
                    "id": row.id,
                    "name": row.name,
                    "publisher": row.publisher_claimed,
                    "version": row.version_claimed,
                    "source": row.source,
                    "detail_url": row.detail_url,
                    "last_seen_at": row.last_seen_at.isoformat(),
                }
                for row in local
            ],
        }
        request.status = TaskStatus.SUCCEEDED
        request.result_json = result
        request.error = None
        request.finished_at = utcnow()
        await session.commit()
        return result
    except Exception as exc:
        request.status = TaskStatus.FAILED
        request.error = str(exc)[:8000]
        request.finished_at = utcnow()
        await session.commit()
        raise
