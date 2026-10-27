"""Shared visibility and filter rules for listing and manually clearing API logs."""
from datetime import datetime

from fastapi import HTTPException
from sqlalchemy import or_, select

from app.models import ApiKey, ApiRequestLog
from app.services.normalization import like_escape
from app.timeutil import ensure_utc


def log_conditions(*, workspace_id: str, can_view_anonymous: bool,
                   api_key_id: str | None = None, status_class: str | None = None,
                   path: str | None = None, since: datetime | None = None,
                   until: datetime | None = None, status_code: int | None = None,
                   min_duration_ms: int | None = None, request_id: str | None = None):
    if api_key_id == "anonymous" and not can_view_anonymous:
        raise HTTPException(status_code=403, detail="匿名日志仅限部署工作区所有者查看")
    if since is not None and until is not None and ensure_utc(since) >= ensure_utc(until):
        raise HTTPException(status_code=422, detail="开始时间必须早于结束时间")
    scope = ApiRequestLog.api_key_id.in_(select(ApiKey.id).where(ApiKey.workspace_id == workspace_id))
    if can_view_anonymous:
        scope = or_(scope, ApiRequestLog.api_key_id.is_(None))
    conditions = [scope]
    if since is not None:
        conditions.append(ApiRequestLog.created_at >= ensure_utc(since))
    if until is not None:
        conditions.append(ApiRequestLog.created_at < ensure_utc(until))
    if status_code is not None:
        conditions.append(ApiRequestLog.status_code == status_code)
    if min_duration_ms is not None:
        conditions.append(ApiRequestLog.duration_ms >= min_duration_ms)
    if request_id:
        conditions.append(ApiRequestLog.request_id == request_id)
    if api_key_id == "anonymous":
        conditions.append(ApiRequestLog.api_key_id.is_(None))
    elif api_key_id:
        conditions.append(ApiRequestLog.api_key_id == api_key_id)
    if status_class:
        lower = int(status_class[0]) * 100
        conditions.append(ApiRequestLog.status_code >= lower)
        if lower < 500:
            conditions.append(ApiRequestLog.status_code < lower + 100)
    if path:
        conditions.append(ApiRequestLog.path.ilike(f"%{like_escape(path.strip())}%", escape="\\"))
    return conditions
