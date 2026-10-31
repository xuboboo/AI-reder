from __future__ import annotations

import asyncio
import logging
import math
import os
import random
import socket
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import httpx
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.collectors import COLLECTOR_TYPES
from app.collectors.base import CollectedItem, CollectorError, SourceHTTPError
from app.config import Settings, get_settings
from app.metrics import SOURCE_COOLDOWN_SECONDS, SOURCE_HEALTH_SCORE, SOURCE_PROBES
from app.models import (
    NotificationChannel,
    NotificationOutbox,
    SourceHealthEvent,
    SourceHealthSample,
    SourceHealthStatus,
    SourceProbeType,
    SourceState,
    WatchRule,
)
from app.source_registry import RETIRED_SOURCE_KEYS, active_source_names
from app.timeutil import ensure_utc, utcnow

logger = logging.getLogger(__name__)
SOURCE_NAMES = active_source_names()


@dataclass(slots=True)
class SourceRunPermit:
    allowed: bool
    reason: str
    retry_at: datetime | None
    traffic_policy: dict[str, Any]


@dataclass(slots=True)
class ProbeResult:
    source: str
    success: bool
    state: str
    http_status: int | None
    latency_ms: float | None
    parsed_records: int
    error: str | None
    next_probe_at: datetime | None
    detail_channel_success: bool | None = None
    detail_channel_error: str | None = None


def parse_retry_after(value: str | None, now: datetime | None = None) -> int | None:
    if not value:
        return None
    text = value.strip()
    if text.isdigit():
        return max(0, int(text))
    try:
        parsed = parsedate_to_datetime(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        current = now or utcnow()
        return max(0, math.ceil((parsed - current).total_seconds()))
    except (TypeError, ValueError, OverflowError):
        return None


def _source_enabled(settings: Settings, source: str) -> bool:
    return source not in RETIRED_SOURCE_KEYS and bool(getattr(settings, f"{source}_enabled", True))


def default_source_policy(settings: Settings, source: str) -> dict[str, Any]:
    if source == "yingyongbao":
        delay = max(30.0, settings.yingyongbao_request_delay_seconds)
        concurrency = 1
    elif source == "tencent":
        delay = max(float(settings.tencent_request_delay_seconds), 0.1)
        concurrency = max(int(settings.tencent_detail_concurrency), 1)
    elif source == "qihoo360":
        delay = max(float(settings.qihoo360_request_delay_seconds), 0.1)
        concurrency = max(int(settings.qihoo360_detail_concurrency), 1)
    elif source == "lenovo":
        delay = max(float(settings.lenovo_request_delay_seconds), 0.1)
        concurrency = max(int(settings.lenovo_detail_concurrency), 1)
    elif source == "microsoft":
        delay = max(float(settings.microsoft_request_delay_seconds), 0.1)
        concurrency = max(int(settings.microsoft_detail_concurrency), 1)
    else:
        delay = 60.0
        concurrency = 1
    rpm = max(0.1, min(600.0, 60.0 / delay))
    return {
        "base_rpm_limit": rpm,
        "base_concurrency": concurrency,
        "failure_threshold": settings.source_health_failure_threshold,
        "success_threshold": settings.source_health_success_threshold,
        "max_cooldown_seconds": settings.source_health_max_cooldown_seconds,
    }


def health_score_for(status: SourceHealthStatus, *, http_available: bool | None, parser_available: bool | None) -> float:
    base = {
        SourceHealthStatus.UNKNOWN: 50.0,
        SourceHealthStatus.HEALTHY: 100.0,
        SourceHealthStatus.DEGRADED: 72.0,
        SourceHealthStatus.HALF_OPEN: 58.0,
        SourceHealthStatus.COOLDOWN: 35.0,
        SourceHealthStatus.BLOCKED: 12.0,
        SourceHealthStatus.MAINTENANCE: 20.0,
        SourceHealthStatus.DISABLED: 0.0,
    }[status]
    if http_available is False:
        base -= 18
    if parser_available is False:
        base -= 22
    return max(0.0, min(100.0, base))


def _recovery_ratio(settings: Settings, stage: int) -> float:
    ratios = settings.source_health_recovery_ratios or [0.1, 0.3, 0.6, 1.0]
    return float(ratios[min(max(stage, 0), len(ratios) - 1)])


def _apply_rate_for_status(state: SourceState, settings: Settings) -> None:
    if state.health_status == SourceHealthStatus.HEALTHY:
        ratio = 1.0
        state.recovery_stage = max(int(state.recovery_stage or 0), len(settings.source_health_recovery_ratios) - 1)
    elif state.health_status == SourceHealthStatus.DEGRADED:
        ratio = _recovery_ratio(settings, max(1, int(state.recovery_stage or 0)))
    elif state.health_status == SourceHealthStatus.HALF_OPEN:
        ratio = _recovery_ratio(settings, 0)
    else:
        ratio = 0.0
    state.current_rpm_limit = max(0.0, state.base_rpm_limit * ratio)
    state.current_concurrency = 0 if ratio == 0 else max(1, round(state.base_concurrency * ratio))


async def ensure_source_state(session: AsyncSession, source: str, settings: Settings | None = None) -> SourceState:
    settings = settings or get_settings()
    state = await session.get(SourceState, source)
    policy = default_source_policy(settings, source)
    if state is None:
        initial_status = SourceHealthStatus.UNKNOWN if _source_enabled(settings, source) else SourceHealthStatus.DISABLED
        state = SourceState(
            source=source,
            health_status=initial_status,
            base_rpm_limit=policy["base_rpm_limit"],
            current_rpm_limit=policy["base_rpm_limit"] if initial_status != SourceHealthStatus.DISABLED else 0.0,
            base_concurrency=policy["base_concurrency"],
            current_concurrency=policy["base_concurrency"] if initial_status != SourceHealthStatus.DISABLED else 0,
            policy_json=policy,
            next_probe_at=utcnow() if initial_status != SourceHealthStatus.DISABLED else None,
        )
        session.add(state)
        await session.flush()
    elif not state.policy_json:
        state.policy_json = policy
    return state


async def _enqueue_transition_notifications(
    session: AsyncSession,
    event: SourceHealthEvent,
    state: SourceState,
    settings: Settings,
) -> int:
    if state.source in RETIRED_SOURCE_KEYS:
        return 0
    if not settings.notifications_enabled or not settings.source_health_notify_transitions:
        return 0
    event_type = {
        SourceHealthStatus.DEGRADED: "source_degraded",
        SourceHealthStatus.COOLDOWN: "source_cooldown",
        SourceHealthStatus.HALF_OPEN: "source_half_open",
        SourceHealthStatus.BLOCKED: "source_blocked",
        SourceHealthStatus.HEALTHY: "source_recovered",
        SourceHealthStatus.DISABLED: "source_disabled",
        SourceHealthStatus.MAINTENANCE: "source_maintenance",
    }.get(event.new_status)
    if not event_type:
        return 0
    payload = {
        "event_type": event_type,
        "event_name": {
            "source_degraded": "数据源进入降级",
            "source_cooldown": "数据源开始冷却",
            "source_half_open": "数据源开始恢复探测",
            "source_blocked": "数据源被阻断",
            "source_recovered": "数据源恢复可用",
            "source_disabled": "数据源已停用",
            "source_maintenance": "数据源进入维护",
        }[event_type],
        "source": state.source,
        "source_name": SOURCE_NAMES.get(state.source, state.source),
        "old_status": event.old_status.value if event.old_status else None,
        "new_status": event.new_status.value,
        "reason": event.reason,
        "detected_at": event.created_at.isoformat(),
        "cooldown_until": state.cooldown_until.isoformat() if state.cooldown_until else None,
        "health_score": state.health_score,
        "last_http_status": state.last_http_status,
        "last_error": state.last_error,
        "dashboard_url": settings.dashboard_base_url.rstrip("/") + "/#sources",
    }
    created = 0
    for channel_type in settings.enabled_notification_channels():
        key = f"source-health:{event.id}:env:{channel_type}"
        if await session.scalar(select(NotificationOutbox.id).where(NotificationOutbox.channel_key == key)):
            continue
        session.add(NotificationOutbox(channel_key=key, channel=channel_type, payload_json=payload))
        created += 1

    channels = list((await session.scalars(select(NotificationChannel).where(NotificationChannel.is_enabled.is_(True)))).all())
    rules = list((await session.scalars(select(WatchRule).where(WatchRule.is_enabled.is_(True)))).all())
    by_workspace: dict[str, list[NotificationChannel]] = {}
    by_id = {row.id: row for row in channels}
    for row in channels:
        by_workspace.setdefault(row.workspace_id, []).append(row)
    queued: set[str] = set()
    for rule in rules:
        if rule.event_types and event_type not in rule.event_types:
            continue
        if rule.sources and state.source not in rule.sources:
            continue
        selected = [by_id[channel_id] for channel_id in rule.channel_ids if channel_id in by_id] if rule.channel_ids else by_workspace.get(rule.workspace_id, [])
        for channel in selected:
            if channel.id in queued:
                continue
            queued.add(channel.id)
            key = f"source-health:{event.id}:db:{channel.id}"
            if await session.scalar(select(NotificationOutbox.id).where(NotificationOutbox.channel_key == key)):
                continue
            session.add(
                NotificationOutbox(
                    workspace_id=rule.workspace_id,
                    channel_id=channel.id,
                    channel_key=key,
                    channel=channel.channel_type.value,
                    payload_json={**payload, "watch_rule": rule.name},
                )
            )
            created += 1
    return created


async def transition_source(
    session: AsyncSession,
    state: SourceState,
    new_status: SourceHealthStatus,
    reason: str,
    *,
    settings: Settings | None = None,
    metadata: dict[str, Any] | None = None,
) -> SourceHealthEvent | None:
    settings = settings or get_settings()
    old_status = state.health_status
    state.last_transition_reason = reason[:500]
    if old_status == new_status:
        _apply_rate_for_status(state, settings)
        state.health_score = health_score_for(state.health_status, http_available=state.http_available, parser_available=state.parser_available)
        return None
    state.health_status = new_status
    state.status_changed_at = utcnow()
    _apply_rate_for_status(state, settings)
    state.health_score = health_score_for(new_status, http_available=state.http_available, parser_available=state.parser_available)
    event = SourceHealthEvent(
        source=state.source,
        old_status=old_status,
        new_status=new_status,
        reason=reason[:500],
        metadata_json=metadata or {},
    )
    session.add(event)
    await session.flush()
    await _enqueue_transition_notifications(session, event, state, settings)
    return event


def _next_probe_for_status(state: SourceState, settings: Settings, now: datetime) -> datetime | None:
    if state.health_status == SourceHealthStatus.HEALTHY:
        return now + timedelta(seconds=settings.source_health_probe_interval_seconds)
    if state.health_status in {SourceHealthStatus.DEGRADED, SourceHealthStatus.HALF_OPEN}:
        return now + timedelta(seconds=settings.source_health_degraded_probe_seconds)
    if state.health_status == SourceHealthStatus.COOLDOWN:
        return state.cooldown_until or now + timedelta(seconds=settings.source_health_degraded_probe_seconds)
    if state.health_status == SourceHealthStatus.BLOCKED:
        return now + timedelta(seconds=settings.source_health_blocked_probe_seconds)
    return None


def _cooldown_seconds(
    settings: Settings,
    *,
    kind: str,
    occurrence: int,
    retry_after_seconds: int | None = None,
) -> int:
    base = {
        "rate_limit": settings.source_health_429_base_seconds,
        "blocked": settings.source_health_403_seconds,
        "server_error": settings.source_health_5xx_base_seconds,
        "timeout": settings.source_health_timeout_base_seconds,
        "parser": settings.source_health_parser_base_seconds,
        "robots": settings.source_health_403_seconds,
    }.get(kind, settings.source_health_timeout_base_seconds)
    exponential = int(base * (2 ** max(0, occurrence - 1)))
    seconds = max(exponential, retry_after_seconds or 0)
    seconds = min(seconds, settings.source_health_max_cooldown_seconds)
    jitter = int(seconds * settings.source_health_jitter_ratio * random.random())
    return min(settings.source_health_max_cooldown_seconds, seconds + jitter)


def format_source_error(exc: BaseException) -> str:
    """`ClassName: message`; keeps empty-message errors (asyncio.TimeoutError, anyio.EndOfStream) identifiable in logs/alerts."""
    message = str(exc).strip()
    return f"{type(exc).__name__}: {message}" if message else type(exc).__name__


def classify_source_error(exc: Exception) -> tuple[str, int | None, int | None, str | None]:
    if isinstance(exc, SourceHTTPError):
        return exc.kind, exc.status_code, exc.retry_after_seconds, exc.retry_after_raw
    if isinstance(exc, (httpx.TimeoutException, asyncio.TimeoutError, TimeoutError)):
        return "timeout", None, None, None
    text = str(exc).casefold()
    if "robots.txt disallows" in text:
        return "robots", None, None, None
    if "429" in text or "too many requests" in text or "rate limit" in text:
        return "rate_limit", 429, None, None
    if "403" in text or "captcha" in text or "access denied" in text:
        return "blocked", 403, None, None
    if "parse" in text or "no software records" in text:
        return "parser", None, None, None
    return "server_error", None, None, None


async def _append_sample(
    session: AsyncSession,
    state: SourceState,
    *,
    probe_type: SourceProbeType,
    success: bool,
    http_status: int | None,
    latency_ms: float | None,
    parsed_records: int,
    error: str | None,
    metadata: dict[str, Any] | None = None,
) -> None:
    session.add(
        SourceHealthSample(
            source=state.source,
            probe_type=probe_type,
            health_status=state.health_status,
            success=success,
            http_available=state.http_available,
            parser_available=state.parser_available,
            http_status=http_status,
            latency_ms=latency_ms,
            parsed_records=parsed_records,
            error=(error or "")[:2000] or None,
            metadata_json=metadata or {},
        )
    )
    SOURCE_PROBES.labels(state.source, probe_type.value, "success" if success else "failure").inc()
    SOURCE_HEALTH_SCORE.labels(state.source).set(state.health_score)
    cooldown_until = ensure_utc(state.cooldown_until)
    remaining = max(0.0, (cooldown_until - utcnow()).total_seconds()) if cooldown_until else 0.0
    SOURCE_COOLDOWN_SECONDS.labels(state.source).set(remaining)


async def record_source_success(
    session: AsyncSession,
    state: SourceState,
    *,
    probe_type: SourceProbeType,
    http_status: int | None = 200,
    latency_ms: float | None = None,
    parsed_records: int = 0,
    parser_available: bool = True,
    settings: Settings | None = None,
    metadata: dict[str, Any] | None = None,
) -> None:
    settings = settings or get_settings()
    now = utcnow()
    previous = state.health_status
    state.last_probe_at = now
    state.last_probe_success_at = now
    state.last_http_status = http_status
    state.last_latency_ms = latency_ms
    detail_degraded = bool(metadata and metadata.get("detail_channel_success") is False)
    if detail_degraded:
        state.last_error = str(metadata.get("detail_channel_error") or "微软详情通道探测失败")[:2000]
        state.parser_available = False
        state.consecutive_successes = 0
        state.recovery_stage = 0
        state.next_probe_at = now + timedelta(seconds=settings.source_health_degraded_probe_seconds)
        await transition_source(
            session,
            state,
            SourceHealthStatus.DEGRADED,
            f"主目录接口可用，但详情通道失败：{state.last_error[:300]}",
            settings=settings,
            metadata=metadata,
        )
    else:
        state.last_error = None
        state.parser_available = parser_available
        state.consecutive_successes = int(state.consecutive_successes or 0) + 1
    state.http_available = True
    state.last_probe_records = parsed_records
    state.consecutive_failures = 0
    state.consecutive_rate_limits = 0
    state.retry_after_raw = None
    state.cooldown_started_at = None
    state.cooldown_until = None
    state.cooldown_reason = None

    threshold = int((state.policy_json or {}).get("success_threshold") or settings.source_health_success_threshold)
    if detail_degraded:
        state.health_status = SourceHealthStatus.DEGRADED
        state.status_changed_at = now
        state.last_transition_reason = f"主目录接口可用，但详情通道失败：{state.last_error[:300]}"
        _apply_rate_for_status(state, settings)
    elif previous == SourceHealthStatus.UNKNOWN:
        await transition_source(session, state, SourceHealthStatus.HEALTHY, "首次可用性检测成功", settings=settings)
    elif previous in {SourceHealthStatus.COOLDOWN, SourceHealthStatus.BLOCKED}:
        state.recovery_stage = 0
        state.half_open_remaining = max(0, threshold - 1)
        await transition_source(session, state, SourceHealthStatus.HALF_OPEN, "冷却后探测成功，进入半开恢复", settings=settings)
    elif previous == SourceHealthStatus.HALF_OPEN:
        state.half_open_remaining = max(0, threshold - state.consecutive_successes)
        if state.consecutive_successes >= threshold:
            state.recovery_stage = 1
            state.consecutive_successes = 0
            await transition_source(session, state, SourceHealthStatus.DEGRADED, "半开探测连续成功，开始渐进恢复", settings=settings)
    elif previous == SourceHealthStatus.DEGRADED:
        if state.consecutive_successes >= threshold:
            state.recovery_stage = int(state.recovery_stage or 0) + 1
            state.consecutive_successes = 0
            if state.recovery_stage >= len(settings.source_health_recovery_ratios) - 1:
                await transition_source(session, state, SourceHealthStatus.HEALTHY, "来源连续成功，已恢复正常", settings=settings)
            else:
                await transition_source(session, state, SourceHealthStatus.DEGRADED, "来源继续恢复，逐步提升访问速率", settings=settings)
    elif previous == SourceHealthStatus.HEALTHY:
        state.recovery_stage = len(settings.source_health_recovery_ratios) - 1
        _apply_rate_for_status(state, settings)

    state.health_score = health_score_for(
        state.health_status,
        http_available=True,
        parser_available=not detail_degraded and parser_available,
    )
    state.next_probe_at = _next_probe_for_status(state, settings, now)
    await _append_sample(
        session,
        state,
        probe_type=probe_type,
        success=not detail_degraded,
        http_status=http_status,
        latency_ms=latency_ms,
        parsed_records=parsed_records,
        error=state.last_error if detail_degraded else None,
        metadata=metadata,
    )


async def record_source_failure(
    session: AsyncSession,
    state: SourceState,
    exc: Exception,
    *,
    probe_type: SourceProbeType,
    latency_ms: float | None = None,
    settings: Settings | None = None,
    metadata: dict[str, Any] | None = None,
) -> None:
    settings = settings or get_settings()
    now = utcnow()
    kind, status_code, retry_after_seconds, retry_after_raw = classify_source_error(exc)
    error_text = format_source_error(exc)
    state.last_probe_at = now
    state.last_failure_at = now
    state.last_http_status = status_code
    state.last_latency_ms = latency_ms
    state.last_error = error_text[:2000]
    state.http_available = False if kind in {"timeout", "server_error", "blocked", "rate_limit"} else state.http_available
    state.parser_available = False if kind == "parser" else state.parser_available
    state.consecutive_failures = int(state.consecutive_failures or 0) + 1
    state.consecutive_successes = 0
    state.retry_after_raw = retry_after_raw
    if kind == "rate_limit":
        state.consecutive_rate_limits = int(state.consecutive_rate_limits or 0) + 1
    else:
        state.consecutive_rate_limits = 0

    failure_threshold = int((state.policy_json or {}).get("failure_threshold") or settings.source_health_failure_threshold)
    if kind in {"blocked", "robots"}:
        seconds = _cooldown_seconds(settings, kind=kind, occurrence=max(1, state.consecutive_failures), retry_after_seconds=retry_after_seconds)
        state.cooldown_started_at = now
        state.cooldown_until = now + timedelta(seconds=seconds)
        state.cooldown_reason = f"{kind}: {error_text[:300]}"
        state.next_probe_at = now + timedelta(seconds=settings.source_health_blocked_probe_seconds)
        await transition_source(session, state, SourceHealthStatus.BLOCKED, state.cooldown_reason, settings=settings)
    elif kind == "rate_limit" or state.consecutive_failures >= failure_threshold:
        occurrence = state.consecutive_rate_limits if kind == "rate_limit" else max(1, state.consecutive_failures - failure_threshold + 1)
        seconds = _cooldown_seconds(settings, kind=kind, occurrence=occurrence, retry_after_seconds=retry_after_seconds)
        state.cooldown_started_at = now
        state.cooldown_until = now + timedelta(seconds=seconds)
        state.cooldown_reason = f"{kind}: {error_text[:300]}"
        state.next_probe_at = state.cooldown_until
        state.half_open_remaining = settings.source_health_half_open_requests
        state.recovery_stage = 0
        await transition_source(session, state, SourceHealthStatus.COOLDOWN, state.cooldown_reason, settings=settings)
    else:
        state.next_probe_at = now + timedelta(seconds=settings.source_health_degraded_probe_seconds)
        state.recovery_stage = 0
        await transition_source(session, state, SourceHealthStatus.DEGRADED, f"连续失败 {state.consecutive_failures} 次：{error_text[:300]}", settings=settings)

    state.health_score = health_score_for(state.health_status, http_available=state.http_available, parser_available=state.parser_available)
    await _append_sample(
        session,
        state,
        probe_type=probe_type,
        success=False,
        http_status=status_code,
        latency_ms=latency_ms,
        parsed_records=0,
        error=error_text,
        metadata={"kind": kind, "retry_after_seconds": retry_after_seconds, **(metadata or {})},
    )


async def prepare_source_run(
    session: AsyncSession,
    source: str,
    *,
    settings: Settings | None = None,
) -> tuple[SourceState, SourceRunPermit]:
    settings = settings or get_settings()
    state = await ensure_source_state(session, source, settings)
    # Serialize source-level decisions across API workers/schedulers.
    locked = await session.scalar(select(SourceState).where(SourceState.source == source).with_for_update())
    if locked is not None:
        state = locked
    now = utcnow()
    if source == "yingyongbao" and settings.yingyongbao_manual_import_only:
        return state, SourceRunPermit(False, "manual import only", None, {})
    if not _source_enabled(settings, source) and not state.manually_overridden:
        if state.health_status != SourceHealthStatus.DISABLED:
            await transition_source(session, state, SourceHealthStatus.DISABLED, "来源在环境配置中被关闭", settings=settings)
        return state, SourceRunPermit(False, "source disabled", None, {})
    if state.health_status in {SourceHealthStatus.DISABLED, SourceHealthStatus.MAINTENANCE, SourceHealthStatus.BLOCKED}:
        return state, SourceRunPermit(False, state.health_status.value, state.next_probe_at, {})
    if state.health_status == SourceHealthStatus.COOLDOWN:
        cooldown_until = ensure_utc(state.cooldown_until)
        if cooldown_until and cooldown_until > now:
            return state, SourceRunPermit(False, "source cooldown", state.cooldown_until, {})
        state.consecutive_successes = 0
        state.half_open_remaining = max(1, settings.source_health_half_open_requests)
        await transition_source(session, state, SourceHealthStatus.HALF_OPEN, "冷却时间结束，允许有限探测", settings=settings)
    if state.health_status == SourceHealthStatus.HALF_OPEN:
        if int(state.half_open_remaining or 0) <= 0:
            retry_at = state.next_probe_at or now + timedelta(seconds=settings.source_health_degraded_probe_seconds)
            return state, SourceRunPermit(False, "half-open probe budget exhausted", retry_at, {})
        state.half_open_remaining = int(state.half_open_remaining or 0) - 1
    _apply_rate_for_status(state, settings)
    policy = {
        "rpm_limit": state.current_rpm_limit or state.base_rpm_limit,
        "max_concurrency": state.current_concurrency or 1,
        "health_status": state.health_status.value,
    }
    return state, SourceRunPermit(True, "allowed", None, policy)


async def manual_cooldown(
    session: AsyncSession,
    source: str,
    *,
    minutes: int,
    reason: str,
    settings: Settings | None = None,
) -> SourceState:
    settings = settings or get_settings()
    state = await ensure_source_state(session, source, settings)
    now = utcnow()
    state.manually_overridden = True
    state.cooldown_started_at = now
    state.cooldown_until = now + timedelta(minutes=max(1, minutes))
    state.cooldown_reason = reason[:500]
    state.next_probe_at = state.cooldown_until
    state.half_open_remaining = settings.source_health_half_open_requests
    await transition_source(session, state, SourceHealthStatus.COOLDOWN, f"管理员冷却：{reason}", settings=settings)
    return state


async def force_half_open(session: AsyncSession, source: str, *, settings: Settings | None = None) -> SourceState:
    settings = settings or get_settings()
    state = await ensure_source_state(session, source, settings)
    state.manually_overridden = True
    state.cooldown_until = None
    state.cooldown_reason = None
    state.consecutive_successes = 0
    state.half_open_remaining = max(1, settings.source_health_half_open_requests)
    state.next_probe_at = utcnow()
    await transition_source(session, state, SourceHealthStatus.HALF_OPEN, "管理员发起半开探测", settings=settings)
    return state


async def set_source_mode(
    session: AsyncSession,
    source: str,
    status: SourceHealthStatus,
    *,
    reason: str,
    settings: Settings | None = None,
) -> SourceState:
    settings = settings or get_settings()
    state = await ensure_source_state(session, source, settings)
    state.manually_overridden = True
    if status == SourceHealthStatus.HEALTHY:
        state.cooldown_until = None
        state.cooldown_reason = None
        state.consecutive_failures = 0
        state.consecutive_successes = 0
        state.recovery_stage = len(settings.source_health_recovery_ratios) - 1
        state.next_probe_at = utcnow()
    elif status in {SourceHealthStatus.DISABLED, SourceHealthStatus.MAINTENANCE}:
        state.next_probe_at = None
    await transition_source(session, state, status, reason, settings=settings)
    return state


async def update_source_policy(
    session: AsyncSession,
    source: str,
    changes: dict[str, Any],
    *,
    settings: Settings | None = None,
) -> SourceState:
    settings = settings or get_settings()
    state = await ensure_source_state(session, source, settings)
    allowed = {"failure_threshold", "success_threshold", "max_cooldown_seconds"}
    policy = dict(state.policy_json or {})
    for key in allowed:
        if changes.get(key) is not None:
            policy[key] = int(changes[key])
    if changes.get("base_rpm_limit") is not None:
        state.base_rpm_limit = max(0.1, min(600.0, float(changes["base_rpm_limit"])))
    if changes.get("base_concurrency") is not None:
        state.base_concurrency = max(1, min(100, int(changes["base_concurrency"])))
    state.policy_json = policy
    state.manually_overridden = True
    _apply_rate_for_status(state, settings)
    return state


async def _probe_once(source: str, traffic_policy: dict[str, Any], settings: Settings) -> tuple[int | None, int, float, dict[str, Any]]:
    collector_type = COLLECTOR_TYPES[source]
    probe_meta: dict[str, Any] = {}
    async with collector_type(settings=settings, traffic_policy=traffic_policy) as collector:
        if source == "yingyongbao":
            sample = collector.item_from_manifest(collector.load_manifest()[0])
            response = await collector.fetch(sample.detail_url)
            items = [collector.parse_detail_page(response.text, str(response.url), sample)]
            status = response.status_code
        elif source == "tencent":
            response = await collector.fetch(settings.tencent_list_urls[0])
            items, _ = collector.parse_list_page(response.text, str(response.url))
            status = response.status_code
        elif source == "qihoo360":
            response = await collector.fetch(settings.qihoo360_list_urls[0])
            items, _ = collector.parse_list_page(response.text, str(response.url))
            status = response.status_code
        elif source == "lenovo":
            # The store's list page is a JSON API; the probe reuses the
            # homepage bucket, which needs no POST envelope (GET is accepted).
            probe_url = f"{collector._api_root()}/api/webstorecontents/page/contents"
            response = await collector.fetch(probe_url)
            items, _ = collector.parse_list_page(response.text, str(response.url))
            status = response.status_code
        elif source == "microsoft":
            # displaycatalog is a batched JSON API; the probe resolves two
            # stable sample ids (configurable). A well-formed response is the
            # health signal: sample ids can legitimately vanish from the
            # catalog (delisted, geo-unavailable), and treating 0 records as
            # a parser failure would cool the source down for up to 24h
            # while everything is actually fine. Malformed payloads still
            # raise via parse_products_payload.
            probe_ids = [
                sid.strip().lower()
                for sid in (settings.microsoft_probe_ids or "").split(",")
                if sid.strip()
            ]
            if not probe_ids:
                raise CollectorError("microsoft probe has no sample ids configured")
            response = await collector.fetch(collector.products_url(probe_ids))
            merged = collector.parse_products_payload(response.text, str(response.url))
            detail_errors: list[str] = []
            detail_verified = False
            for probe_id in probe_ids:
                detail_url = f"https://apps.microsoft.com/detail/{probe_id}?hl=zh-CN&gl=CN"
                try:
                    detail_response = await collector.fetch(detail_url)
                    collector.parse_detail_page(
                        detail_response.text,
                        str(detail_response.url),
                        CollectedItem(source="microsoft", store_item_id=probe_id, name="", detail_url=detail_url),
                    )
                    probe_meta = {"detail_channel_success": True, "detail_channel_error": None}
                    detail_verified = True
                    break
                except SourceHTTPError as exc:
                    detail_errors.append(str(exc))
                    if exc.status_code == 404:
                        continue
                    break
                except CollectorError as exc:
                    detail_errors.append(str(exc))
            if not detail_verified:
                probe_meta = {
                    "detail_channel_success": False,
                    "detail_channel_error": "; ".join(detail_errors[-2:]),
                }
            items = list(merged.values())
            status = response.status_code
        else:
            raise CollectorError(f"unsupported probe source: {source}")
    # Pure network round-trip time: excludes throttle waits, retry backoff
    # and robots.txt fetches. Wall-clock once ballooned to 60+ minutes when a
    # probe overlapped a full crawl on the same throttle lock, and that bogus
    # number became the panel's "P95 latency".
    latency_ms = collector.network_time_seconds * 1000
    if not items and source != "microsoft":
        # displaycatalog probe: a well-formed response with zero records is a
        # healthy API (both sample ids can legitimately vanish from the
        # catalog); malformed payloads already raised in the branch above.
        raise CollectorError("business probe parsed no software records")
    return status, len(items), latency_ms, probe_meta


def probe_total_timeout(source: str, settings: Settings, traffic_policy: dict[str, Any] | None = None) -> float:
    """Total wall time includes polite waits; per-request network timeouts stay unchanged."""
    configured = settings.source_health_probe_timeout_seconds
    if source != "yingyongbao":
        return configured
    rpm = float((traffic_policy or {}).get("rpm_limit") or 0)
    gap = max(30.0, settings.yingyongbao_request_delay_seconds, 60.0 / rpm if rpm > 0 else 0)
    # One robots request and one detail request, each potentially preceded
    # by the shared pacing wait. Keep room for two network deadlines + DB work.
    return max(configured, 2 * (gap + settings.request_timeout_seconds) + 20.0)


async def run_source_probe(source: str, *, manual: bool = False) -> ProbeResult:
    from app.db import SessionLocal

    settings = get_settings()
    if source not in COLLECTOR_TYPES:
        raise ValueError(f"unknown source: {source}")
    if source == "yingyongbao" and settings.yingyongbao_manual_import_only:
        return ProbeResult(source, False, "disabled", None, None, 0, "manual import only", None)
    owner = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
    async with SessionLocal() as session:
        state = await ensure_source_state(session, source, settings)
        now = utcnow()
        if not manual:
            if state.health_status in {SourceHealthStatus.DISABLED, SourceHealthStatus.MAINTENANCE}:
                return ProbeResult(source, False, state.health_status.value, state.last_http_status, None, 0, "probe disabled", state.next_probe_at)
            next_probe = ensure_utc(state.next_probe_at)
            if next_probe and next_probe > now:
                return ProbeResult(source, False, state.health_status.value, state.last_http_status, None, 0, "probe not due", state.next_probe_at)
        lease_expires = ensure_utc(state.probe_lease_expires_at)
        if lease_expires and lease_expires > now and state.probe_lease_owner != owner:
            return ProbeResult(source, False, state.health_status.value, state.last_http_status, None, 0, "probe already running", state.next_probe_at)
        state.probe_lease_owner = owner
        traffic_policy = {
            "rpm_limit": max(0.1, state.current_rpm_limit or state.base_rpm_limit),
            "max_concurrency": 1,
            "health_status": state.health_status.value,
        }
        total_timeout = probe_total_timeout(source, settings, traffic_policy)
        state.probe_lease_expires_at = now + timedelta(seconds=max(60, total_timeout + 30))
        await session.commit()

    latency_ms: float | None = None
    try:
        status_code, records, latency_ms, probe_meta = await asyncio.wait_for(
            _probe_once(source, traffic_policy, settings), timeout=total_timeout
        )
        async with SessionLocal() as session:
            state = await ensure_source_state(session, source, settings)
            await record_source_success(
                session,
                state,
                probe_type=SourceProbeType.MANUAL if manual else SourceProbeType.BUSINESS,
                http_status=status_code,
                latency_ms=latency_ms,
                parsed_records=records,
                parser_available=not (source == "microsoft" and probe_meta.get("detail_channel_success") is False),
                settings=settings,
                metadata={"manual": manual, **probe_meta},
            )
            state.probe_lease_owner = None
            state.probe_lease_expires_at = None
            await session.commit()
            return ProbeResult(
                source,
                True,
                state.health_status.value,
                status_code,
                latency_ms,
                records,
                None,
                state.next_probe_at,
                detail_channel_success=probe_meta.get("detail_channel_success"),
                detail_channel_error=probe_meta.get("detail_channel_error"),
            )
    except Exception as exc:
        if latency_ms is None:
            latency_ms = None
        async with SessionLocal() as session:
            state = await ensure_source_state(session, source, settings)
            await record_source_failure(
                session,
                state,
                exc,
                probe_type=SourceProbeType.MANUAL if manual else SourceProbeType.BUSINESS,
                latency_ms=latency_ms,
                settings=settings,
                metadata={"manual": manual},
            )
            state.probe_lease_owner = None
            state.probe_lease_expires_at = None
            await session.commit()
            return ProbeResult(source, False, state.health_status.value, state.last_http_status, latency_ms, 0, format_source_error(exc), state.next_probe_at)


async def source_health_snapshot(session: AsyncSession, source: str, *, hours: int = 24) -> dict[str, Any]:
    state = await ensure_source_state(session, source)
    cutoff = utcnow() - timedelta(hours=max(1, min(hours, 24 * 30)))
    samples = list(
        (
            await session.scalars(
                select(SourceHealthSample)
                .where(SourceHealthSample.source == source, SourceHealthSample.created_at >= cutoff)
                .order_by(desc(SourceHealthSample.created_at))
                .limit(2000)
            )
        ).all()
    )
    total = len(samples)
    successful = sum(1 for row in samples if row.success)
    latencies = sorted(row.latency_ms for row in samples if row.latency_ms is not None)
    p95 = latencies[min(len(latencies) - 1, math.ceil(len(latencies) * 0.95) - 1)] if latencies else None
    return {
        "state": state,
        "window_hours": hours,
        "sample_count": total,
        "success_rate": round(successful / total * 100, 2) if total else None,
        "p50_latency_ms": latencies[len(latencies) // 2] if latencies else None,
        "p95_latency_ms": p95,
        "http_429_count": sum(1 for row in samples if row.http_status == 429),
        "http_403_count": sum(1 for row in samples if row.http_status == 403),
        "http_5xx_count": sum(1 for row in samples if row.http_status and 500 <= row.http_status <= 599),
        "parser_failure_count": sum(1 for row in samples if row.parser_available is False),
    }
