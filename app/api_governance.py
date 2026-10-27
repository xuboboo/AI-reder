"""Workspace-scoped API operations; secrets never enter audit metadata."""
from datetime import datetime, timedelta
import csv
import io
import secrets
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import case, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db import get_session
from app.models import ApiKey, ApiRequestLog, User, UserRole, Workspace
from app.schemas import ApiKeyCreated, ApiKeyOut
from app.security import get_current_user, hash_api_key, require_csrf
from app.services.api_log_cleanup import LOG_CLEANUP_BATCH, prune_api_logs, workspace_log_scope
from app.services.api_access import can_view_anonymous_logs, key_management_permissions, lock_key_operator, require_key_management_access
from app.services.audit import write_audit
from app.timeutil import ensure_utc, utcnow

router = APIRouter()


def require_admin(user: User):
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(403, "需要管理员权限")


class KeyUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=160)
    description: str | None = Field(default=None, max_length=500)
    scope: Literal["full", "catalog:read", "catalog:webhook", "business:read", "business:write", "operations:manage"] | None = None
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)
    rate_limit_per_hour: int | None = Field(default=None, ge=1, le=1000000)

    @field_validator("name", "scope")
    @classmethod
    def non_empty(cls, value):
        if value is None or not value.strip():
            raise ValueError("名称和权限不能为空")
        return value.strip()


class LogPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    retention_days: int | None = Field(default=None, ge=1, le=3650)


class LogCleanup(BaseModel):
    model_config = ConfigDict(extra="forbid")
    older_than_days: int = Field(ge=1, le=3650)
    dry_run: bool = True
    # Reuse the preview cutoff on execute: new rows cannot enter this sweep.
    cutoff: datetime | None = None


class LogExportQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    api_key_id: str | None = None
    status_class: Literal["2xx", "3xx", "4xx", "5xx"] | None = None
    path: str | None = Field(default=None, max_length=200)
    since: datetime | None = None
    until: datetime | None = None
    status_code: int | None = Field(default=None, ge=100, le=599)
    min_duration_ms: int | None = Field(default=None, ge=0)
    request_id: str | None = Field(default=None, max_length=128)
    limit: int = Field(default=500, ge=1, le=500)
    offset: int = Field(default=0, ge=0)


class ManualLogCleanup(BaseModel):
    model_config = ConfigDict(extra="forbid")
    api_key_id: str | None = None
    status_class: Literal["2xx", "3xx", "4xx", "5xx"] | None = None
    path: str | None = Field(default=None, max_length=200)
    since: datetime | None = None
    until: datetime | None = None
    status_code: int | None = Field(default=None, ge=100, le=599)
    min_duration_ms: int | None = Field(default=None, ge=0)
    request_id: str | None = Field(default=None, max_length=128)
    log_id: str | None = Field(default=None, max_length=36)
    dry_run: bool = True
    snapshot_at: datetime | None = None
    max_rows: int = Field(default=LOG_CLEANUP_BATCH, ge=1, le=LOG_CLEANUP_BATCH)


async def owned_key(session, key_id, user):
    row = await session.scalar(select(ApiKey).where(
        ApiKey.id == key_id, ApiKey.workspace_id == user.workspace_id).with_for_update())
    if row is None:
        raise HTTPException(404, "API Key 不存在")
    return row


@router.patch("/api-keys/{key_id}", response_model=ApiKeyOut)
async def edit_key(key_id: str, data: KeyUpdate, request: Request,
                   user: User = Depends(require_csrf), session: AsyncSession = Depends(get_session)):
    require_admin(user)
    user = await lock_key_operator(session, user)
    row = await owned_key(session, key_id, user)
    await require_key_management_access(session, row, user)
    for field in data.model_fields_set:
        value = getattr(data, field)
        if field == "scope":
            # Existing outbound subscriptions need explicit revocation; a
            # scope downgrade cannot silently leave write capability running.
            if value not in {"catalog:webhook", "full", "business:write", "operations:manage"} and ({"catalog:webhook", "full", "business:write", "operations:manage"}.intersection(row.scopes or ["full"])):
                from app.models import WatchRule
                active = await session.scalar(select(func.count()).select_from(WatchRule).where(
                    WatchRule.created_by_api_key_id == row.id, WatchRule.is_enabled.is_(True)))
                if active:
                    raise HTTPException(409, "请先停用该 Key 的 Webhook 订阅再降低权限")
            row.scopes = [value]
        elif field == "expires_in_days":
            row.expires_at = utcnow() + timedelta(days=value) if value is not None else None
        else:
            setattr(row, field, value)
    await write_audit(session, action="api_key.updated", user=user, request=request,
                      resource_type="api_key", resource_id=row.id,
                      metadata={"fields": sorted(data.model_fields_set)})
    await session.commit()
    manage, enable = (await key_management_permissions(session, [row], user))[row.id]
    return ApiKeyOut.model_validate(row).model_copy(update={"can_manage": manage, "can_enable": enable})


@router.post("/api-keys/{key_id}/rotate", response_model=ApiKeyCreated)
async def rotate_key(key_id: str, request: Request, response: Response, user: User = Depends(require_csrf),
                     session: AsyncSession = Depends(get_session)):
    require_admin(user)
    user = await lock_key_operator(session, user)
    row = await owned_key(session, key_id, user)
    await require_key_management_access(session, row, user)
    if not row.is_active or (row.expires_at is not None and ensure_utc(row.expires_at) <= utcnow()):
        raise HTTPException(409, "请先恢复 Key 的有效状态再轮换")
    raw = "psr_" + secrets.token_urlsafe(36)
    response.headers["Cache-Control"] = "no-store"
    row.key_hash, row.prefix, row.rotated_at = hash_api_key(raw), raw[:12], utcnow()
    await write_audit(session, action="api_key.rotated", user=user, request=request,
                      resource_type="api_key", resource_id=row.id)
    await session.commit()
    return ApiKeyCreated(id=row.id, name=row.name, prefix=row.prefix, key=raw,
                         created_at=row.created_at, expires_at=row.expires_at,
                         scope=(row.scopes or ["full"])[0])


@router.get("/api-governance/overview")
async def overview(user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session),
                   settings: Settings = Depends(get_settings)):
    require_admin(user)
    workspace = await session.get(Workspace, user.workspace_id)
    can_view_anonymous = await can_view_anonymous_logs(session, user, settings)
    days = workspace.api_log_retention_days or max(1, settings.open_api_log_retention_days)
    now = utcnow()
    scope = workspace_log_scope(user.workspace_id)
    total, oldest, eligible = (await session.execute(select(
        func.count(), func.min(ApiRequestLog.created_at),
        func.sum(case((ApiRequestLog.created_at < now - timedelta(days=days), 1), else_=0))
    ).where(scope))).one()
    count, errors, limited, slow, latency = (await session.execute(select(
        func.count(), func.sum(case((ApiRequestLog.status_code >= 400, 1), else_=0)),
        func.sum(case((ApiRequestLog.status_code == 429, 1), else_=0)),
        func.sum(case((ApiRequestLog.duration_ms >= 1000, 1), else_=0)),
        func.avg(ApiRequestLog.duration_ms)
    ).where(scope, ApiRequestLog.created_at >= now - timedelta(hours=24)))).one()
    anonymous = (await session.scalar(select(func.count()).select_from(ApiRequestLog).where(
        ApiRequestLog.api_key_id.is_(None), ApiRequestLog.created_at >= now - timedelta(hours=24)))) if can_view_anonymous else 0
    return {"retention_days": days, "retention_override": workspace.api_log_retention_days,
            "default_retention_days": max(1, settings.open_api_log_retention_days),
            "last_cleanup_at": workspace.api_log_last_cleanup_at, "total_logs": total,
            "oldest_log_at": oldest, "cleanup_eligible": int(eligible or 0),
            "cleanup_batch_size": LOG_CLEANUP_BATCH, "requests_24h": count,
            "errors_24h": int(errors or 0), "rate_limited_24h": int(limited or 0),
            "slow_requests_24h": int(slow or 0), "avg_duration_ms": round(float(latency or 0), 1),
            "anonymous_24h": int(anonymous or 0), "can_view_anonymous_logs": can_view_anonymous,
            "quota_reset_at": now.replace(
                minute=0, second=0, microsecond=0) + timedelta(hours=1),
            "subscriptions_enabled": settings.open_api_subscriptions_enabled,
            "default_rate_limit_per_hour": settings.open_api_rate_limit_per_hour}


@router.put("/api-governance/log-policy")
async def update_policy(data: LogPolicy, request: Request, user: User = Depends(require_csrf),
                        session: AsyncSession = Depends(get_session)):
    require_admin(user)
    workspace = await session.get(Workspace, user.workspace_id)
    workspace.api_log_retention_days = data.retention_days
    await write_audit(session, action="api_logs.policy_updated", user=user, request=request,
                      resource_type="workspace", resource_id=workspace.id,
                      metadata={"retention_days": data.retention_days})
    await session.commit()
    return {"retention_days": data.retention_days}


@router.post("/api-governance/log-cleanup")
async def cleanup_logs(data: LogCleanup, request: Request, user: User = Depends(require_csrf),
                       session: AsyncSession = Depends(get_session)):
    require_admin(user)
    latest_cutoff = utcnow() - timedelta(days=data.older_than_days)
    cutoff = ensure_utc(data.cutoff) if data.cutoff else latest_cutoff
    if cutoff > latest_cutoff:
        raise HTTPException(422, "清理截止时间不能晚于保留期边界")
    conditions = (workspace_log_scope(user.workspace_id), ApiRequestLog.created_at < cutoff)
    matched = int(await session.scalar(select(func.count()).select_from(ApiRequestLog).where(*conditions)) or 0)
    deleted = 0
    if not data.dry_run:
        deleted = await prune_api_logs(session, cutoff, workspace_id=user.workspace_id)
        workspace = await session.get(Workspace, user.workspace_id)
        workspace.api_log_last_cleanup_at = utcnow()
        await write_audit(session, action="api_logs.cleaned", user=user, request=request,
                          resource_type="workspace", resource_id=user.workspace_id,
                          metadata={"cutoff": cutoff.isoformat(), "deleted": deleted})
        await session.commit()
    remaining = int(await session.scalar(select(func.count()).select_from(ApiRequestLog).where(*conditions)) or 0)
    return {"dry_run": data.dry_run, "cutoff": cutoff, "matched": matched,
            "deleted": deleted, "remaining": remaining, "batch_size": LOG_CLEANUP_BATCH}


@router.post("/api-governance/logs/manual-cleanup")
async def manual_cleanup_logs(data: ManualLogCleanup, request: Request,
                              user: User = Depends(require_csrf),
                              session: AsyncSession = Depends(get_session),
                              settings: Settings = Depends(get_settings)):
    """Clear one or a bounded batch of matching visible records, regardless of age."""
    from app.services.api_log_filters import log_conditions

    require_admin(user)
    now = utcnow()
    if not data.dry_run and data.snapshot_at is None:
        raise HTTPException(422, "请先预览并使用预览时间执行清理")
    snapshot_at = ensure_utc(data.snapshot_at) if data.snapshot_at else now
    if snapshot_at > now:
        raise HTTPException(422, "预览时间不能位于未来")
    can_view_anonymous = await can_view_anonymous_logs(session, user, settings)
    conditions = log_conditions(
        workspace_id=user.workspace_id, can_view_anonymous=can_view_anonymous,
        **data.model_dump(include={"api_key_id", "status_class", "path", "since", "until",
                                   "status_code", "min_duration_ms", "request_id"}),
    )
    conditions.append(ApiRequestLog.created_at <= snapshot_at)
    if data.log_id:
        conditions.append(ApiRequestLog.id == data.log_id)
    matched = int(await session.scalar(select(func.count()).select_from(ApiRequestLog).where(*conditions)) or 0)
    includes_anonymous = can_view_anonymous and bool(await session.scalar(
        select(func.count()).select_from(ApiRequestLog).where(*conditions, ApiRequestLog.api_key_id.is_(None))))
    deleted = 0
    if not data.dry_run:
        ids = (select(ApiRequestLog.id).where(*conditions)
               .order_by(ApiRequestLog.created_at, ApiRequestLog.id).limit(min(data.max_rows, LOG_CLEANUP_BATCH)))
        result = await session.execute(delete(ApiRequestLog).where(ApiRequestLog.id.in_(ids)))
        deleted = int(result.rowcount or 0)
        workspace = await session.get(Workspace, user.workspace_id)
        workspace.api_log_last_cleanup_at = now
        await write_audit(session, action="api_logs.manual_cleaned", user=user, request=request,
                          resource_type="workspace", resource_id=user.workspace_id,
                          metadata={"snapshot_at": snapshot_at.isoformat(), "deleted": deleted,
                                    "single": bool(data.log_id),
                                    "includes_anonymous": includes_anonymous})
        await session.commit()
    remaining = int(await session.scalar(select(func.count()).select_from(ApiRequestLog).where(*conditions)) or 0)
    return {"dry_run": data.dry_run, "snapshot_at": snapshot_at, "matched": matched,
            "deleted": deleted, "remaining": remaining, "batch_size": LOG_CLEANUP_BATCH,
            "includes_anonymous": includes_anonymous}


@router.get("/api-governance/log-export")
async def export_logs(request: Request, params: Annotated[LogExportQuery, Query()],
                      user: User = Depends(get_current_user),
                      session: AsyncSession = Depends(get_session),
                      settings: Settings = Depends(get_settings)):
    require_admin(user)
    from app.api import list_api_request_logs, _safe_csv_cell
    page = await list_api_request_logs(user=user, session=session, settings=settings, **params.model_dump())
    output = io.StringIO()
    writer = csv.writer(output)
    fields = ["created_at", "request_id", "key_name", "key_prefix", "method", "path", "status_code", "duration_ms", "client_ip"]
    writer.writerow(fields)
    for item in page.items:
        row = item.model_dump()
        writer.writerow([_safe_csv_cell(str(row[field] if row[field] is not None else "")) for field in fields])
    await write_audit(session, action="api_logs.exported", user=user, request=request,
                      resource_type="workspace", resource_id=user.workspace_id, metadata={"rows": len(page.items)})
    await session.commit()
    return Response("\ufeff" + output.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="api-request-logs.csv"',
                             "X-Export-Total": str(page.total), "Cache-Control": "no-store"})
