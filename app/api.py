from __future__ import annotations

import asyncio
import csv
import io
import json
import os
import re
import secrets
import socket
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, Literal
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, delete, desc, false, func, not_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from app.config import Settings, get_settings
from app.db import get_session
from app.models import (
    ApiKey,
    ApiKeyRateWindow,
    ApiRequestLog,
    AuditLog,
    ChannelType,
    CrawlRun,
    CrawlStatus,
    DiscoveryEvent,
    YingyongbaoDiscovery,
    EmailReportLog,
    EmailReportSettings,
    EventType,
    LoginAttempt,
    MonitoringCheck,
    MonitorEvent,
    NotificationChannel,
    NotificationHiddenRecord,
    NotificationOutbox,
    NotificationStatus,
    SoftwareEntity,
    SoftwareLibraryItem,
    ServiceHeartbeat,
    SourceHealthEvent,
    SourceHealthSample,
    SourceHealthStatus,
    SourceState,
    StoreListing,
    TargetedWatchEntry,
    TargetedWatchMatch,
    VersionChangeCandidate,
    User,
    UserRole,
    WatchRule,
    Workspace,
)
from app.collectors.qihoo360 import APPID_RE
from app.schemas import (
    ApiKeyCreate,
    ApiKeyCreated,
    ApiKeyOut,
    ApiKeyUsageOut,
    ApiRequestLogOut,
    ApiRequestLogPage,
    AuditLogOut,
    TargetedWatchEntryOut,
    TargetedWatchImportIn,
    TargetedWatchImportOut,
    TargetedWatchMatchOut,
    ChangePasswordIn,
    CrawlRunOut,
    DashboardStats,
    EmailReportLogOut,
    EmailReportSendNow,
    EmailReportSettingsOut,
    EmailReportSettingsUpdate,
    EventOut,
    ListingOut,
    LoginIn,
    MeOut,
    NotificationChannelCreate,
    NotificationChannelOut,
    NotificationChannelUpdate,
    NotificationOut,
    SoftwareOut,
    SourceCooldownIn,
    SourceHealthEventOut,
    SourceHealthSampleOut,
    SourceModeIn,
    SourcePolicyUpdate,
    SourceStateOut,
    TeamUserCreate,
    TeamUserUpdate,
    UserOut,
    WatchRuleCreate,
    WatchRuleOut,
    WatchRuleUpdate,
    WorkspaceOut,
)
from app.security import (
    COOKIE_NAME,
    CSRF_COOKIE_NAME,
    create_access_token,
    decrypt_secret,
    encrypt_secret,
    generate_csrf_token,
    get_current_user,
    hash_api_key,
    hash_password,
    require_csrf,
    require_role,
    verify_password,
)
from app.services import targeted_watch
from app.services.audit import write_audit
from app.services.history_visibility import hide_workspace_history, restore_workspace_history
from app.services.api_access import can_manage_shared_runtime, can_view_anonymous_logs, key_management_permissions, lock_key_operator, require_key_management_access
from app.services.collector_runner import _lease_owner_alive, make_lease_owner, run_collector
from app.services.email_report import run_report_and_record
from app.services.normalization import like_escape
from app.services.source_health import (
    ensure_source_state,
    force_half_open,
    manual_cooldown,
    run_source_probe,
    set_source_mode,
    source_health_snapshot,
    update_source_policy,
)
from app.source_registry import ACTIVE_SOURCE_KEYS, ACTIVE_SOURCES, active_source_short_names
from app.services.notifications import send_channel_config, send_test_notifications, test_payload

from app.timeutil import ensure_utc, utcnow

router = APIRouter(prefix="/api/v1")


def _notification_scope(user: User):
    return or_(NotificationOutbox.workspace_id == user.workspace_id, NotificationOutbox.workspace_id.is_(None))


def _validate_channel_config(channel_type: ChannelType, config: dict[str, Any]) -> dict[str, Any]:
    clean = {str(key): value for key, value in config.items() if value is not None}
    required = {
        ChannelType.FEISHU: ["webhook_url"],
        ChannelType.TELEGRAM: ["bot_token", "chat_id"],
        ChannelType.NTFY: ["topic"],
        ChannelType.WEBHOOK: ["url"],
    }[channel_type]
    missing = [field for field in required if not str(clean.get(field) or "").strip()]
    if missing:
        raise HTTPException(status_code=422, detail=f"缺少通知配置：{', '.join(missing)}")
    for key in ("webhook_url", "url", "server_url"):
        value = clean.get(key)
        if value and urlparse(str(value)).scheme not in {"http", "https"}:
            raise HTTPException(status_code=422, detail=f"{key} 必须是 http/https 地址")
    return clean


def _safe_csv_cell(value: Any) -> Any:
    """Neutralize spreadsheet formula injection in exported cells.

    Listing names/publishers/descriptions are scraped from store pages, so a
    value starting with =, +, - or @ would execute as a formula when the export
    is opened in Excel/WPS. Mirrors library_api.safe_csv_cell.
    """
    if isinstance(value, str) and value.lstrip(" \t\r\n").startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def _mask(value: str | None, keep: int = 5) -> str:
    if not value:
        return ""
    if len(value) <= keep:
        return "•" * len(value)
    return "•" * min(10, len(value) - keep) + value[-keep:]


def _channel_hint(channel: NotificationChannel, settings: Settings) -> dict[str, Any]:
    try:
        config = json.loads(decrypt_secret(channel.config_encrypted, settings))
    except Exception:
        return {"status": "unreadable"}
    if channel.channel_type == ChannelType.FEISHU:
        return {"endpoint": urlparse(config.get("webhook_url", "")).netloc, "secret": bool(config.get("secret"))}
    if channel.channel_type == ChannelType.TELEGRAM:
        return {"chat_id": str(config.get("chat_id", "")), "bot_token": _mask(str(config.get("bot_token", "")))}
    if channel.channel_type == ChannelType.NTFY:
        return {"server": config.get("server_url", "https://ntfy.sh"), "topic": config.get("topic", "")}
    return {"endpoint": urlparse(config.get("url", "")).netloc, "auth": bool(config.get("bearer_token"))}


@router.get("/health")
async def health(settings: Settings = Depends(get_settings)) -> dict[str, object]:
    now = utcnow()
    return {
        "status": "ok",
        "version": settings.app_version,
        "environment": settings.environment,
        "notifications_enabled": settings.notifications_enabled,
        # Explicit clock fields help diagnose host/container skew during ops.
        "server_time_utc": now.isoformat().replace("+00:00", "Z"),
        "server_unix": int(now.timestamp()),
    }


@router.get("/ready")
async def ready(session: AsyncSession = Depends(get_session)) -> dict[str, object]:
    await session.scalar(select(func.count()).select_from(Workspace))
    now = utcnow()
    return {
        "status": "ready",
        "server_time_utc": now.isoformat().replace("+00:00", "Z"),
        "server_unix": int(now.timestamp()),
    }


def _dummy_password_hash() -> str:
    """Lazily-built argon2 hash for unknown emails (constant-time guard)."""
    cached = getattr(_dummy_password_hash, "value", None)
    if cached is None:
        cached = hash_password(secrets.token_urlsafe(24))
        _dummy_password_hash.value = cached
    return cached


@router.post("/auth/login", response_model=MeOut)
async def login(
    data: LoginIn,
    response: Response,
    request: Request,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> MeOut:
    email = data.email.lower().strip()
    client_ip = request.client.host if request.client else "unknown"
    window_start = utcnow() - timedelta(seconds=settings.login_window_seconds)
    # Shared DB-backed ledger: counts failures across all API workers.
    attempt_count = int(
        await session.scalar(
            select(func.count())
            .select_from(LoginAttempt)
            .where(
                LoginAttempt.client_ip == client_ip,
                LoginAttempt.email == email,
                LoginAttempt.created_at >= window_start,
            )
        )
        or 0
    )
    if attempt_count >= settings.login_max_attempts:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="登录尝试过多，请稍后再试")
    users = list((await session.scalars(select(User).where(User.email == email, User.is_active.is_(True)))).all())
    if len(users) != 1:
        # Constant-time user-enumeration guard: verify against a dummy hash so
        # unknown emails take the same argon2 path as real accounts.
        verify_password(data.password, _dummy_password_hash())
        session.add(LoginAttempt(client_ip=client_ip, email=email))
        await session.execute(delete(LoginAttempt).where(LoginAttempt.created_at < window_start))
        await write_audit(
            session,
            action="auth.login_failed",
            user=None,
            request=request,
            resource_type="auth",
            metadata={"email": email, "client_ip": client_ip},
        )
        await session.commit()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="邮箱或密码错误")
    if not verify_password(data.password, users[0].password_hash):
        session.add(LoginAttempt(client_ip=client_ip, email=email))
        await session.execute(delete(LoginAttempt).where(LoginAttempt.created_at < window_start))
        await write_audit(
            session,
            action="auth.login_failed",
            user=None,
            request=request,
            resource_type="auth",
            metadata={"email": email, "client_ip": client_ip},
        )
        await session.commit()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="邮箱或密码错误")
    user = users[0]
    await session.execute(delete(LoginAttempt).where(LoginAttempt.client_ip == client_ip, LoginAttempt.email == email))
    workspace = await session.get(Workspace, user.workspace_id)
    if workspace is None or not workspace.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="工作区已停用")
    user.last_login_at = utcnow()
    csrf = generate_csrf_token()
    token = create_access_token(user, settings)
    response.set_cookie(
        COOKIE_NAME,
        token,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
        max_age=settings.access_token_minutes * 60,
        domain=settings.cookie_domain or None,
        path=request.scope.get("root_path", "") or "/",
    )
    response.set_cookie(
        CSRF_COOKIE_NAME,
        csrf,
        httponly=False,
        secure=settings.cookie_secure,
        samesite="lax",
        max_age=settings.access_token_minutes * 60,
        domain=settings.cookie_domain or None,
        path=request.scope.get("root_path", "") or "/",
    )
    await write_audit(session, action="auth.login", user=user, request=request)
    await session.commit()
    return MeOut(user=UserOut.model_validate(user), workspace=WorkspaceOut.model_validate(workspace), csrf_token=csrf)


@router.post("/auth/logout")
async def logout(
    response: Response,
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> dict[str, str]:
    response.delete_cookie(COOKIE_NAME, domain=settings.cookie_domain or None, path=request.scope.get("root_path", "") or "/")
    response.delete_cookie(CSRF_COOKIE_NAME, domain=settings.cookie_domain or None, path=request.scope.get("root_path", "") or "/")
    await write_audit(session, action="auth.logout", user=user, request=request)
    await session.commit()
    return {"status": "logged_out"}


@router.post("/auth/change-password")
async def change_password(
    data: ChangePasswordIn,
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
) -> dict[str, str]:
    # Authentication owns a separate session; mutate the row attached to the
    # route's committing session rather than silently losing the password edit.
    row = await session.get(User, user.id)
    if row is None or not verify_password(data.current_password, row.password_hash):
        raise HTTPException(status_code=400, detail="当前密码不正确")
    if data.current_password == data.new_password:
        raise HTTPException(status_code=400, detail="新密码不能与当前密码相同")
    row.password_hash = hash_password(data.new_password)
    row.token_version = (row.token_version or 0) + 1
    await write_audit(session, action="auth.password_changed", user=user, request=request, resource_type="user", resource_id=user.id)
    await session.commit()
    return {"status": "password_changed"}


@router.get("/auth/me", response_model=MeOut)
async def me(
    request: Request,
    response: Response,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> MeOut:
    workspace = await session.get(Workspace, user.workspace_id)
    if workspace is None:
        raise HTTPException(status_code=404, detail="工作区不存在")
    csrf = generate_csrf_token()
    response.set_cookie(
        CSRF_COOKIE_NAME,
        csrf,
        httponly=False,
        secure=settings.cookie_secure,
        samesite="lax",
        max_age=settings.access_token_minutes * 60,
        domain=settings.cookie_domain or None,
        path=request.scope.get("root_path", "") or "/",
    )
    return MeOut(user=UserOut.model_validate(user), workspace=WorkspaceOut.model_validate(workspace), csrf_token=csrf)


def _display_timezone(settings: Settings):
    """Display/calendar zone for day bucketing; falls back to UTC if invalid."""
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        return ZoneInfo(settings.app_timezone)
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc


@router.get("/dashboard/stats", response_model=DashboardStats)
async def dashboard_stats(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> DashboardStats:
    now = utcnow()
    # "Today" is the operator's calendar day (APP_TIMEZONE, default
    # Asia/Shanghai), not the UTC day: the app stores timestamps in UTC and the
    # containers/PostgreSQL run in UTC, so events written between 16:00Z–24:00Z
    # (00:00–08:00 Beijing) must count as "today". Day bucketing is done in
    # Python with an explicit zone — func.date() would follow the DB session tz
    # (UTC here) and shift the chart by one bar.
    local_tz = _display_timezone(settings)
    local_now = datetime.now(local_tz)
    today = local_now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    seven_days = today - timedelta(days=6)
    fourteen_days = today - timedelta(days=13)

    total_software = int(
        await session.scalar(
            select(func.count(func.distinct(StoreListing.software_id)))
            .select_from(StoreListing)
            .where(StoreListing.is_active.is_(True), StoreListing.source.in_(ACTIVE_SOURCE_KEYS))
        )
        or 0
    )
    total_listings = int(
        await session.scalar(
            select(func.count()).select_from(StoreListing).where(
                StoreListing.is_active.is_(True), StoreListing.source.in_(ACTIVE_SOURCE_KEYS)
            )
        )
        or 0
    )
    new_today = int(
        await session.scalar(
            select(func.count())
            .select_from(DiscoveryEvent)
            .join(DiscoveryEvent.listing)
            .where(
                DiscoveryEvent.event_type == EventType.STORE_FIRST_SEEN,
                DiscoveryEvent.created_at >= today,
                StoreListing.source.in_(ACTIVE_SOURCE_KEYS),
            )
        )
        or 0
    )
    updates_today = int(
        await session.scalar(
            select(func.count())
            .select_from(DiscoveryEvent)
            .join(DiscoveryEvent.listing)
            .where(
                DiscoveryEvent.event_type == EventType.STORE_VERSION_CHANGED,
                DiscoveryEvent.created_at >= today,
                StoreListing.source.in_(ACTIVE_SOURCE_KEYS),
            )
        )
        or 0
    )
    events_7d = int(
        await session.scalar(
            select(func.count())
            .select_from(DiscoveryEvent)
            .join(DiscoveryEvent.listing)
            .where(
                DiscoveryEvent.created_at >= seven_days,
                StoreListing.source.in_(ACTIVE_SOURCE_KEYS),
            )
        )
        or 0
    )
    pending = int(
        await session.scalar(
            select(func.count()).select_from(NotificationOutbox).where(
                _notification_scope(user),
                NotificationOutbox.status.in_([NotificationStatus.PENDING, NotificationStatus.SENDING, NotificationStatus.RETRY]),
            )
        )
        or 0
    )
    sent = int(
        await session.scalar(
            select(func.count()).select_from(NotificationOutbox).where(
                _notification_scope(user), NotificationOutbox.status == NotificationStatus.SENT
            )
        )
        or 0
    )
    dead = int(
        await session.scalar(
            select(func.count()).select_from(NotificationOutbox).where(
                _notification_scope(user), NotificationOutbox.status == NotificationStatus.DEAD
            )
        )
        or 0
    )
    success_rate = round((sent / (sent + dead) * 100), 1) if sent + dead else 100.0
    source_states = list(
        (
            await session.scalars(
                select(SourceState).where(SourceState.source.in_(ACTIVE_SOURCE_KEYS))
            )
        ).all()
    )
    active_cutoff = now - timedelta(days=2)
    active_sources = sum(
        1
        for row in source_states
        if row.source in ACTIVE_SOURCE_KEYS
        and (last_success := ensure_utc(row.last_success_at)) is not None
        and last_success >= active_cutoff
    )

    rows = (
        await session.execute(
            select(DiscoveryEvent.created_at, DiscoveryEvent.event_type)
            .join(DiscoveryEvent.listing)
            .where(
                DiscoveryEvent.created_at >= fourteen_days,
                StoreListing.source.in_(ACTIVE_SOURCE_KEYS),
            )
        )
    ).all()
    trend_map: dict[str, dict[str, Any]] = {}
    local_today = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    for day_offset in range(14):
        day = (local_today + timedelta(days=day_offset - 13)).date().isoformat()
        trend_map[day] = {"date": day, "new": 0, "updates": 0, "other": 0}
    for created_at, event_type in rows:
        stamp = ensure_utc(created_at)
        if stamp is None:
            continue
        day = stamp.astimezone(local_tz).date().isoformat()
        target = trend_map.setdefault(day, {"date": day, "new": 0, "updates": 0, "other": 0})
        value = event_type.value if hasattr(event_type, "value") else str(event_type)
        if value == EventType.STORE_FIRST_SEEN.value:
            target["new"] += 1
        elif value == EventType.STORE_VERSION_CHANGED.value:
            target["updates"] += 1
        else:
            target["other"] += 1

    source_rows = (
        await session.execute(
            select(StoreListing.source, func.count(StoreListing.id))
            .where(StoreListing.is_active.is_(True), StoreListing.source.in_(ACTIVE_SOURCE_KEYS))
            .group_by(StoreListing.source)
            .order_by(desc(func.count(StoreListing.id)))
        )
    ).all()
    category_rows = (
        await session.execute(
            select(StoreListing.category, func.count(StoreListing.id))
            .where(
                StoreListing.category.is_not(None), StoreListing.category != "",
                StoreListing.is_active.is_(True), StoreListing.source.in_(ACTIVE_SOURCE_KEYS),
            )
            .group_by(StoreListing.category)
            .order_by(desc(func.count(StoreListing.id)))
            .limit(8)
        )
    ).all()
    return DashboardStats(
        total_software=total_software,
        total_listings=total_listings,
        new_today=new_today,
        updates_today=updates_today,
        events_7d=events_7d,
        notifications_pending=pending,
        notification_success_rate=success_rate,
        active_sources=active_sources,
        source_total=len(ACTIVE_SOURCE_KEYS),
        trend=list(trend_map.values()),
        source_breakdown=[{"source": source, "count": int(count)} for source, count in source_rows],
        top_categories=[{"category": category, "count": int(count)} for category, count in category_rows],
    )


@router.get("/discovery/status")
async def get_discovery_status(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    from app.services.discovery_status import discovery_status

    from app.services.runtime_monitoring import collect_notification_health

    result = await discovery_status(session, settings)
    delivery = await collect_notification_health(session, user, 24)
    notifier_seen = await session.scalar(select(func.max(ServiceHeartbeat.last_seen_at)).where(
        ServiceHeartbeat.service_name == "notifier", ServiceHeartbeat.exited_at.is_(None),
    ))
    result["delivery"] = {
        "notifier_fresh": bool(notifier_seen and ensure_utc(notifier_seen) >= utcnow() - timedelta(seconds=90)),
        "pending": delivery["pending"], "oldest_pending_age_seconds": delivery["oldest_pending_age_seconds"],
        "late_24h": delivery["delivery_over_60s"], "p95_seconds": delivery["delivery_latency_p95_seconds"],
        "sample_count": delivery["delivery_latency_sample_count"], "truncated": delivery["delivery_latency_truncated"],
    }
    return result


@router.get("/events", response_model=None)
async def list_events(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    source: str | None = None,
    event_type: str | None = None,
    q: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    important_only: bool = False,
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    include_retired: bool = False,
    include_dead: bool = False,
) -> list[dict[str, Any]]:
    # Store events (global discovery log) + monitor-library events (per-workspace),
    # merged into one timeline so the events page can filter and acknowledge both.
    store: list[dict[str, Any]] = []
    # Both halves are fetched from row 0 up to offset+limit and the OFFSET is
    # applied once, to the merged timeline. Pushing OFFSET into each half as
    # well (as this used to) skipped rows: page 2 asked each source for its own
    # rows 100-200 and then sliced [100:200] off the 200-row merge, so the real
    # rows 100-200 of the combined feed were never returned.
    important_only = important_only and event_type != EventType.STORE_METADATA_CHANGED.value
    window = offset + limit
    statement = (
        select(DiscoveryEvent)
        .options(selectinload(DiscoveryEvent.listing))
        .join(DiscoveryEvent.listing)
        # Duplicate-copy and verified-dead rows are deactivated on purpose;
        # their stale events only resurface as "detail page invalid" noise in
        # the feed. The canonical active row keeps the real signal.
        .where(StoreListing.is_active.is_(True))
        .order_by(desc(DiscoveryEvent.created_at), desc(DiscoveryEvent.id))
        .limit(window)
    )
    if not include_dead:
        # 详情已失效（detail_url_state == 'dead'）= detail_url 为空 且
        # store_item_id 是 APPID 形态（曾验证 404 下架）。只藏这些；无公开
        # 详情的占位条目（非 APPID）与正常条目保留。默认隐藏，传
        # include_dead=true 可回看。
        statement = statement.where(
            or_(
                and_(StoreListing.detail_url.is_not(None), StoreListing.detail_url != ""),
                not_(StoreListing.store_item_id.regexp_match(r"^(?:[0-9a-f]{32}|[0-9]+)$")),
            )
        )
    if important_only:
        statement = statement.where(
            DiscoveryEvent.event_type.in_(
                [
                    EventType.STORE_FIRST_SEEN,
                    EventType.STORE_VERSION_CHANGED,
                    EventType.STORE_DISAPPEARED,
                ]
            )
        )
    if not include_retired:
        statement = statement.where(StoreListing.source.in_(ACTIVE_SOURCE_KEYS))
    if source:
        statement = statement.where(StoreListing.source == source)
    if event_type:
        # DiscoveryEvent.event_type is an SQLAlchemy Enum column storing the
        # enum *name* (STORE_VERSION_CHANGED), while the API contract and the
        # frontend use the enum *value* (store_version_changed). Comparing the
        # raw string value against the column silently matches nothing, so the
        # events page's type filter always came back empty. Coerce through the
        # enum so the comparison uses the stored form.
        try:
            type_enum = EventType(event_type)
        except ValueError:
            type_enum = None
        if type_enum is not None:
            statement = statement.where(DiscoveryEvent.event_type == type_enum)
        else:
            statement = statement.where(false())
    if q:
        statement = statement.where(StoreListing.name.ilike(f"%{like_escape(q.strip())}%", escape="\\"))
    if since:
        statement = statement.where(DiscoveryEvent.created_at >= since)
    if until:
        statement = statement.where(DiscoveryEvent.created_at <= until)
    event_rows=(await session.scalars(statement)).all()
    source_metadata={}
    manual_ids=[row.id for row in event_rows if row.listing.source=='yingyongbao' and row.manual_import_id]
    for start in range(0,len(manual_ids),500):
        for event_id,metadata in (await session.execute(select(YingyongbaoDiscovery.event_id,
                YingyongbaoDiscovery.source_metadata).where(YingyongbaoDiscovery.event_id.in_(manual_ids[start:start+500])))).all():
            if metadata:source_metadata[event_id]=metadata
    for row in event_rows:
        metadata=source_metadata.get(row.id)
        source_fields={'source_status':metadata.get('source_status'),'source_page_type':metadata.get('page_type'),
            'source_identifier_kind':metadata.get('identifier_kind'),'discovery_source_metadata':metadata} if metadata else {}
        store.append(
            {
                "kind": "store",
                "id": row.id,
                "event_type": row.event_type,
                "old_version": row.old_version,
                "new_version": row.new_version,
                "changed_fields": row.changed_fields,
                "manual_import_id": row.manual_import_id,
                "created_at": row.created_at,
                **source_fields,
                "listing": {
                    "id": row.listing.id,
                    "name": row.listing.name,
                    "store_item_id": row.listing.store_item_id,
                    "huajun_mappings": row.listing.huajun_mappings,
                    "publisher_claimed": row.listing.publisher_claimed,
                    "version_claimed": row.listing.version_claimed,
                    "source": row.listing.source,
                    "category": row.listing.category,
                    "icon_url": row.listing.icon_url,
                    "detail_url": row.listing.detail_url,
                    "first_seen_at": row.listing.first_seen_at,
                    "detail_verified_at": row.listing.detail_verified_at,
                    "detail_url_state": (
                        "live"
                        if row.listing.detail_url
                        else ("dead" if APPID_RE.fullmatch(row.listing.store_item_id) else "placeholder")
                    ),
                },
            }
        )

    monitor: list[dict[str, Any]] = []
    if important_only:
        monitor_event_types = ["library_version_changed", "review_pending"]
    elif not event_type or event_type.startswith("library_"):
        monitor_event_types = None
    else:
        monitor_event_types = []
    if monitor_event_types is None or monitor_event_types:
        monitor_stmt = (
            select(
                MonitorEvent,
                SoftwareLibraryItem.name,
                SoftwareLibraryItem.publisher,
                MonitoringCheck.acknowledged_at,
                MonitoringCheck.acknowledged_by,
            )
            .join(SoftwareLibraryItem, SoftwareLibraryItem.id == MonitorEvent.library_item_id)
            .join(MonitoringCheck, MonitoringCheck.id == MonitorEvent.check_id)
            .where(MonitorEvent.workspace_id == user.workspace_id)
            .order_by(desc(MonitorEvent.created_at), desc(MonitorEvent.id))
            .limit(window)
        )
        if event_type:
            monitor_stmt = monitor_stmt.where(MonitorEvent.event_type == event_type)
        if monitor_event_types:
            monitor_stmt = monitor_stmt.where(MonitorEvent.event_type.in_(monitor_event_types))
        if q:
            monitor_stmt = monitor_stmt.where(
                SoftwareLibraryItem.name.ilike(f"%{like_escape(q.strip())}%", escape="\\")
            )
        if since:
            monitor_stmt = monitor_stmt.where(MonitorEvent.created_at >= since)
        if until:
            monitor_stmt = monitor_stmt.where(MonitorEvent.created_at <= until)
        for row in (await session.execute(monitor_stmt)).all():
            monitor.append(
                {
                    "kind": "monitor",
                    "id": row[0].id,
                    "event_type": row[0].event_type,
                    "old_version": row[0].old_version,
                    "new_version": row[0].new_version,
                    "created_at": row[0].created_at,
                    "confidence": row[0].confidence,
                    "check_id": row[0].check_id,
                    "acknowledged_at": row[3],
                    "acknowledged_by": row[4],
                    "item": {"name": row[1], "publisher": row[2]},
                }
            )

    merged = sorted(store + monitor, key=lambda e: (ensure_utc(e["created_at"]), e["id"], e["kind"]), reverse=True)
    return merged[offset : offset + limit]


@router.get("/version-candidates", response_model=None)
async def list_version_candidates(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    source: str | None = None,
    status_filter: str | None = Query(default=None, alias="status"),
    limit: int = Query(100, ge=1, le=500),
) -> list[dict[str, Any]]:
    """Expose unresolved catalog version evidence so a quiet feed is explainable."""
    del user
    statement = (
        select(VersionChangeCandidate, StoreListing.name, StoreListing.store_item_id)
        .join(StoreListing, StoreListing.id == VersionChangeCandidate.listing_id)
        .where(
            StoreListing.is_active.is_(True),
            StoreListing.source.in_(ACTIVE_SOURCE_KEYS),
            VersionChangeCandidate.status.in_(["pending", "conflict"]),
        )
        .order_by(VersionChangeCandidate.pending_since.asc().nullsfirst(), VersionChangeCandidate.first_observed_at.asc())
        .limit(limit)
    )
    if source:
        if source not in ACTIVE_SOURCE_KEYS:
            raise HTTPException(404, "未知或已下线的数据源")
        statement = statement.where(VersionChangeCandidate.source == source)
    if status_filter:
        if status_filter not in {"pending", "conflict"}:
            raise HTTPException(422, "status 只能是 pending 或 conflict")
        statement = statement.where(VersionChangeCandidate.status == status_filter)
    now = utcnow()
    rows = (await session.execute(statement)).all()
    return [
        {
            "id": row[0].id,
            "source": row[0].source,
            "listing_id": row[0].listing_id,
            "store_item_id": row[2],
            "name": row[1],
            "old_version": row[0].old_version,
            "candidate_version": row[0].candidate_version,
            "status": row[0].status,
            "first_observed_at": row[0].first_observed_at,
            "last_observed_at": row[0].last_observed_at,
            "pending_since": row[0].pending_since,
            "age_hours": round(max(0.0, (now - ensure_utc(row[0].pending_since or row[0].first_observed_at)).total_seconds() / 3600), 1),
            "observation_count": row[0].observation_count,
            "detail_observation_count": row[0].detail_observation_count,
            "matching_detail_count": row[0].matching_detail_count,
            "conflict_count": row[0].conflict_count,
            "resolution_reason": row[0].resolution_reason,
        }
        for row in rows
    ]


def _detail_state_condition(detail_state: str):
    """SQL predicate for detail_state that mirrors schemas._APPID_RE exactly.

    _APPID_RE (== source_patterns.APPID_RE) fullmatch: all (ASCII) digits, or
    exactly 32 lowercase hex chars. With no detail_url such sids are "dead"
    (detail page candidate verified 404); anything else is a "placeholder"
    featured-slot entry. Built from REPLACE/LENGTH so the same predicate runs
    on SQLite (dev) and PostgreSQL (prod); /listings and /listings/export must
    share it or the CSV and the UI badges disagree.
    """
    sid = StoreListing.store_item_id
    digits_stripped = sid
    for char in "0123456789":
        digits_stripped = func.replace(digits_stripped, char, "")
    hex_stripped = func.lower(sid)
    for char in "0123456789abcdef":
        hex_stripped = func.replace(hex_stripped, char, "")
    appid_like = or_(
        and_(func.length(sid) >= 1, digits_stripped == ""),
        and_(func.length(sid) == 32, func.lower(sid) == sid, hex_stripped == ""),
    )
    no_detail = or_(StoreListing.detail_url.is_(None), StoreListing.detail_url == "")
    if detail_state == "live":
        return and_(StoreListing.detail_url.is_not(None), StoreListing.detail_url != "")
    if detail_state == "dead":
        return and_(no_detail, appid_like)
    return and_(no_detail, not_(appid_like))


@router.get("/listings", response_model=list[ListingOut])
async def list_listings(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    source: str | None = None,
    q: str | None = None,
    category: str | None = None,
    active: bool | None = None,
    detail_state: Literal["live", "dead", "placeholder"] | None = None,
    include_retired: bool = False,
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
) -> list[StoreListing]:
    del user
    statement = select(StoreListing).order_by(desc(StoreListing.last_seen_at), StoreListing.id).offset(offset).limit(limit)
    if not include_retired:
        statement = statement.where(StoreListing.source.in_(ACTIVE_SOURCE_KEYS))
    if source:
        statement = statement.where(StoreListing.source == source)
    if q:
        statement = statement.where(or_(StoreListing.name.ilike(f"%{like_escape(q.strip())}%", escape="\\"), StoreListing.publisher_claimed.ilike(f"%{like_escape(q.strip())}%", escape="\\")))
    if category:
        statement = statement.where(StoreListing.category == category)
    if active is not None:
        statement = statement.where(StoreListing.is_active == active)
    if detail_state:
        statement = statement.where(_detail_state_condition(detail_state))
    return list((await session.scalars(statement)).all())


@router.get("/listings/export", response_class=Response)
async def export_listings(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    source: str | None = None,
    q: str | None = None,
    active: bool | None = None,
    detail_state: Literal["live", "dead", "placeholder"] | None = None,
    dedup: bool | None = None,
    include_retired: bool = False,
    limit: Annotated[int, Query(ge=1, le=10000)] = 10000,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Response:
    """CSV export of listings (filtered like /listings) for offline review.

    Useful for triaging entries whose store detail page is dead (verified 404)
    without paging through the UI. Set dedup=true to collapse pure duplicate
    copies (same source + normalized name + version) into one row each. The
    export is bounded and paged with `limit` (default/maximum 10,000 scanned
    rows) and `offset`. Deduplication applies within each page, after filtering.
    The stable id tie-breaker prevents overlapping pages for equal timestamps.
    """
    del user
    # Project only CSV fields: raw_metadata/descriptions may be much larger
    # than the exported values and must not be loaded for every catalog row.
    statement = select(
        StoreListing.source, StoreListing.store_item_id, StoreListing.name,
        StoreListing.normalized_name, StoreListing.publisher_claimed,
        StoreListing.version_claimed, StoreListing.category, StoreListing.detail_url,
        StoreListing.is_active, StoreListing.first_seen_at, StoreListing.last_seen_at,
    ).order_by(desc(StoreListing.last_seen_at), StoreListing.id).offset(offset).limit(limit)
    if not include_retired:
        statement = statement.where(StoreListing.source.in_(ACTIVE_SOURCE_KEYS))
    if source:
        statement = statement.where(StoreListing.source == source)
    if q:
        statement = statement.where(or_(StoreListing.name.ilike(f"%{like_escape(q.strip())}%", escape="\\"), StoreListing.publisher_claimed.ilike(f"%{like_escape(q.strip())}%", escape="\\")))
    if active is not None:
        # 与 /listings 的 active 过滤保持一致，导出内容对应用户当前看到的表格。
        statement = statement.where(StoreListing.is_active == active)
    if detail_state:
        statement = statement.where(_detail_state_condition(detail_state))
    try:
        async with asyncio.timeout(30):
            rows = list((await session.execute(statement)).all())
    except TimeoutError:
        raise HTTPException(status_code=503, detail="导出查询超时，请缩小筛选范围或分页重试") from None

    if dedup:
        # 同来源+归一化名称+版本一致的纯副本只保留最新一条
        seen: set[tuple[str, str, str]] = set()
        deduped = []
        for r in rows:
            key = (r.source, r.normalized_name or r.name, r.version_claimed or "")
            if key in seen:
                continue
            seen.add(key)
            deduped.append(r)
        rows = deduped

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["source", "store_item_id", "name", "publisher_claimed", "version_claimed", "category", "detail_url", "is_active", "first_seen_at", "last_seen_at"])
    for r in rows:
        writer.writerow([
            _safe_csv_cell(value)
            for value in [
                r.source, r.store_item_id, r.name, r.publisher_claimed, r.version_claimed,
                r.category, r.detail_url, r.is_active,
                r.first_seen_at.isoformat() if r.first_seen_at else "",
                r.last_seen_at.isoformat() if r.last_seen_at else "",
            ]
        ])
    return Response(
        content=buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="listings.csv"',
            "X-Export-Limit": str(limit),
            "X-Export-Offset": str(offset),
        },
    )


@router.get("/software", response_model=list[SoftwareOut])
async def list_software(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    q: str | None = None,
    include_retired: bool = False,
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
) -> list[SoftwareEntity]:
    del user
    statement = select(SoftwareEntity).order_by(desc(SoftwareEntity.last_seen_at), SoftwareEntity.id).offset(offset).limit(limit)
    if not include_retired:
        statement = statement.where(
            select(StoreListing.id).where(
                StoreListing.software_id == SoftwareEntity.id,
                StoreListing.source.in_(ACTIVE_SOURCE_KEYS),
            ).exists()
        )
    if q:
        statement = statement.where(SoftwareEntity.canonical_name.ilike(f"%{like_escape(q.strip())}%", escape="\\"))
    return list((await session.scalars(statement)).all())


@router.get("/crawl-runs", response_model=list[CrawlRunOut])
async def list_crawl_runs(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    source: str | None = None,
    include_retired: bool = False,
    limit: int = Query(50, ge=1, le=500),
) -> list[CrawlRun]:
    del user
    statement = select(CrawlRun).order_by(desc(CrawlRun.started_at), CrawlRun.id).limit(limit)
    if not include_retired:
        statement = statement.where(CrawlRun.source.in_(ACTIVE_SOURCE_KEYS))
    if source:
        statement = statement.where(CrawlRun.source == source)
    return list((await session.scalars(statement)).all())


@router.get("/source-states", response_model=list[SourceStateOut])
async def list_source_states(
    user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)
) -> list[SourceState]:
    del user
    for source in ACTIVE_SOURCE_KEYS:
        await ensure_source_state(session, source)
    await session.commit()
    statement = select(SourceState).where(SourceState.source.in_(ACTIVE_SOURCE_KEYS)).order_by(SourceState.source)
    return list((await session.scalars(statement)).all())


SOURCE_SHORT_NAMES = active_source_short_names()


@router.get("/sources")
async def list_catalog_sources(user: User = Depends(get_current_user)) -> dict[str, list[dict[str, str]]]:
    """Catalog source registry for the dashboard filter dropdowns.

    `store` lists active store collectors from the canonical source registry;
    `extended` adds the non-store sources offered by notification rules.
    """
    del user
    store = [
        {
            "key": definition.key,
            "name": definition.name,
            "short": definition.short_name,
        }
        for definition in ACTIVE_SOURCES
    ]
    return {
        "store": store,
        "extended": [
            *store,
            {"key": "custom_library", "name": "自定义监控库", "short": "库"},
        ],
    }


@router.get("/source-health/{source}/samples", response_model=list[SourceHealthSampleOut])
async def list_source_health_samples(
    source: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    hours: int = Query(24, ge=1, le=720),
    limit: int = Query(300, ge=1, le=2000),
) -> list[SourceHealthSample]:
    del user
    if source not in ACTIVE_SOURCE_KEYS:
        raise HTTPException(status_code=404, detail="未知或已下线的数据源")
    cutoff = utcnow() - timedelta(hours=hours)
    return list((await session.scalars(
        select(SourceHealthSample)
        .where(SourceHealthSample.source == source, SourceHealthSample.created_at >= cutoff)
        .order_by(desc(SourceHealthSample.created_at))
        .limit(limit)
    )).all())


@router.get("/source-health/{source}/events", response_model=list[SourceHealthEventOut])
async def list_source_health_events(
    source: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    limit: int = Query(100, ge=1, le=1000),
) -> list[SourceHealthEvent]:
    del user
    if source not in ACTIVE_SOURCE_KEYS:
        raise HTTPException(status_code=404, detail="未知或已下线的数据源")
    return list((await session.scalars(
        select(SourceHealthEvent).where(SourceHealthEvent.source == source).order_by(desc(SourceHealthEvent.created_at)).limit(limit)
    )).all())


@router.get("/source-health/{source}/summary")
async def get_source_health_summary(
    source: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    hours: int = Query(24, ge=1, le=720),
) -> dict[str, Any]:
    del user
    if source not in ACTIVE_SOURCE_KEYS:
        raise HTTPException(status_code=404, detail="未知或已下线的数据源")
    snapshot = await source_health_snapshot(session, source, hours=hours)
    state_row = snapshot.pop("state")
    return {**snapshot, "state": SourceStateOut.model_validate(state_row).model_dump(mode="json")}


@router.post("/source-health/{source}/probe")
async def probe_source_now(
    source: str,
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    if source not in ACTIVE_SOURCE_KEYS:
        raise HTTPException(status_code=404, detail="未知或已下线的数据源")
    await write_audit(session, action="source.probe_requested", user=user, request=request, resource_type="source", resource_id=source)
    await session.commit()
    result = await run_source_probe(source, manual=True)
    return {
        "source": result.source, "success": result.success, "state": result.state,
        "http_status": result.http_status, "latency_ms": result.latency_ms,
        "parsed_records": result.parsed_records, "error": result.error,
        "detail_channel_success": result.detail_channel_success,
        "detail_channel_error": result.detail_channel_error,
        "next_probe_at": result.next_probe_at.isoformat() if result.next_probe_at else None,
    }


@router.post("/source-health/{source}/cooldown", response_model=SourceStateOut)
async def cooldown_source(
    source: str,
    payload: SourceCooldownIn,
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
) -> SourceState:
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    if source not in ACTIVE_SOURCE_KEYS:
        raise HTTPException(status_code=404, detail="未知或已下线的数据源")
    row = await manual_cooldown(session, source, minutes=payload.minutes, reason=payload.reason)
    await write_audit(session, action="source.cooldown", user=user, request=request, resource_type="source", resource_id=source, metadata=payload.model_dump())
    await session.commit()
    await session.refresh(row)
    return row


@router.post("/source-health/{source}/half-open", response_model=SourceStateOut)
async def half_open_source(
    source: str,
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
) -> SourceState:
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    if source not in ACTIVE_SOURCE_KEYS:
        raise HTTPException(status_code=404, detail="未知或已下线的数据源")
    row = await force_half_open(session, source)
    await write_audit(session, action="source.half_open", user=user, request=request, resource_type="source", resource_id=source)
    await session.commit()
    await session.refresh(row)
    return row


@router.post("/source-health/{source}/mode/{mode}", response_model=SourceStateOut)
async def change_source_mode(
    source: str,
    mode: str,
    payload: SourceModeIn,
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
) -> SourceState:
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    if source not in ACTIVE_SOURCE_KEYS:
        raise HTTPException(status_code=404, detail="未知或已下线的数据源")
    mapping = {
        "enable": SourceHealthStatus.HEALTHY,
        "healthy": SourceHealthStatus.HEALTHY,
        "disable": SourceHealthStatus.DISABLED,
        "maintenance": SourceHealthStatus.MAINTENANCE,
    }
    if mode not in mapping:
        raise HTTPException(status_code=422, detail="mode 必须为 enable/disable/maintenance")
    row = await set_source_mode(session, source, mapping[mode], reason=payload.reason)
    await write_audit(session, action=f"source.mode.{mode}", user=user, request=request, resource_type="source", resource_id=source, metadata=payload.model_dump())
    await session.commit()
    await session.refresh(row)
    return row


@router.patch("/source-health/{source}/policy", response_model=SourceStateOut)
async def patch_source_policy(
    source: str,
    payload: SourcePolicyUpdate,
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
) -> SourceState:
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    if source not in ACTIVE_SOURCE_KEYS:
        raise HTTPException(status_code=404, detail="未知或已下线的数据源")
    changes = payload.model_dump(exclude_none=True)
    row = await update_source_policy(session, source, changes)
    await write_audit(session, action="source.policy_updated", user=user, request=request, resource_type="source", resource_id=source, metadata=changes)
    await session.commit()
    await session.refresh(row)
    return row


@router.get("/notifications", response_model=list[NotificationOut])
async def list_notifications(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    status_filter: NotificationStatus | None = Query(default=None, alias="status"),
    channel: str | None = None,
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    include_hidden: bool = False,
    hidden_only: bool = False,
    settings: Settings = Depends(get_settings),
) -> list[NotificationOutbox]:
    statement = (
        select(NotificationOutbox)
        .where(_notification_scope(user))
        .order_by(desc(NotificationOutbox.created_at), desc(NotificationOutbox.id))
        .offset(offset)
        .limit(limit)
    )
    hidden = select(NotificationHiddenRecord.notification_id).where(
        NotificationHiddenRecord.workspace_id == user.workspace_id,
    )
    if hidden_only:
        statement = statement.where(NotificationOutbox.id.in_(hidden),
                                    NotificationOutbox.status.in_([NotificationStatus.SENT, NotificationStatus.DEAD]))
    elif not include_hidden:
        # Requeued work must be visible while active, even when another
        # workspace has hidden the shared historical delivery.
        statement = statement.where(or_(
            NotificationOutbox.status.not_in([NotificationStatus.SENT, NotificationStatus.DEAD]),
            NotificationOutbox.id.not_in(hidden),
        ))
    if status_filter:
        statement = statement.where(NotificationOutbox.status == status_filter)
    if channel:
        statement = statement.where(NotificationOutbox.channel == channel)
    rows = list((await session.scalars(statement)).all())
    can_manage_shared = await can_manage_shared_runtime(session, user, settings)
    for row in rows:
        row.can_retry = user.role in {UserRole.OWNER, UserRole.ADMIN} and (
            row.workspace_id == user.workspace_id or can_manage_shared)
    if (include_hidden or hidden_only) and rows:
        hidden_ids = set((await session.scalars(hidden.where(NotificationHiddenRecord.notification_id.in_([r.id for r in rows])))).all())
        for row in rows:
            row.is_hidden = row.id in hidden_ids
    return rows


@router.post("/notifications/{notification_id}/hide", status_code=204)
async def hide_notification(
    notification_id: str,
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
) -> Response:
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    row = await session.scalar(select(NotificationOutbox).where(
        NotificationOutbox.id == notification_id, _notification_scope(user),
    ).with_for_update())
    if row is None:
        raise HTTPException(status_code=404, detail="通知不存在")
    if row.status not in {NotificationStatus.SENT, NotificationStatus.DEAD}:
        raise HTTPException(status_code=409, detail="只能隐藏已发送或已失败的通知")
    if await session.get(NotificationHiddenRecord, (user.workspace_id, notification_id)):
        raise HTTPException(status_code=404, detail="通知不存在")
    # Obtain a write lock and recheck the terminal state, including on SQLite
    # where SELECT FOR UPDATE alone is ignored.
    claimed = await session.execute(update(NotificationOutbox).where(
        NotificationOutbox.id == notification_id,
        _notification_scope(user),
        NotificationOutbox.status.in_([NotificationStatus.SENT, NotificationStatus.DEAD]),
    ).values(status=NotificationOutbox.status).execution_options(synchronize_session=False))
    if not claimed.rowcount:
        raise HTTPException(409, "通知状态已变化，请刷新后重试")
    session.add(NotificationHiddenRecord(workspace_id=user.workspace_id, notification_id=notification_id))
    try:
        await write_audit(session, action="notification.hidden", user=user, request=request,
                          resource_type="notification", resource_id=notification_id,
                          metadata={"status": row.status.value})
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(409, "通知已隐藏，请刷新列表") from None
    return Response(status_code=204)


@router.post("/notifications/{notification_id}/restore", status_code=204)
async def restore_notification(notification_id: str, request: Request,
                               user: User = Depends(require_csrf),
                               session: AsyncSession = Depends(get_session)) -> Response:
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(403, "需要管理员权限")
    result = await session.execute(delete(NotificationHiddenRecord).where(
        NotificationHiddenRecord.workspace_id == user.workspace_id,
        NotificationHiddenRecord.notification_id == notification_id,
    ))
    if not result.rowcount:
        raise HTTPException(404, "已隐藏的通知不存在")
    await write_audit(session, action="notification.restored", user=user, request=request,
                      resource_type="notification", resource_id=notification_id)
    await session.commit()
    return Response(status_code=204)


# Background crawl tasks are held by the loop while running; the set only keeps
# a strong reference so the task is not garbage-collected mid-collection.
_crawl_tasks: set[asyncio.Task] = set()


@router.post("/crawl/{source}", response_model=CrawlRunOut)
async def trigger_crawl(
    source: str,
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
) -> CrawlRunOut:
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    if source not in ACTIVE_SOURCE_KEYS:
        raise HTTPException(status_code=404, detail=f"未知或已下线的数据源：{source}")
    await write_audit(session, action="source.crawl_requested", user=user, request=request, resource_type="source", resource_id=source)
    await session.commit()
    # 预检查来源租约：持有者是存活进程时立即返回 skipped（与 run_collector 同逻辑），
    # 避免异步占位响应误导；检查与后台执行之间若有竞态，由租约机制在后台兜底。
    now = utcnow()
    state = await session.get(SourceState, source)
    lease_expires = ensure_utc(state.lease_expires_at) if state else None
    lease_owner = make_lease_owner()
    if (
        state is not None
        and lease_expires is not None
        and lease_expires > now
        and state.lease_owner != lease_owner
        # 三态探测：None（无法判定）不算死亡证据，保守放行到后台由
        # run_collector 的同款门兜底，绝不因探测失败误判可接管。
        and _lease_owner_alive(state.lease_owner) is not False
    ):
        return CrawlRunOut(
            id="",
            source=source,
            status=CrawlStatus.SKIPPED,
            started_at=now,
            finished_at=now,
            fetched_count=0,
            new_count=0,
            changed_count=0,
            error_count=0,
            message="该来源正在采集中（已有一轮采集在运行），稍后刷新即可看到结果",
            metadata_json={"lease_owner": state.lease_owner},
        )
    # 采集改为后台异步执行：单轮采集可能远超反向代理/隧道网关的响应超时
    # （Cloudflare 免费套餐 100s，超时返回 524）。立即返回 RUNNING 占位，
    # 真实结果落库后可刷新查看；并发触发由来源租约机制去重。
    task = asyncio.create_task(run_collector(source))
    _crawl_tasks.add(task)
    task.add_done_callback(_crawl_tasks.discard)
    return CrawlRunOut(
        id="",
        source=source,
        status=CrawlStatus.RUNNING,
        started_at=now,
        finished_at=None,
        fetched_count=0,
        new_count=0,
        changed_count=0,
        error_count=0,
        message="采集已在后台启动；完成后刷新页面查看结果",
        metadata_json={"async": True},
    )


@router.post("/notifications/test-environment")
async def test_environment_notifications(
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
) -> dict[str, str]:
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    result = await send_test_notifications()
    await write_audit(session, action="notification.environment_test", user=user, request=request, metadata=result)
    await session.commit()
    return result


@router.post("/notifications/{notification_id}/retry")
async def retry_notification(
    notification_id: str,
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> dict[str, str]:
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    row = await session.get(NotificationOutbox, notification_id)
    if row is None or (row.workspace_id not in {None, user.workspace_id}):
        raise HTTPException(status_code=404, detail="通知不存在")
    if row.workspace_id is None and not await can_manage_shared_runtime(session, user, settings):
        raise HTTPException(status_code=403, detail="仅部署工作区所有者可重试共享通知")
    result = await session.execute(update(NotificationOutbox).where(
        NotificationOutbox.id == notification_id,
        _notification_scope(user),
        NotificationOutbox.status.in_([NotificationStatus.DEAD, NotificationStatus.RETRY]),
    ).values(status=NotificationStatus.PENDING, next_attempt_at=utcnow(), last_error=None)
        .execution_options(synchronize_session=False))
    if not result.rowcount:
        raise HTTPException(status_code=409, detail="只有失败或等待重试的通知可以重试")
    # Reset only the caller's choice. Active records remain visible in every
    # workspace; other workspaces' preferences resume after delivery finishes.
    await session.execute(delete(NotificationHiddenRecord).where(
        NotificationHiddenRecord.notification_id == notification_id,
        NotificationHiddenRecord.workspace_id == user.workspace_id,
    ))
    await write_audit(session, action="notification.retry", user=user, request=request, resource_type="notification", resource_id=row.id)
    await session.commit()
    return {"status": "queued"}


@router.post("/source-states/{source}/reset-baseline")
async def reset_baseline(
    source: str,
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
) -> dict[str, str]:
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    if source not in ACTIVE_SOURCE_KEYS:
        raise HTTPException(status_code=404, detail=f"未知或已下线的数据源：{source}")
    state = await session.get(SourceState, source)
    if state is None:
        state = SourceState(source=source)
        session.add(state)
    state.baseline_completed_at = None
    await write_audit(session, action="source.baseline_reset", user=user, request=request, resource_type="source", resource_id=source)
    await session.commit()
    return {"status": "reset", "source": source}


@router.get("/channels", response_model=list[NotificationChannelOut])
async def list_channels(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> list[NotificationChannelOut]:
    rows = list(
        (
            await session.scalars(
                select(NotificationChannel)
                .where(NotificationChannel.workspace_id == user.workspace_id)
                .order_by(NotificationChannel.created_at)
            )
        ).all()
    )
    return [
        NotificationChannelOut(
            **{key: getattr(row, key) for key in NotificationChannelOut.model_fields if key != "config_hint"},
            config_hint=_channel_hint(row, settings),
        )
        for row in rows
    ]


@router.post("/channels", response_model=NotificationChannelOut)
async def create_channel(
    data: NotificationChannelCreate,
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> NotificationChannelOut:
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    config = _validate_channel_config(data.channel_type, data.config)
    row = NotificationChannel(
        workspace_id=user.workspace_id,
        name=data.name.strip(),
        channel_type=data.channel_type,
        is_enabled=data.is_enabled,
        config_encrypted=encrypt_secret(json.dumps(config, ensure_ascii=False), settings),
    )
    session.add(row)
    await session.flush()
    await write_audit(session, action="channel.created", user=user, request=request, resource_type="channel", resource_id=row.id, metadata={"name": row.name, "type": row.channel_type.value})
    await session.commit()
    await session.refresh(row)
    return NotificationChannelOut(
        **{key: getattr(row, key) for key in NotificationChannelOut.model_fields if key != "config_hint"},
        config_hint=_channel_hint(row, settings),
    )


@router.patch("/channels/{channel_id}", response_model=NotificationChannelOut)
async def update_channel(
    channel_id: str,
    data: NotificationChannelUpdate,
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> NotificationChannelOut:
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    row = await session.get(NotificationChannel, channel_id)
    if row is None or row.workspace_id != user.workspace_id:
        raise HTTPException(status_code=404, detail="通知渠道不存在")
    await _reject_api_key_owned(row)
    if data.name is not None:
        row.name = data.name.strip()
    if data.is_enabled is not None:
        row.is_enabled = data.is_enabled
    if data.config is not None:
        config = _validate_channel_config(row.channel_type, data.config)
        row.config_encrypted = encrypt_secret(json.dumps(config, ensure_ascii=False), settings)
    await write_audit(session, action="channel.updated", user=user, request=request, resource_type="channel", resource_id=row.id)
    await session.commit()
    await session.refresh(row)
    return NotificationChannelOut(
        **{key: getattr(row, key) for key in NotificationChannelOut.model_fields if key != "config_hint"},
        config_hint=_channel_hint(row, settings),
    )


@router.delete("/channels/{channel_id}")
async def delete_channel(
    channel_id: str,
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
) -> dict[str, str]:
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    row = await session.get(NotificationChannel, channel_id)
    if row is None or row.workspace_id != user.workspace_id:
        raise HTTPException(status_code=404, detail="通知渠道不存在")
    await _reject_api_key_owned(row)
    await write_audit(session, action="channel.deleted", user=user, request=request, resource_type="channel", resource_id=row.id, metadata={"name": row.name})
    await session.delete(row)
    await session.commit()
    return {"status": "deleted"}


@router.post("/channels/{channel_id}/test")
async def test_channel(
    channel_id: str,
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> dict[str, str]:
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    row = await session.get(NotificationChannel, channel_id)
    if row is None or row.workspace_id != user.workspace_id:
        raise HTTPException(status_code=404, detail="通知渠道不存在")
    await _reject_api_key_owned(row)
    try:
        config = json.loads(decrypt_secret(row.config_encrypted, settings))
        from app.services.url_safety import PublicNetworkTransport
        async with httpx.AsyncClient(timeout=settings.request_timeout_seconds, follow_redirects=True, transport=PublicNetworkTransport(), trust_env=False) as client:
            await send_channel_config(row.channel_type.value, config, test_payload(settings), settings=settings, client=client)
        row.last_test_status = "success"
        row.last_error = None
        result = {"status": "sent"}
    except Exception as exc:
        row.last_test_status = "failed"
        row.last_error = str(exc)[:2000]
        result = {"status": "failed", "error": str(exc)}
    row.last_test_at = utcnow()
    await write_audit(session, action="channel.tested", user=user, request=request, resource_type="channel", resource_id=row.id, metadata=result)
    await session.commit()
    return result


@router.get("/watch-rules", response_model=list[WatchRuleOut])
async def list_watch_rules(
    user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)
) -> list[WatchRule]:
    return list((await session.scalars(select(WatchRule).where(WatchRule.workspace_id == user.workspace_id).order_by(WatchRule.created_at))).all())


async def _validate_rule_channels(session: AsyncSession, workspace_id: str, channel_ids: list[str]) -> None:
    ids = set(channel_ids)
    if not ids:
        return
    allowed = set((await session.scalars(select(NotificationChannel.id).where(
        NotificationChannel.id.in_(ids), NotificationChannel.workspace_id == workspace_id,
        NotificationChannel.created_by_api_key_id.is_(None)))).all())
    if ids != allowed:
        raise HTTPException(status_code=422, detail="通知渠道不存在、不属于本工作区或由开放 API 管理")


@router.post("/watch-rules", response_model=WatchRuleOut)
async def create_watch_rule(
    data: WatchRuleCreate,
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
) -> WatchRule:
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    await _validate_rule_channels(session, user.workspace_id, data.channel_ids)
    row = WatchRule(workspace_id=user.workspace_id, **data.model_dump())
    session.add(row)
    await session.flush()
    await write_audit(session, action="watch_rule.created", user=user, request=request, resource_type="watch_rule", resource_id=row.id)
    await session.commit()
    await session.refresh(row)
    return row


@router.patch("/watch-rules/{rule_id}", response_model=WatchRuleOut)
async def update_watch_rule(
    rule_id: str,
    data: WatchRuleUpdate,
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
) -> WatchRule:
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    row = await session.get(WatchRule, rule_id)
    if row is None or row.workspace_id != user.workspace_id:
        raise HTTPException(status_code=404, detail="订阅规则不存在")
    await _reject_api_key_owned(row)
    if data.channel_ids is not None:
        await _validate_rule_channels(session, user.workspace_id, data.channel_ids)
    for key, value in data.model_dump(exclude_unset=True).items():
        setattr(row, key, value)
    await write_audit(session, action="watch_rule.updated", user=user, request=request, resource_type="watch_rule", resource_id=row.id)
    await session.commit()
    await session.refresh(row)
    return row


@router.delete("/watch-rules/{rule_id}")
async def delete_watch_rule(
    rule_id: str,
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
) -> dict[str, str]:
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    row = await session.get(WatchRule, rule_id)
    if row is None or row.workspace_id != user.workspace_id:
        raise HTTPException(status_code=404, detail="订阅规则不存在")
    await _reject_api_key_owned(row)
    await write_audit(session, action="watch_rule.deleted", user=user, request=request, resource_type="watch_rule", resource_id=row.id)
    await session.delete(row)
    await session.commit()
    return {"status": "deleted"}


async def _get_email_report_settings(session: AsyncSession, workspace_id: str) -> EmailReportSettings:
    from sqlalchemy.exc import IntegrityError

    row = await session.scalar(
        select(EmailReportSettings).where(EmailReportSettings.workspace_id == workspace_id)
    )
    if row is None:
        row = EmailReportSettings(workspace_id=workspace_id)
        session.add(row)
        try:
            await session.flush()
            await session.commit()
        except IntegrityError:
            # Concurrent requests raced to create the single row; the loser
            # reuses the committed one.
            await session.rollback()
            row = await session.scalar(
                select(EmailReportSettings).where(EmailReportSettings.workspace_id == workspace_id)
            )
            if row is None:
                raise
        await session.refresh(row)
    return row


def _clean_report_header_field(value: str | None, label: str) -> str | None:
    """Reject CR/LF in email-header-bound values: a crafted payload could
    otherwise smuggle extra headers (Bcc, Reply-To, ...) into outgoing mail."""
    if value is None:
        return None
    if "\r" in value or "\n" in value:
        raise HTTPException(status_code=422, detail=f"{label} 不能包含换行符")
    return value.strip()


def _valid_email_address(value: str) -> bool:
    # Deliberately permissive (RFC-ish shape) but rejects CR/LF, whitespace and
    # obviously malformed values that would fail at SMTP time anyway. Domains
    # without a dot (e.g. internal mailboxes) are allowed: the SMTP server
    # decides routability.
    if "\r" in value or "\n" in value or " " in value or "\t" in value:
        return False
    if value.count("@") != 1:
        return False
    local, _, domain = value.partition("@")
    if not local or not domain:
        return False
    if domain.startswith((".", "-")) or domain.endswith((".", "-")):
        return False
    return True


def _email_report_out(row: EmailReportSettings, settings: Settings) -> EmailReportSettingsOut:
    masked = ""
    if row.smtp_password_encrypted:
        try:
            masked = _mask(decrypt_secret(row.smtp_password_encrypted, settings))
        except Exception:
            masked = "••••"
    next_report_at = None
    if row.is_enabled:
        base = ensure_utc(row.last_report_at) or ensure_utc(row.created_at)
        next_report_at = base + timedelta(hours=row.interval_hours)
    return EmailReportSettingsOut(
        id=row.id,
        is_enabled=row.is_enabled,
        smtp_host=row.smtp_host,
        smtp_port=row.smtp_port,
        smtp_use_ssl=row.smtp_use_ssl,
        smtp_username=row.smtp_username,
        smtp_password_masked=masked,
        sender=row.sender,
        recipients=list(row.recipients),
        interval_hours=row.interval_hours,
        archive_days=row.archive_days,
        subject_prefix=row.subject_prefix,
        last_report_at=ensure_utc(row.last_report_at),
        last_report_status=row.last_report_status,
        last_report_error=row.last_report_error,
        last_report_new_count=row.last_report_new_count,
        last_report_version_count=row.last_report_version_count,
        last_report_disappeared_count=row.last_report_disappeared_count,
        last_report_path=row.last_report_path,
        consecutive_failures=row.consecutive_failures,
        next_report_at=next_report_at,
    )


@router.get("/email-report/settings", response_model=EmailReportSettingsOut)
async def get_email_report_settings(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> EmailReportSettingsOut:
    row = await _get_email_report_settings(session, user.workspace_id)
    return _email_report_out(row, settings)


@router.patch("/email-report/settings", response_model=EmailReportSettingsOut)
async def update_email_report_settings(
    data: EmailReportSettingsUpdate,
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> EmailReportSettingsOut:
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    row = await _get_email_report_settings(session, user.workspace_id)
    changes = data.model_dump(exclude_unset=True)
    password = changes.pop("smtp_password", None)
    if password:
        row.smtp_password_encrypted = encrypt_secret(password, settings)
    # Header-bound values: strip CR/LF so no header injection reaches the mail.
    for field in ("smtp_host", "smtp_username", "sender", "subject_prefix"):
        if changes.get(field) is not None:
            changes[field] = _clean_report_header_field(changes[field], field)
    if changes.get("recipients") is not None:
        cleaned = []
        for raw in changes["recipients"]:
            # Tolerate pasted lists separated by commas (half/full width),
            # semicolons or whitespace; each part is validated individually.
            for part in re.split(r"[,，;；\s]+", str(raw or "").strip()):
                if not part:
                    continue
                if not _valid_email_address(part):
                    raise HTTPException(status_code=422, detail=f"收件人邮箱格式不正确：{part}")
                cleaned.append(part)
        if not cleaned:
            raise HTTPException(status_code=422, detail="至少需要一个收件人邮箱")
        changes["recipients"] = cleaned
    for key, value in changes.items():
        setattr(row, key, value)
    await write_audit(session, action="email_report.settings_updated", user=user, request=request, resource_type="email_report", resource_id=row.id)
    await session.commit()
    await session.refresh(row)
    return _email_report_out(row, settings)


@router.post("/email-report/test")
async def test_email_report(
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> dict[str, str]:
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    row = await _get_email_report_settings(session, user.workspace_id)
    from app.services.email_report import send_report_email

    try:
        await send_report_email(
            row,
            f"{(row.subject_prefix or '').strip() or 'PC软件雷达'} 测试邮件",
            "这是一封来自 PC 软件雷达的测试邮件。\n\n如果收到此邮件，说明邮件汇总报表的 SMTP 配置正确。",
            None,
            None,
            settings,
        )
        result = {"status": "sent"}
    except Exception as exc:
        result = {"status": "failed", "error": str(exc)}
    await write_audit(session, action="email_report.tested", user=user, request=request, resource_type="email_report", resource_id=row.id, metadata=result)
    await session.commit()
    return result


@router.post("/email-report/send-now")
async def send_email_report_now(
    data: EmailReportSendNow | None = None,
    request: Request = None,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    row = await _get_email_report_settings(session, user.workspace_id)
    if not row.is_enabled:
        raise HTTPException(status_code=400, detail="请先启用邮件汇总报表并完善 SMTP 配置")
    window_hours = (data or EmailReportSendNow()).window_hours
    result = await run_report_and_record(
        session,
        row,
        settings,
        window_hours=window_hours,
    )
    await write_audit(session, action="email_report.send_now", user=user, request=request, resource_type="email_report", resource_id=row.id, metadata={"window_hours": window_hours, "status": result.get("status")})
    await session.commit()
    return result


@router.get("/email-report/logs", response_model=list[EmailReportLogOut])
async def list_email_report_logs(
    limit: int = Query(default=20, ge=1, le=200),
    offset: int = Query(0, ge=0),
    include_hidden: bool = False,
    hidden_only: bool = False,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> list[EmailReportLog]:
    statement = select(EmailReportLog).where(EmailReportLog.workspace_id == user.workspace_id)
    if hidden_only:
        statement = statement.where(EmailReportLog.hidden_at.is_not(None))
    elif not include_hidden:
        statement = statement.where(EmailReportLog.hidden_at.is_(None))
    return list(
        (
            await session.scalars(
                statement
                .order_by(desc(EmailReportLog.created_at), desc(EmailReportLog.id))
                .offset(offset)
                .limit(limit)
            )
        ).all()
    )


@router.post("/email-report/logs/{log_id}/hide", status_code=204)
async def hide_email_report_log(log_id: str, request: Request,
                                user: User = Depends(require_csrf),
                                session: AsyncSession = Depends(get_session)) -> Response:
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(403, "需要管理员权限")
    return await hide_workspace_history(session, EmailReportLog, log_id, user, request,
        action="email_report.log_hidden", resource_type="email_report_log")


@router.post("/email-report/logs/{log_id}/restore", status_code=204)
async def restore_email_report_log(log_id: str, request: Request,
                                   user: User = Depends(require_csrf),
                                   session: AsyncSession = Depends(get_session)) -> Response:
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(403, "需要管理员权限")
    return await restore_workspace_history(session, EmailReportLog, log_id, user, request,
        action="email_report.log_restored", resource_type="email_report_log")


@router.get("/team", response_model=list[UserOut])
async def list_team(user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> list[User]:
    return list((await session.scalars(select(User).where(User.workspace_id == user.workspace_id).order_by(User.created_at))).all())


@router.post("/team", response_model=UserOut)
async def create_team_user(
    data: TeamUserCreate,
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
) -> User:
    if user.role != UserRole.OWNER:
        raise HTTPException(status_code=403, detail="仅工作区所有者可添加成员")
    await session.scalar(select(Workspace.id).where(Workspace.id == user.workspace_id).with_for_update())
    actor = await session.scalar(select(User).where(User.id == user.id, User.workspace_id == user.workspace_id))
    if actor is None or not actor.is_active or actor.role != UserRole.OWNER:
        raise HTTPException(status_code=403, detail="仅工作区所有者可添加成员")
    email = data.email.lower().strip()
    existing = await session.scalar(select(User).where(User.email == email))
    if existing:
        raise HTTPException(status_code=409, detail="该邮箱已存在")
    row = User(
        workspace_id=user.workspace_id,
        email=email,
        display_name=data.display_name.strip(),
        password_hash=hash_password(data.password),
        role=data.role,
    )
    session.add(row)
    await session.flush()
    await write_audit(session, action="team.user_created", user=user, request=request, resource_type="user", resource_id=row.id, metadata={"email": row.email, "role": row.role.value})
    await session.commit()
    await session.refresh(row)
    return row


@router.patch("/team/{target_user_id}", response_model=UserOut)
async def update_team_user(
    target_user_id: str,
    data: TeamUserUpdate,
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
) -> User:
    if user.role != UserRole.OWNER:
        raise HTTPException(status_code=403, detail="仅工作区所有者可管理成员")
    # Serialize membership changes and recheck authorization after waiting for
    # the workspace lock: another owner may have just removed or demoted us.
    await session.scalar(select(Workspace.id).where(Workspace.id == user.workspace_id).with_for_update())
    actor = await session.scalar(select(User).where(User.id == user.id, User.workspace_id == user.workspace_id))
    if actor is None or not actor.is_active or actor.role != UserRole.OWNER:
        raise HTTPException(status_code=403, detail="仅工作区所有者可管理成员")
    row = await session.scalar(select(User).where(
        User.id == target_user_id, User.workspace_id == user.workspace_id,
    ).with_for_update())
    if row is None:
        raise HTTPException(status_code=404, detail="成员不存在")
    changes = data.model_dump(exclude_unset=True)
    if any(value is None for value in changes.values()):
        raise HTTPException(status_code=422, detail="成员字段不能为 null")
    password = changes.pop("password", None)
    if row.id == user.id and (changes.get("is_active") is False or
                              ("role" in changes and changes["role"] != UserRole.OWNER)):
        raise HTTPException(status_code=400, detail="不能停用或降级当前登录的所有者")
    if "display_name" in changes:
        changes["display_name"] = changes["display_name"].strip()
        if not changes["display_name"]:
            raise HTTPException(status_code=422, detail="姓名不能为空")
    invalidate_session = bool(password or ("role" in changes and changes["role"] != row.role)
                              or ("is_active" in changes and changes["is_active"] != row.is_active))
    roles = {UserRole.VIEWER: 0, UserRole.ADMIN: 1, UserRole.OWNER: 2}
    promoted = "role" in changes and roles[changes["role"]] > roles[row.role]
    deactivated = changes.get("is_active") is False and row.is_active
    invalidated_keys = 0
    invalidated_full_keys = 0
    if promoted or deactivated:
        keys = list((await session.scalars(select(ApiKey).where(
            ApiKey.created_by_user_id == row.id,
        ).with_for_update())).all())
        affected = []
        for key in keys:
            # A full-access key inherits its creator's role. Never let a
            # previously shared secret silently gain the new privileges.
            full_key = not key.scopes or bool({'full','business:read','business:write','operations:manage'}.intersection(key.scopes))
            if deactivated or (promoted and full_key):
                key.is_active = False
                affected.append(key.id)
            if promoted and full_key:
                if not key.scopes or 'full' in key.scopes:
                    invalidated_full_keys += 1
                key.key_hash = hash_api_key("psr_" + secrets.token_urlsafe(48))
                invalidated_keys += 1
        if affected:
            await session.execute(update(WatchRule).where(WatchRule.created_by_api_key_id.in_(affected)).values(is_enabled=False))
            await session.execute(update(NotificationChannel).where(NotificationChannel.created_by_api_key_id.in_(affected)).values(is_enabled=False))
    for key, value in changes.items():
        setattr(row, key, value)
    if password:
        row.password_hash = hash_password(password)
    if invalidate_session:
        row.token_version = (row.token_version or 0) + 1
    await write_audit(session, action="team.user_updated", user=user, request=request, resource_type="user", resource_id=row.id,
                      metadata={"fields": sorted(changes.keys()) + (["password"] if password else []),
                                "invalidated_full_keys": invalidated_full_keys,
                                "invalidated_role_keys": invalidated_keys})
    await session.commit()
    await session.refresh(row)
    return row


@router.delete("/team/{target_user_id}", status_code=204)
async def delete_team_user(
    target_user_id: str,
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
) -> Response:
    if user.role != UserRole.OWNER:
        raise HTTPException(status_code=403, detail="仅工作区所有者可删除成员")
    # Serialize owner membership mutations on a common workspace row. Two
    # owners must not be able to concurrently delete each other after both
    # passed authentication in separate sessions.
    await session.scalar(select(Workspace.id).where(Workspace.id == user.workspace_id).with_for_update())
    actor = await session.scalar(select(User).where(
        User.id == user.id, User.workspace_id == user.workspace_id,
        User.role == UserRole.OWNER, User.is_active.is_(True),
    ))
    if actor is None:
        raise HTTPException(status_code=403, detail="仅工作区所有者可删除成员")
    row = await session.scalar(select(User).where(
        User.id == target_user_id, User.workspace_id == user.workspace_id,
    ).with_for_update())
    if row is None:
        raise HTTPException(status_code=404, detail="成员不存在")
    if row.id == user.id:
        raise HTTPException(status_code=400, detail="不能删除当前登录账号")
    # Deleting a user clears the creator FK. An orphaned full-access key can
    # authenticate as a workspace owner, and a revoked key can be re-enabled.
    # Permanently invalidate the old secrets as well as revoking the records;
    # a later enable/rotate cannot resurrect credentials held by this member.
    owned_keys = list((await session.scalars(select(ApiKey).where(
        ApiKey.created_by_user_id == row.id,
    ).with_for_update())).all())
    key_ids = [key.id for key in owned_keys]
    for key in owned_keys:
        key.is_active = False
        key.key_hash = hash_api_key("psr_" + secrets.token_urlsafe(48))
    if key_ids:
        # Mirror key revocation: no subscription can continue or revive from
        # a later key enable, including an orphaned channel without a rule.
        await session.execute(update(WatchRule).where(
            WatchRule.created_by_api_key_id.in_(key_ids),
        ).values(is_enabled=False))
        await session.execute(update(NotificationChannel).where(
            NotificationChannel.created_by_api_key_id.in_(key_ids),
        ).values(is_enabled=False))
    await write_audit(session, action="team.user_deleted", user=user, request=request,
                      resource_type="user", resource_id=row.id,
                      metadata={"email": row.email, "role": row.role.value,
                                "invalidated_api_keys": len(key_ids)})
    await session.delete(row)
    await session.commit()
    return Response(status_code=204)


@router.get("/api-keys", response_model=list[ApiKeyOut])
async def list_api_keys(user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> list[ApiKeyOut]:
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    keys = list((await session.scalars(select(ApiKey).where(ApiKey.workspace_id == user.workspace_id).order_by(desc(ApiKey.created_at)))).all())
    permissions = await key_management_permissions(session, keys, user)
    return [ApiKeyOut.model_validate(key).model_copy(update={"can_manage": permissions[key.id][0], "can_enable": permissions[key.id][1]}) for key in keys]


@router.get("/api-keys/usage", response_model=list[ApiKeyUsageOut])
async def api_keys_usage(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> list[ApiKeyUsageOut]:
    """Per-key quota snapshot for the 开放 API console: current-hour count
    against the global rate limit, active webhook subscriptions against the
    per-key ceiling, 24h request volume from the access log."""
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    keys = list(
        (
            await session.scalars(
                select(ApiKey).where(ApiKey.workspace_id == user.workspace_id).order_by(desc(ApiKey.created_at))
            )
        ).all()
    )
    if not keys:
        return []
    permissions = await key_management_permissions(session, keys, user)
    key_ids = [key.id for key in keys]
    now = utcnow()
    current_window = now.replace(minute=0, second=0, microsecond=0)
    # 与 external_api 的记账同款：按 key 取回后用 ensure_utc 在 Python 里比对
    # 窗口，避免 SQLite/PG 时间格式差异让 SQL 等值比较失配。
    window_counts: dict[str, int] = {}
    for row in (
        await session.scalars(select(ApiKeyRateWindow).where(ApiKeyRateWindow.api_key_id.in_(key_ids)))
    ).all():
        if ensure_utc(row.window_started_at) == current_window:
            window_counts[row.api_key_id] = int(row.request_count)
    sub_rows = (
        await session.execute(
            select(WatchRule.created_by_api_key_id, func.count())
            .where(WatchRule.created_by_api_key_id.in_(key_ids), WatchRule.is_enabled.is_(True))
            .group_by(WatchRule.created_by_api_key_id)
        )
    ).all()
    active_subs = {key_id: int(count) for key_id, count in sub_rows}
    log_rows = (
        await session.execute(
            select(ApiRequestLog.api_key_id, func.count())
            .where(
                ApiRequestLog.api_key_id.in_(key_ids),
                ApiRequestLog.created_at >= now - timedelta(hours=24),
            )
            .group_by(ApiRequestLog.api_key_id)
        )
    ).all()
    logs_24h = {key_id: int(count) for key_id, count in log_rows}
    return [
        ApiKeyUsageOut(
            id=key.id,
            name=key.name,
            prefix=key.prefix,
            description=key.description,
            rotated_at=key.rotated_at,
            is_active=key.is_active,
            scopes=key.scopes if key.scopes is not None else ["full"],
            last_used_at=key.last_used_at,
            expires_at=key.expires_at,
            created_at=key.created_at,
            can_manage=permissions[key.id][0],
            can_enable=permissions[key.id][1],
            requests_this_hour=window_counts.get(key.id, 0),
            rate_limit_override=key.rate_limit_per_hour,
            requests_24h=logs_24h.get(key.id, 0),
            rate_limit_per_hour=key.rate_limit_per_hour if key.rate_limit_per_hour is not None else settings.open_api_rate_limit_per_hour,
            active_subscriptions=active_subs.get(key.id, 0),
            subscription_limit=settings.open_api_max_subscriptions_per_key,
        )
        for key in keys
    ]


@router.get("/api-request-logs", response_model=ApiRequestLogPage)
async def list_api_request_logs(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    api_key_id: str | None = None,
    status_class: Literal["2xx", "3xx", "4xx", "5xx"] | None = None,
    path: str | None = Query(None, max_length=200),
    since: datetime | None = None,
    until: datetime | None = None,
    status_code: int | None = Query(None, ge=100, le=599),
    min_duration_ms: int | None = Query(None, ge=0),
    request_id: str | None = Query(None, max_length=128),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    settings: Settings = Depends(get_settings),
) -> ApiRequestLogPage:
    """Paginated open-API access log for the console. Keyed rows are scoped to
    the caller's workspace; unattributed attempts are visible only to the
    deployment bootstrap workspace's owner."""
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    from app.services.api_log_filters import log_conditions
    can_view_anonymous = await can_view_anonymous_logs(session, user, settings)
    conditions = log_conditions(workspace_id=user.workspace_id, can_view_anonymous=can_view_anonymous,
                                api_key_id=api_key_id, status_class=status_class, path=path,
                                since=since, until=until, status_code=status_code,
                                min_duration_ms=min_duration_ms, request_id=request_id)
    total = int(
        (
            await session.scalar(
                select(func.count())
                .select_from(ApiRequestLog)
                .outerjoin(ApiKey, ApiRequestLog.api_key_id == ApiKey.id)
                .where(*conditions)
            )
        )
        or 0
    )
    rows = (
        await session.execute(
            select(ApiRequestLog, ApiKey.name, ApiKey.prefix)
            .outerjoin(ApiKey, ApiRequestLog.api_key_id == ApiKey.id)
            .where(*conditions)
            .order_by(desc(ApiRequestLog.created_at), desc(ApiRequestLog.id))
            .limit(limit)
            .offset(offset)
        )
    ).all()
    items = [
        ApiRequestLogOut(
            id=log.id,
            request_id=log.request_id,
            api_key_id=log.api_key_id,
            key_name=key_name,
            key_prefix=key_prefix,
            method=log.method,
            path=log.path,
            status_code=log.status_code,
            duration_ms=log.duration_ms,
            client_ip=log.client_ip,
            created_at=log.created_at,
        )
        for log, key_name, key_prefix in rows
    ]
    return ApiRequestLogPage(items=items, total=total, limit=limit, offset=offset)


# ---------------------------------------------------------------------------
# 定向监控版块（管理面）：只读分页 / 更新历史 / 名单导入与删除。
# 开放面见 app/open_api.py /open/targeted/*（catalog:read 可读）。
# ---------------------------------------------------------------------------


@router.get("/targeted-watch/entries", response_model=list[TargetedWatchEntryOut])
async def targeted_watch_entries(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0),
) -> list[TargetedWatchEntryOut]:
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    page = await targeted_watch.entry_page(session, user.workspace_id, limit=limit, offset=offset)
    return [TargetedWatchEntryOut.model_validate(item) for item in page["items"]]


@router.get("/targeted-watch/overview")
async def targeted_watch_overview(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    match_status: Literal["", "matched", "unmatched"] = "",
    updates_offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return await targeted_watch.dashboard(session, user.workspace_id, limit=limit, offset=offset,
                                          match_status=match_status, updates_offset=updates_offset)


@router.get("/targeted-watch/unmatched")
async def targeted_watch_unmatched(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> list[dict[str, str]]:
    """只读未匹配名单；匹配补配由导入和后台维护执行。"""
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return await targeted_watch.unmatched_names(session, user.workspace_id)


@router.post("/targeted-watch/import", response_model=TargetedWatchImportOut)
async def targeted_watch_import(
    data: TargetedWatchImportIn,
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
) -> TargetedWatchImportOut:
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    report = await targeted_watch.import_targeted_names(session, user.workspace_id, data.names)
    await write_audit(
        session,
        action="targeted_watch.imported",
        user=user,
        request=request,
        resource_type="targeted_watch",
        resource_id=user.workspace_id,
        metadata={
            "names": len(data.names),
            "imported": report.imported,
            "bindings": report.bindings,
            "unmatched": len(report.unmatched),
        },
    )
    await session.commit()
    return TargetedWatchImportOut(
        imported=report.imported,
        merged=report.merged,
        matched_names=report.matched_names,
        bindings=report.bindings,
        unmatched=report.unmatched,
    )


@router.delete("/targeted-watch/entries/{entry_id}")
async def targeted_watch_delete(
    entry_id: str,
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
) -> dict[str, str]:
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    row = await session.get(TargetedWatchEntry, entry_id)
    if row is None or row.workspace_id != user.workspace_id:
        raise HTTPException(status_code=404, detail="定向监控条目不存在")
    await session.delete(row)
    await write_audit(
        session,
        action="targeted_watch.deleted",
        user=user,
        request=request,
        resource_type="targeted_watch",
        resource_id=entry_id,
        metadata={"name": row.name},
    )
    await session.commit()
    return {"status": "deleted"}


@router.post("/api-keys", response_model=ApiKeyCreated)
async def create_api_key(
    data: ApiKeyCreate,
    request: Request,
    response: Response,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
) -> ApiKeyCreated:
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    user = await lock_key_operator(session, user)
    raw = "psr_" + secrets.token_urlsafe(36)
    response.headers["Cache-Control"] = "no-store"
    expires_at = utcnow() + timedelta(days=data.expires_in_days) if data.expires_in_days else None
    row = ApiKey(
        workspace_id=user.workspace_id,
        name=data.name.strip(),
        description=data.description,
        rate_limit_per_hour=data.rate_limit_per_hour,
        prefix=raw[:12],
        key_hash=hash_api_key(raw),
        created_by_user_id=user.id,
        expires_at=expires_at,
        scopes=[data.scope],
    )
    session.add(row)
    await session.flush()
    await write_audit(session, action="api_key.created", user=user, request=request, resource_type="api_key", resource_id=row.id, metadata={"name": row.name, "scope": data.scope})
    await session.commit()
    return ApiKeyCreated(id=row.id, name=row.name, prefix=row.prefix, key=raw, created_at=row.created_at, expires_at=row.expires_at, scope=data.scope)


@router.post("/api-keys/{key_id}/enable")
async def enable_api_key(
    key_id: str,
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
) -> dict[str, str]:
    """Re-enable a revoked key (the management-panel twin of
    `python -m app.cli api-key enable <key_id>`)."""
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    user = await lock_key_operator(session, user)
    row = await session.scalar(select(ApiKey).where(ApiKey.id == key_id).with_for_update())
    if row is None or row.workspace_id != user.workspace_id:
        raise HTTPException(status_code=404, detail="API Key 不存在")
    await require_key_management_access(session, row, user)
    if row.created_by_user_id:
        creator = await session.get(User, row.created_by_user_id)
        if creator is None or not creator.is_active or creator.workspace_id != row.workspace_id:
            raise HTTPException(status_code=409, detail="Key 创建者已停用或不属于本工作区")
    if row.expires_at is not None and ensure_utc(row.expires_at) <= utcnow():
        raise HTTPException(status_code=409, detail="Key 已过期，请先编辑有效期或创建新 Key")
    row.is_active = True
    await write_audit(session, action="api_key.enabled", user=user, request=request, resource_type="api_key", resource_id=row.id, metadata={"name": row.name})
    await session.commit()
    return {"status": "enabled"}


@router.delete("/api-keys/{key_id}")
async def revoke_api_key(
    key_id: str,
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
) -> dict[str, str]:
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    row = await session.scalar(select(ApiKey).where(ApiKey.id == key_id).with_for_update())
    if row is None or row.workspace_id != user.workspace_id:
        raise HTTPException(status_code=404, detail="API Key 不存在")
    row.is_active = False
    # Subscription lifecycle link (EXTERNAL_API_DESIGN.md §7.4): revoking a
    # key also disables the webhook subscriptions it owns so the outbound
    # pipeline stops with the credential.
    owned_rules = (
        await session.scalars(select(WatchRule).where(WatchRule.created_by_api_key_id == row.id))
    ).all()
    for rule in owned_rules:
        rule.is_enabled = False
    # Select by provenance, not rule-provided IDs: also stop orphan channels,
    # and never disable another workspace's or another key's channel.
    await session.execute(update(NotificationChannel).where(
        NotificationChannel.workspace_id == user.workspace_id,
        NotificationChannel.created_by_api_key_id == row.id).values(is_enabled=False))
    await write_audit(session, action="api_key.revoked", user=user, request=request, resource_type="api_key", resource_id=row.id, metadata={"dropped_subscriptions": len(owned_rules)})
    await session.commit()
    return {"status": "revoked"}


async def _reject_api_key_owned(row: object) -> None:
    """Internal panel guard: rows owned by an external subscription key.

    An operator deleting the channel in the UI would silently cut the
    external delivery pipeline (delivery checks is_enabled but nothing
    alerts), so mutation is refused here — the key owner or an operator with
    CLI access manages these through the subscription API or
    `api-key revoke --drop-subscriptions`.
    """
    if getattr(row, "created_by_api_key_id", None):
        raise HTTPException(
            status_code=409,
            detail="该渠道/规则由外部订阅持有，请走 api-key revoke --drop-subscriptions 或先删除对应订阅",
        )


@router.get("/audit-logs", response_model=list[AuditLogOut])
async def list_audit_logs(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
) -> list[AuditLog]:
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return list(
        (
            await session.scalars(
                select(AuditLog)
                .where(AuditLog.workspace_id == user.workspace_id)
                .order_by(desc(AuditLog.created_at), desc(AuditLog.id))
                .limit(limit)
                .offset(offset)
            )
        ).all()
    )


class AuditLogCleanup(BaseModel):
    model_config = ConfigDict(extra="forbid")
    older_than_days: int = Field(default=0, ge=0, le=3650)
    dry_run: bool = True
    cutoff: datetime | None = None
    operation_id: str | None = Field(default=None, max_length=36)


AUDIT_CLEANUP_BATCH = 5000


@router.post("/audit-logs/cleanup")
async def cleanup_audit_logs(
    data: AuditLogCleanup,
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    if user.role != UserRole.OWNER:
        raise HTTPException(status_code=403, detail="仅工作区所有者可清理审计日志")
    latest_cutoff = utcnow() - timedelta(days=data.older_than_days)
    cutoff = ensure_utc(data.cutoff) if data.cutoff else latest_cutoff
    if cutoff > latest_cutoff:
        raise HTTPException(status_code=422, detail="清理截止时间不能晚于选择的时间范围")
    conditions = (AuditLog.workspace_id == user.workspace_id, AuditLog.created_at <= cutoff)
    matched = int(await session.scalar(select(func.count()).select_from(AuditLog).where(*conditions)) or 0)
    if data.dry_run:
        return {"dry_run": True, "cutoff": cutoff, "matched": matched, "deleted": 0,
                "remaining": matched, "batch_size": AUDIT_CLEANUP_BATCH}
    if data.cutoff is None:
        raise HTTPException(status_code=422, detail="请先预览并提供截止时间")
    operation = None
    if data.operation_id:
        operation = await session.scalar(select(AuditLog).where(
            AuditLog.id == data.operation_id, AuditLog.workspace_id == user.workspace_id,
            AuditLog.user_id == user.id, AuditLog.action == "audit_logs.cleaned",
        ).with_for_update())
        if operation is None:
            raise HTTPException(status_code=404, detail="清理操作不存在")
        meta = operation.metadata_json or {}
        if meta.get("cutoff") != cutoff.isoformat() or meta.get("older_than_days") != data.older_than_days:
            raise HTTPException(status_code=409, detail="清理范围与原操作不一致")
    ids = list((await session.scalars(select(AuditLog.id).where(*conditions)
        .order_by(AuditLog.created_at, AuditLog.id).limit(AUDIT_CLEANUP_BATCH)
        .with_for_update(skip_locked=True))).all())
    deleted = 0
    if ids:
        result = await session.execute(delete(AuditLog).where(
            AuditLog.workspace_id == user.workspace_id, AuditLog.id.in_(ids), *conditions))
        deleted = max(0, int(result.rowcount or 0))
    if operation is None and deleted:
        operation = await write_audit(session, action="audit_logs.cleaned", user=user, request=request,
                                      resource_type="workspace", resource_id=user.workspace_id,
                                      metadata={"cutoff": cutoff.isoformat(), "deleted": deleted,
                                                "older_than_days": data.older_than_days})
        # Preserve the operation record across later batches even if clocks
        # share the same timestamp granularity.
        operation.created_at = max(utcnow(), cutoff + timedelta(microseconds=1))
    elif operation is not None:
        operation.metadata_json = {**operation.metadata_json,
                                   "deleted": int(operation.metadata_json.get("deleted", 0)) + deleted}
    operation_id = operation.id if operation else None
    await session.commit()
    remaining = int(await session.scalar(select(func.count()).select_from(AuditLog).where(*conditions)) or 0)
    return {"dry_run": False, "cutoff": cutoff, "matched": matched, "deleted": deleted,
            "remaining": remaining, "batch_size": AUDIT_CLEANUP_BATCH, "operation_id": operation_id}


@router.delete("/audit-logs/{audit_log_id}", status_code=204)
async def delete_audit_log(
    audit_log_id: str,
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
) -> Response:
    if user.role != UserRole.OWNER:
        raise HTTPException(status_code=403, detail="仅工作区所有者可删除审计日志")
    row = await session.scalar(select(AuditLog).where(
        AuditLog.id == audit_log_id, AuditLog.workspace_id == user.workspace_id,
    ).with_for_update())
    if row is None:
        raise HTTPException(status_code=404, detail="审计日志不存在")
    await write_audit(session, action="audit_log.deleted", user=user, request=request,
                      resource_type="audit_log", resource_id=row.id,
                      metadata={"deleted_action": row.action})
    await session.delete(row)
    await session.commit()
    return Response(status_code=204)


@router.get("/system/runtime-health")
async def system_runtime_health(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    cutoff = utcnow() - timedelta(seconds=settings.service_heartbeat_stale_seconds)
    rows = list(
        (
            await session.scalars(
                # exited_at IS NULL: tombstoned (dead/replaced) instances are
                # forensic history, not live runtime-health rows.
                select(ServiceHeartbeat)
                .where(ServiceHeartbeat.exited_at.is_(None))
                .order_by(ServiceHeartbeat.service_name, ServiceHeartbeat.last_seen_at.desc())
                .limit(1000)
            )
        ).all()
    )
    instances = []
    for row in rows:
        last_seen = ensure_utc(row.last_seen_at)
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
                "healthy": last_seen is not None and last_seen >= cutoff,
            }
        )
    healthy_services = sorted({row["service_name"] for row in instances if row["healthy"]})
    return {
        "stale_after_seconds": settings.service_heartbeat_stale_seconds,
        "healthy_services": healthy_services,
        "healthy_instance_count": sum(1 for row in instances if row["healthy"]),
        "stale_instance_count": sum(1 for row in instances if not row["healthy"]),
        "instances": instances,
    }


@router.get("/system/config")
async def system_config(
    user: User = Depends(get_current_user), settings: Settings = Depends(get_settings)
) -> dict[str, Any]:
    return {
        "app_name": settings.app_name,
        "version": settings.app_version,
        "environment": settings.environment,
        "warnings": settings.production_warnings() if user.role in {UserRole.OWNER, UserRole.ADMIN} else [],
        "sources": {
            definition.key: {
                "enabled": getattr(settings, definition.enabled_setting),
                "interval_minutes": getattr(settings, definition.interval_setting),
            }
            for definition in ACTIVE_SOURCES
        },
        "environment_channels": settings.enabled_notification_channels(),
        "notifications_enabled": settings.notifications_enabled,
        "dashboard_base_url": settings.dashboard_base_url,
        "architecture": {
            "mode": "event-driven-distributed",
            "message_bus": "NATS JetStream",
            "task_stream": settings.nats_task_stream,
            "services": [
                "api",
                "task-dispatcher",
                "import-worker",
                "bulk-worker",
                "resolver-worker",
                "search-worker",
                "windows-worker (external)",
                "monitor-scheduler",
                "collector-scheduler",
                "source-health-worker",
                "notifier",
                "maintenance-worker",
            ],
            "task_lanes": ["default", "windows", "bulk", "import"],
            "worker_concurrency": {
                "generic": settings.worker_concurrency,
                "resolver": settings.resolver_worker_concurrency,
                "search": settings.search_worker_concurrency,
                "windows": settings.windows_worker_concurrency,
                "import": settings.import_worker_concurrency,
            },
            "metrics_enabled": settings.metrics_enabled,
            "source_health": {
                "enabled": settings.source_health_enabled,
                "probe_interval_seconds": settings.source_health_probe_interval_seconds,
                "failure_threshold": settings.source_health_failure_threshold,
                "success_threshold": settings.source_health_success_threshold,
                "max_cooldown_seconds": settings.source_health_max_cooldown_seconds,
            },
        },
        "library": {
            "import_max_bytes": settings.import_max_bytes,
            "import_max_rows": settings.import_max_rows,
            "default_interval_minutes": settings.monitor_default_interval_minutes,
            "min_interval_minutes": settings.monitor_min_interval_minutes,
            "max_interval_minutes": settings.monitor_max_interval_minutes,
        },
    }


# API operations share the existing internal authentication and CSRF boundary.
from app.api_governance import router as governance_router
router.include_router(governance_router)


class TargetedManualMatchIn(BaseModel):
    listing_id: str = Field(min_length=36,max_length=36)
    confirmed_same_product: Literal[True] = Field(description='仅在已确认同一软件、相同版本/组件/终端范围后传 true；替代产品应保留待确认')


@router.post('/targeted-watch/entries/{entry_id}/matches',summary='确认定向名单与同一软件的商店条目绑定')
async def targeted_manual_match(entry_id: str, data: TargetedManualMatchIn, request: Request,
                                user: User = Depends(require_csrf),session: AsyncSession = Depends(get_session)):
    if user.role not in {UserRole.OWNER,UserRole.ADMIN}:
        raise HTTPException(403,'需要管理员权限')
    entry=await session.scalar(select(TargetedWatchEntry).where(TargetedWatchEntry.id==entry_id,
        TargetedWatchEntry.workspace_id==user.workspace_id,TargetedWatchEntry.is_active.is_(True)).with_for_update())
    if entry is None: raise HTTPException(404,'定向名单不存在')
    listing=await session.get(StoreListing,data.listing_id)
    if listing is None or listing.source not in ACTIVE_SOURCE_KEYS or not listing.is_active:
        raise HTTPException(404,'商店条目不存在或已下架')
    if listing.detail_verified_at is None or listing.detail_verified_at.year<=2000:
        raise HTTPException(409,'请先完成商店详情核验，再确认人工绑定')
    existing=await session.scalar(select(TargetedWatchMatch).where(TargetedWatchMatch.entry_id==entry.id,TargetedWatchMatch.listing_id==listing.id))
    if existing: return {'id':existing.id,'existing':True,'listing_id':listing.id}
    row=TargetedWatchMatch(entry_id=entry.id,listing_id=listing.id,source=listing.source,
        store_item_id=listing.store_item_id,listing_name=listing.name,match_type='manual')
    session.add(row);await session.flush()
    await write_audit(session,action='targeted_watch.manual_match_created',user=user,request=request,
        resource_type='targeted_watch',resource_id=entry.id,metadata={'listing_id':listing.id,'source':listing.source})
    await session.commit()
    return {'id':row.id,'existing':False,'listing_id':listing.id}


@router.delete('/targeted-watch/entries/{entry_id}/matches/{listing_id}',summary='解除定向软件的商店绑定')
async def targeted_remove_match(entry_id: str,listing_id: str,request: Request,
                               user: User = Depends(require_csrf),session: AsyncSession = Depends(get_session)):
    if user.role not in {UserRole.OWNER,UserRole.ADMIN}: raise HTTPException(403,'需要管理员权限')
    entry=await session.scalar(select(TargetedWatchEntry).where(TargetedWatchEntry.id==entry_id,
        TargetedWatchEntry.workspace_id==user.workspace_id).with_for_update())
    if entry is None: raise HTTPException(404,'定向名单不存在')
    row=await session.scalar(select(TargetedWatchMatch).where(TargetedWatchMatch.entry_id==entry.id,TargetedWatchMatch.listing_id==listing_id))
    if row is None: raise HTTPException(404,'绑定不存在')
    await session.delete(row)
    await write_audit(session,action='targeted_watch.match_removed',user=user,request=request,
        resource_type='targeted_watch',resource_id=entry.id,metadata={'listing_id':listing_id})
    await session.commit()
    return {'status':'deleted'}
