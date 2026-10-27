from __future__ import annotations

from starlette._utils import get_route_path

import csv
import hashlib
import io
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import case, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.algorithms.versions import normalize_version
from app.config import Settings, get_settings
from app.db import get_session
from app.importer import build_import_template, infer_source_type
from app.models import (
    ImportBatch,
    ImportStatus,
    LibraryItemStatus,
    MonitorEvent,
    MonitorSourceType,
    MonitoringCheck,
    ReviewStatus,
    SearchRequest,
    SoftwareLibraryItem,
    TaskRecord,
    UpdateReviewCase,
    TaskStatus,
    User,
    UserRole,
    VersionObservation,
)
from app.security import get_current_user, require_csrf, require_role, require_role_csrf
from app.services.audit import write_audit
from app.services.api_access import can_manage_shared_runtime
from app.services.history_visibility import hide_workspace_history, restore_workspace_history
from app.services.normalization import normalize_name, like_escape
from app.routing import monitor_subject, search_subject
from app.tasks import create_task

from app.timeutil import utcnow

router = APIRouter(prefix="/api/v1", tags=["software-library"])


def safe_csv_cell(value: Any) -> Any:
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


class LibraryItemCreate(BaseModel):
    name: str = Field(min_length=1, max_length=500)
    publisher: str | None = Field(default=None, max_length=500)
    aliases: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    official_url: str | None = None
    source_type: MonitorSourceType = MonitorSourceType.AUTO
    source_ref: str | None = None
    source_config: dict[str, Any] = Field(default_factory=dict)
    current_version: str | None = Field(default=None, max_length=200)
    version_channel: str = Field(default="stable", max_length=40)
    check_interval_minutes: int = Field(default=360, ge=15, le=43200)
    priority: int = Field(default=50, ge=0, le=100)
    is_enabled: bool = True
    notify_on_update: bool = True
    check_now: bool = True

    @field_validator("name", "version_channel")
    @classmethod
    def nonblank_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("名称和版本通道不能为空")
        return value.strip()


class LibraryItemUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=500)
    publisher: str | None = Field(default=None, max_length=500)
    aliases: list[str] | None = None
    tags: list[str] | None = None
    official_url: str | None = None
    source_type: MonitorSourceType | None = None
    source_ref: str | None = None
    source_config: dict[str, Any] | None = None
    current_version: str | None = Field(default=None, max_length=200)
    version_channel: str | None = Field(default=None, max_length=40)
    check_interval_minutes: int | None = Field(default=None, ge=15, le=43200)
    priority: int | None = Field(default=None, ge=0, le=100)
    is_enabled: bool | None = None
    notify_on_update: bool | None = None

    @field_validator("name", "aliases", "tags", "source_type", "source_config", "version_channel", "check_interval_minutes", "priority", "is_enabled", "notify_on_update", mode="before")
    @classmethod
    def required_patch_values(cls, value):
        if value is None:
            raise ValueError("字段不能为 null；不修改时请省略字段")
        return value

    @field_validator("name", "version_channel")
    @classmethod
    def nonblank_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("名称和版本通道不能为空")
        return value.strip()


class ImportOptions(BaseModel):
    default_interval_minutes: int = Field(default=360, ge=15, le=43200)
    check_after_import: bool = True


class SearchCreate(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    publisher: str | None = Field(default=None, max_length=500)
    official_url: str | None = None
    source_type: MonitorSourceType = MonitorSourceType.AUTO
    source_ref: str | None = None
    source_config: dict[str, Any] = Field(default_factory=dict)


def item_dict(item: SoftwareLibraryItem, pending_review: bool = False) -> dict[str, Any]:
    return {
        "id": item.id,
        "workspace_id": item.workspace_id,
        "name": item.name,
        "publisher": item.publisher,
        "aliases": item.aliases or [],
        "tags": item.tags or [],
        "official_url": item.official_url,
        "source_type": item.source_type.value,
        "source_ref": item.source_ref,
        "source_config": item.source_config or {},
        "current_version": item.current_version,
        "normalized_version": item.normalized_version,
        "version_channel": item.version_channel,
        "confidence": item.confidence,
        "evidence_count": item.evidence_count,
        "check_interval_minutes": item.check_interval_minutes,
        "priority": item.priority,
        "status": item.status.value,
        "pending_review": pending_review,
        "is_enabled": item.is_enabled,
        "notify_on_update": item.notify_on_update,
        "last_checked_at": item.last_checked_at,
        "last_success_at": item.last_success_at,
        "next_check_at": item.next_check_at,
        "consecutive_failures": item.consecutive_failures,
        "last_error": item.last_error,
        "created_at": item.created_at,
        "updated_at": item.updated_at,
    }


def import_dict(batch: ImportBatch) -> dict[str, Any]:
    return {
        "id": batch.id,
        "filename": batch.filename,
        "hidden_at": batch.hidden_at,
        "status": batch.status.value,
        "total_rows": batch.total_rows,
        "valid_rows": batch.valid_rows,
        "imported_rows": batch.imported_rows,
        "updated_rows": batch.updated_rows,
        "skipped_rows": batch.skipped_rows,
        "error_rows": batch.error_rows,
        "errors": batch.errors_json or [],
        "options": batch.options_json or {},
        "created_at": batch.created_at,
        "started_at": batch.started_at,
        "finished_at": batch.finished_at,
    }


@router.get("/library/stats")
async def library_stats(user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    now = utcnow()
    statement = select(
        func.count(SoftwareLibraryItem.id),
        func.sum(case((SoftwareLibraryItem.is_enabled.is_(True), 1), else_=0)),
        func.sum(case((SoftwareLibraryItem.status == LibraryItemStatus.ERROR, 1), else_=0)),
        func.sum(case(((SoftwareLibraryItem.is_enabled.is_(True)) & (SoftwareLibraryItem.next_check_at <= now), 1), else_=0)),
        func.sum(case(((SoftwareLibraryItem.current_version.is_not(None)) & (SoftwareLibraryItem.confidence >= 0.7), 1), else_=0)),
    ).where(SoftwareLibraryItem.workspace_id == user.workspace_id)
    total, enabled, errors, due, verified = (await session.execute(statement)).one()
    return {
        "total": int(total or 0),
        "enabled": int(enabled or 0),
        "errors": int(errors or 0),
        "due": int(due or 0),
        "verified_versions": int(verified or 0),
    }


@router.get("/library/items")
async def list_library_items(
    q: str = "",
    status_filter: str = Query(default="", alias="status"),
    enabled: bool | None = None,
    limit: int = Query(default=100, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> list[dict[str, Any]]:
    statement = select(SoftwareLibraryItem).where(SoftwareLibraryItem.workspace_id == user.workspace_id)
    if q.strip():
        pattern = f"%{like_escape(q.strip())}%"
        statement = statement.where(or_(SoftwareLibraryItem.name.ilike(pattern, escape="\\"), SoftwareLibraryItem.publisher.ilike(pattern, escape="\\")))
    if status_filter:
        try:
            statement = statement.where(SoftwareLibraryItem.status == LibraryItemStatus(status_filter))
        except ValueError as exc:
            raise HTTPException(400, "无效状态") from exc
    if enabled is not None:
        statement = statement.where(SoftwareLibraryItem.is_enabled == enabled)
    rows = list((await session.scalars(statement.order_by(SoftwareLibraryItem.updated_at.desc()).offset(offset).limit(limit))).all())
    if not rows:
        return []
    # Latest check per item: surface pending-review state so the UI never shows
    # a stale baseline as the "latest version" while a review is in flight.
    checks = list(
        (
            await session.execute(
                select(
                    MonitoringCheck.library_item_id,
                    MonitoringCheck.evidence_summary,
                )
                .where(MonitoringCheck.library_item_id.in_([r.id for r in rows]))
                .order_by(MonitoringCheck.created_at.desc())
            )
        ).all()
    )
    latest_review: dict[str, bool] = {}
    for item_id, summary in checks:
        if item_id in latest_review:
            continue
        latest_review[item_id] = bool((summary or {}).get("review_pending"))
    return [item_dict(row, pending_review=latest_review.get(row.id, False)) for row in rows]


@router.post("/library/items", status_code=status.HTTP_201_CREATED)
async def create_library_item(
    data: LibraryItemCreate,
    request: Request,
    user: User = Depends(require_role_csrf(UserRole.OWNER, UserRole.ADMIN)),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    normalized = normalize_name(data.name)
    existing = await session.scalar(
        select(SoftwareLibraryItem).where(
            SoftwareLibraryItem.workspace_id == user.workspace_id,
            SoftwareLibraryItem.normalized_name == normalized,
            SoftwareLibraryItem.source_type == data.source_type,
            SoftwareLibraryItem.source_ref == data.source_ref,
        )
    )
    if existing:
        raise HTTPException(409, "监控库中已存在相同软件和来源")
    item = SoftwareLibraryItem(
        workspace_id=user.workspace_id,
        name=data.name.strip(),
        normalized_name=normalized,
        publisher=data.publisher.strip() if data.publisher else None,
        aliases=sorted(set(data.aliases)),
        tags=sorted(set(data.tags)),
        official_url=data.official_url,
        source_type=data.source_type,
        source_ref=data.source_ref,
        source_config=data.source_config,
        current_version=data.current_version,
        normalized_version=normalize_version(data.current_version),
        version_channel=data.version_channel.casefold(),
        check_interval_minutes=data.check_interval_minutes,
        priority=data.priority,
        is_enabled=data.is_enabled,
        notify_on_update=data.notify_on_update,
        status=LibraryItemStatus.ACTIVE if data.is_enabled else LibraryItemStatus.PAUSED,
        next_check_at=utcnow(),
        created_by_user_id=user.id,
    )
    session.add(item)
    await session.flush()
    task_id = None
    if data.check_now and item.is_enabled:
        task, _ = await create_task(
            session,
            task_type="monitor.check",
            subject=monitor_subject(item.source_type),
            dedupe_key=f"manual-create:{item.id}:{uuid.uuid4().hex}",
            payload={"library_item_id": item.id, "trigger": "manual"},
            workspace_id=user.workspace_id,
            priority=item.priority,
        )
        task_id = task.id
    await write_audit(session, action="library.item_created", user=user, request=request, resource_type="library_item", resource_id=item.id)
    await session.commit()
    return {**item_dict(item), "task_id": task_id}


@router.patch("/library/items/{item_id}")
async def update_library_item(
    item_id: str,
    data: LibraryItemUpdate,
    request: Request,
    user: User = Depends(require_role_csrf(UserRole.OWNER, UserRole.ADMIN)),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    item = await session.get(SoftwareLibraryItem, item_id)
    if item is None or item.workspace_id != user.workspace_id:
        raise HTTPException(404, "软件不存在")
    values = data.model_dump(exclude_unset=True)
    if "name" in values:
        values["name"] = values["name"].strip()
        values["normalized_name"] = normalize_name(values["name"])
    if "current_version" in values:
        values["normalized_version"] = normalize_version(values["current_version"])
    if "version_channel" in values and values["version_channel"]:
        # 与 POST 建档(:255)、importer 同款归一化：engine.resolve 以
        # `version_channel == "stable"` 判定 stable_only，写 "Stable" 会让
        # 预发布过滤静默失效。audit metadata 记录的已是归一后值，天然一致。
        values["version_channel"] = values["version_channel"].casefold()
    for key, value in values.items():
        setattr(item, key, value)
    if "is_enabled" in values:
        item.status = LibraryItemStatus.ACTIVE if item.is_enabled else LibraryItemStatus.PAUSED
        if item.is_enabled:
            item.next_check_at = utcnow()
    await write_audit(session, action="library.item_updated", user=user, request=request, resource_type="library_item", resource_id=item.id, metadata=values)
    await session.commit()
    return item_dict(item)


@router.delete("/library/items/{item_id}")
async def delete_library_item(
    item_id: str,
    request: Request,
    user: User = Depends(require_role_csrf(UserRole.OWNER, UserRole.ADMIN)),
    session: AsyncSession = Depends(get_session),
) -> dict[str, str]:
    item = await session.get(SoftwareLibraryItem, item_id)
    if item is None or item.workspace_id != user.workspace_id:
        raise HTTPException(404, "软件不存在")
    await write_audit(session, action="library.item_deleted", user=user, request=request, resource_type="library_item", resource_id=item.id, metadata={"name": item.name})
    await session.delete(item)
    await session.commit()
    return {"status": "deleted"}


@router.post("/library/items/{item_id}/check")
async def check_library_item(
    item_id: str,
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    item = await session.get(SoftwareLibraryItem, item_id)
    if item is None or item.workspace_id != user.workspace_id:
        raise HTTPException(404, "软件不存在")
    request_bucket = int(utcnow().timestamp() // 60)
    task, _ = await create_task(
        session,
        task_type="monitor.check",
        subject=monitor_subject(item.source_type),
        dedupe_key=f"manual:{item.id}:{request_bucket}",
        payload={"library_item_id": item.id, "trigger": "manual"},
        workspace_id=user.workspace_id,
        priority=100,
    )
    item.next_check_at = utcnow()
    await write_audit(session, action="library.check_requested", user=user, request=request, resource_type="library_item", resource_id=item.id)
    await session.commit()
    return {"task_id": task.id, "status": task.status.value}


@router.post("/library/checks/{check_id}/acknowledge")
async def acknowledge_library_check(
    check_id: str,
    request: Request,
    user: User = Depends(require_role_csrf(UserRole.OWNER, UserRole.ADMIN)),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Mark an applied update as handled in the update ledger."""
    check = await session.get(MonitoringCheck, check_id)
    if check is None or check.workspace_id != user.workspace_id:
        raise HTTPException(404, "检查记录不存在")
    # The owning library item must still exist: acknowledging an orphaned check
    # (item deleted) would write a ledger entry no UI can ever show.
    item = await session.get(SoftwareLibraryItem, check.library_item_id)
    if item is None or item.workspace_id != user.workspace_id:
        raise HTTPException(404, "监控条目不存在")
    # A pending review must be resolved through the review queue — acknowledging
    # here would bypass the human gate that decides whether the update applies.
    if (check.evidence_summary or {}).get("review_pending"):
        review_id = (check.evidence_summary or {}).get("review_id")
        if review_id:
            review = await session.get(UpdateReviewCase, review_id)
            if review is not None and review.status == ReviewStatus.PENDING:
                raise HTTPException(409, "该更新仍在复核队列中，请先在「质量与复核」处理")
    if check.acknowledged_at:
        # Idempotent: already acknowledged — return existing state unchanged.
        return {
            "id": check.id,
            "acknowledged_at": check.acknowledged_at,
            "acknowledged_by": check.acknowledged_by,
            "already": True,
        }
    check.acknowledged_at = utcnow()
    check.acknowledged_by = user.display_name or user.email
    await write_audit(
        session, action="library.update_acknowledged", user=user, request=request,
        resource_type="library_check", resource_id=check.id,
    )
    await session.commit()
    return {"id": check.id, "acknowledged_at": check.acknowledged_at, "acknowledged_by": check.acknowledged_by}


@router.post("/library/check-all")
async def check_all_library_items(
    request: Request,
    user: User = Depends(require_role_csrf(UserRole.OWNER, UserRole.ADMIN)),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    active = await session.scalar(
        select(TaskRecord).where(
            TaskRecord.workspace_id == user.workspace_id,
            TaskRecord.task_type == "library.check_all",
            TaskRecord.status.in_([TaskStatus.QUEUED, TaskStatus.DISPATCHED, TaskStatus.RUNNING, TaskStatus.RETRY]),
        ).order_by(TaskRecord.created_at.desc())
    )
    if active is not None:
        return {"task_id": active.id, "status": active.status.value, "existing": True}
    task, _ = await create_task(
        session,
        task_type="library.check_all",
        subject="radar.task.bulk",
        dedupe_key=f"manual-all:{user.workspace_id}:{uuid.uuid4().hex}",
        payload={},
        workspace_id=user.workspace_id,
        priority=85,
    )
    await write_audit(session, action="library.check_all_requested", user=user, request=request, resource_type="library", resource_id=task.id)
    await session.commit()
    return {"task_id": task.id, "status": task.status.value}


@router.get("/library/items/{item_id}/history")
async def library_item_history(
    item_id: str,
    limit: int = Query(default=50, ge=1, le=500),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    item = await session.get(SoftwareLibraryItem, item_id)
    if item is None or item.workspace_id != user.workspace_id:
        raise HTTPException(404, "软件不存在")
    checks = list((await session.scalars(select(MonitoringCheck).where(MonitoringCheck.library_item_id == item.id).order_by(MonitoringCheck.created_at.desc()).limit(limit))).all())
    observations = list((await session.scalars(select(VersionObservation).where(VersionObservation.library_item_id == item.id).order_by(VersionObservation.fetched_at.desc()).limit(limit * 5))).all())
    events = list((await session.scalars(select(MonitorEvent).where(MonitorEvent.library_item_id == item.id).order_by(MonitorEvent.created_at.desc()).limit(limit))).all())
    # Resolve live review status (checks snapshot review_pending at creation;
    # the ledger should reflect whether the review was actually approved or
    # rejected since then).
    review_ids = {
        (row.evidence_summary or {}).get("review_id")
        for row in checks
        if (row.evidence_summary or {}).get("review_id")
    }
    review_status: dict[str, str] = {}
    if review_ids:
        for review in (
            await session.scalars(select(UpdateReviewCase).where(UpdateReviewCase.id.in_(review_ids)))
        ).all():
            review_status[review.id] = review.status.value
    return {
        "item": item_dict(item),
        "checks": [
            {
                "id": row.id,
                "trigger": row.trigger.value,
                "status": row.status.value,
                "old_version": row.old_version,
                "selected_version": row.selected_version,
                "changed": row.changed,
                "confidence": row.confidence,
                "evidence_summary": row.evidence_summary,
                "error": row.error,
                "created_at": row.created_at,
                "finished_at": row.finished_at,
                "acknowledged_at": row.acknowledged_at,
                "acknowledged_by": row.acknowledged_by,
            }
            for row in checks
        ],
        # Update ledger: only checks that actually changed the version.
        "updates": [
            {
                "check_id": row.id,
                "trigger": row.trigger.value,
                "old_version": row.old_version,
                "new_version": row.selected_version,
                "confidence": row.confidence,
                "created_at": row.created_at,
                "acknowledged_at": row.acknowledged_at,
                "acknowledged_by": row.acknowledged_by,
                "review_pending": bool((row.evidence_summary or {}).get("review_pending")),
                "review_id": (row.evidence_summary or {}).get("review_id"),
                # live status of the linked review case ("" when none)
                "review_status": review_status.get((row.evidence_summary or {}).get("review_id"), ""),
                "selected_source": (row.evidence_summary or {})
                .get("diagnostics", [{}])[0]
                .get("resolver")
                if (row.evidence_summary or {}).get("diagnostics")
                else None,
            }
            for row in checks
            if row.changed
        ],
        "observations": [
            {"id": row.id, "check_id": row.check_id, "source_type": row.source_type, "source_name": row.source_name, "source_url": row.source_url, "observed_version": row.observed_version, "normalized_version": row.normalized_version, "channel": row.channel, "published_at": row.published_at, "fetched_at": row.fetched_at, "source_trust": row.source_trust, "identity_score": row.identity_score, "freshness_score": row.freshness_score, "consensus_score": row.consensus_score, "final_score": row.final_score, "is_selected": row.is_selected, "evidence": row.evidence_json}
            for row in observations
        ],
        "events": [
            {"id": row.id, "old_version": row.old_version, "new_version": row.new_version, "confidence": row.confidence, "payload": row.payload_json, "created_at": row.created_at}
            for row in events
        ],
    }


@router.get("/library/export.csv")
async def export_library(user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session), request: Request = None) -> StreamingResponse:
    rows = list((await session.scalars(select(SoftwareLibraryItem).where(SoftwareLibraryItem.workspace_id == user.workspace_id).order_by(SoftwareLibraryItem.name))).all())
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["软件名称", "发布者", "官网", "来源类型", "来源标识", "当前版本", "可信度", "监控间隔分钟", "状态", "下次检查", "标签"])
    sanitize=lambda value:value
    if request is not None and get_route_path(request.scope).startswith('/api/v1/open/business/') and 'full' not in getattr(request.state,'open_business_scopes',set()):
        from app.business_api import redact_business_data
        sanitize=redact_business_data
    for row in rows:
        writer.writerow([safe_csv_cell(sanitize(value)) for value in [row.name, row.publisher, row.official_url, row.source_type.value, row.source_ref, row.current_version, row.confidence, row.check_interval_minutes, row.status.value, row.next_check_at.isoformat(), ",".join(row.tags or [])]])
    return StreamingResponse(iter(["\ufeff" + output.getvalue()]), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": "attachment; filename=software-library.csv"})


@router.get("/library/import-template.xlsx")
async def import_template(_: User = Depends(get_current_user)) -> Response:
    return Response(build_import_template(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers={"Content-Disposition": "attachment; filename=software-monitor-template.xlsx"})


@router.post("/library/imports", status_code=status.HTTP_202_ACCEPTED)
async def create_import(
    request: Request,
    file: UploadFile = File(...),
    default_interval_minutes: int = 360,
    check_after_import: bool = True,
    user: User = Depends(require_role_csrf(UserRole.OWNER, UserRole.ADMIN)),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    pending = await session.scalar(
        select(func.count()).select_from(ImportBatch).where(
            ImportBatch.workspace_id == user.workspace_id,
            ImportBatch.status.in_([ImportStatus.QUEUED, ImportStatus.PROCESSING]),
        )
    )
    if int(pending or 0) >= settings.import_max_pending_per_workspace:
        raise HTTPException(429, "待处理导入任务过多，请等待现有任务完成")
    suffix = Path(file.filename or "").suffix.casefold()
    if suffix not in {".xlsx", ".xlsm", ".csv"}:
        raise HTTPException(400, "仅支持 .xlsx、.xlsm、.csv")
    import_id = str(uuid.uuid4())
    target_dir = settings.import_dir / user.workspace_id
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{import_id}{suffix}"
    digest = hashlib.sha256()
    size = 0
    with target.open("wb") as handle:
        while chunk := await file.read(1024 * 1024):
            size += len(chunk)
            if size > settings.import_max_bytes:
                handle.close()
                target.unlink(missing_ok=True)
                raise HTTPException(413, f"文件超过 {settings.import_max_bytes // 1024 // 1024} MB 限制")
            digest.update(chunk)
            handle.write(chunk)
    batch = ImportBatch(
        id=import_id,
        workspace_id=user.workspace_id,
        filename=Path(file.filename or target.name).name,
        storage_path=str(target),
        sha256=digest.hexdigest(),
        options_json={"default_interval_minutes": max(settings.monitor_min_interval_minutes, min(settings.monitor_max_interval_minutes, default_interval_minutes)), "check_after_import": check_after_import},
        created_by_user_id=user.id,
    )
    session.add(batch)
    await session.flush()
    task, _ = await create_task(
        session,
        task_type="library.import",
        subject="radar.task.import",
        dedupe_key=f"import:{batch.id}",
        payload={"import_batch_id": batch.id},
        workspace_id=user.workspace_id,
        priority=80,
    )
    await write_audit(session, action="library.import_created", user=user, request=request, resource_type="import_batch", resource_id=batch.id, metadata={"filename": batch.filename, "size": size, "sha256": batch.sha256})
    await session.commit()
    return {**import_dict(batch), "task_id": task.id}


@router.get("/library/imports")
async def list_imports(limit: int = Query(default=50, ge=1, le=500), offset: int = Query(0, ge=0), include_hidden: bool = False, hidden_only: bool = False, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> list[dict[str, Any]]:
    statement = select(ImportBatch).where(ImportBatch.workspace_id == user.workspace_id)
    active_task = select(TaskRecord.id).where(
        TaskRecord.workspace_id == ImportBatch.workspace_id,
        TaskRecord.dedupe_key == ("import:" + ImportBatch.id),
        TaskRecord.status.in_([TaskStatus.QUEUED, TaskStatus.DISPATCHED, TaskStatus.RUNNING, TaskStatus.RETRY]),
    ).exists()
    if hidden_only:
        statement = statement.where(ImportBatch.hidden_at.is_not(None),
                                    ImportBatch.status.not_in([ImportStatus.QUEUED, ImportStatus.PROCESSING]), ~active_task)
    elif not include_hidden:
        statement = statement.where(or_(ImportBatch.hidden_at.is_(None),
                                        ImportBatch.status.in_([ImportStatus.QUEUED, ImportStatus.PROCESSING]), active_task))
    rows = list((await session.scalars(statement.order_by(ImportBatch.created_at.desc(), ImportBatch.id.desc()).offset(offset).limit(limit))).all())
    keys = [f"import:{row.id}" for row in rows]
    active_keys = set((await session.scalars(select(TaskRecord.dedupe_key).where(
        TaskRecord.workspace_id == user.workspace_id, TaskRecord.dedupe_key.in_(keys),
        TaskRecord.status.in_([TaskStatus.QUEUED, TaskStatus.DISPATCHED, TaskStatus.RUNNING, TaskStatus.RETRY]),
    ))).all()) if keys else set()
    return [{**import_dict(row), "active_task": f"import:{row.id}" in active_keys} for row in rows]


@router.post("/library/imports/{batch_id}/hide", status_code=204)
async def hide_import_batch(batch_id: str, request: Request,
                            user: User = Depends(require_role_csrf(UserRole.OWNER, UserRole.ADMIN)),
                            session: AsyncSession = Depends(get_session)) -> Response:
    active_statuses = [TaskStatus.QUEUED, TaskStatus.DISPATCHED, TaskStatus.RUNNING, TaskStatus.RETRY]
    task = await session.scalar(select(TaskRecord).where(
        TaskRecord.workspace_id == user.workspace_id, TaskRecord.dedupe_key == f"import:{batch_id}",
    ).with_for_update())
    if task and task.status in active_statuses:
        raise HTTPException(409, "关联导入任务仍在执行或等待重试")
    active_task = select(TaskRecord.id).where(
        TaskRecord.workspace_id == user.workspace_id, TaskRecord.dedupe_key == f"import:{batch_id}",
        TaskRecord.status.in_(active_statuses),
    ).exists()
    return await hide_workspace_history(session, ImportBatch, batch_id, user, request,
        allowed_statuses=[ImportStatus.SUCCEEDED, ImportStatus.PARTIAL, ImportStatus.FAILED],
        action="library.import_hidden", resource_type="import_batch", extra_conditions=[~active_task])


@router.post("/library/imports/{batch_id}/restore", status_code=204)
async def restore_import_batch(batch_id: str, request: Request,
                               user: User = Depends(require_role_csrf(UserRole.OWNER, UserRole.ADMIN)),
                               session: AsyncSession = Depends(get_session)) -> Response:
    return await restore_workspace_history(session, ImportBatch, batch_id, user, request,
        action="library.import_restored", resource_type="import_batch")


@router.post("/search/resolve", status_code=status.HTTP_202_ACCEPTED)
async def create_search(
    data: SearchCreate,
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    pending = await session.scalar(
        select(func.count()).select_from(SearchRequest).where(
            SearchRequest.workspace_id == user.workspace_id,
            SearchRequest.status.in_([TaskStatus.QUEUED, TaskStatus.DISPATCHED, TaskStatus.RUNNING, TaskStatus.RETRY]),
        )
    )
    if int(pending or 0) >= settings.search_max_pending_per_workspace:
        raise HTTPException(429, "待处理搜索任务过多，请稍后再试")
    search = SearchRequest(
        workspace_id=user.workspace_id,
        query=data.query.strip(),
        publisher=data.publisher,
        official_url=data.official_url,
        source_type=data.source_type,
        source_ref=data.source_ref,
        created_by_user_id=user.id,
    )
    session.add(search)
    await session.flush()
    task, _ = await create_task(
        session,
        task_type="software.search",
        subject=search_subject(search.source_type),
        dedupe_key=f"search:{search.id}",
        payload={"search_request_id": search.id, "source_config": data.source_config},
        workspace_id=user.workspace_id,
        priority=100,
    )
    await write_audit(session, action="search.created", user=user, request=request, resource_type="search_request", resource_id=search.id, metadata={"query": search.query, "source_type": search.source_type.value})
    await session.commit()
    return {"id": search.id, "task_id": task.id, "status": search.status.value}


@router.get("/search/requests/{request_id}")
async def get_search(request_id: str, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    row = await session.get(SearchRequest, request_id)
    if row is None or row.workspace_id != user.workspace_id:
        raise HTTPException(404, "搜索请求不存在")
    return {"id": row.id, "query": row.query, "publisher": row.publisher, "official_url": row.official_url, "source_type": row.source_type.value, "source_ref": row.source_ref, "status": row.status.value, "result": row.result_json, "error": row.error, "created_at": row.created_at, "finished_at": row.finished_at}


@router.get("/tasks")
async def list_tasks(
    task_type: str = "",
    task_status: str = Query(default="", alias="status"),
    include_hidden: bool = False,
    hidden_only: bool = False,
    limit: int = Query(default=100, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    task_id: str = '',
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> list[dict[str, Any]]:
    statement = select(TaskRecord).where(
        or_(TaskRecord.workspace_id == user.workspace_id, TaskRecord.workspace_id.is_(None)),
    )
    if task_id:
        statement=statement.where(TaskRecord.id==task_id)
    if hidden_only:
        statement = statement.where(TaskRecord.hidden_at.is_not(None))
    elif not include_hidden:
        statement = statement.where(TaskRecord.hidden_at.is_(None))
    if task_type:
        statement = statement.where(TaskRecord.task_type == task_type)
    if task_status:
        try:
            statement = statement.where(TaskRecord.status == TaskStatus(task_status))
        except ValueError as exc:
            raise HTTPException(400, "无效任务状态") from exc
    rows = list((await session.scalars(statement.order_by(TaskRecord.created_at.desc(), TaskRecord.id.desc()).offset(offset).limit(limit))).all())
    can_manage_shared = await can_manage_shared_runtime(session, user, settings)
    return [
        {
            "id": row.id,
            "workspace_id": row.workspace_id,
            "can_operate": user.role in {UserRole.OWNER, UserRole.ADMIN} and (row.workspace_id == user.workspace_id or can_manage_shared),
            "hidden_at": row.hidden_at,
            "task_type": row.task_type,
            "subject": row.subject,
            "status": row.status.value,
            "priority": row.priority,
            "attempt_count": row.attempt_count,
            "max_attempts": row.max_attempts,
            "not_before": row.not_before,
            "last_error": row.last_error,
            # Workspace-wide (global) tasks are shared; only owners/admins see
            # their raw payload/result, others get sanitised placeholders.
            "payload": row.payload_json if user.role in (UserRole.OWNER, UserRole.ADMIN) or row.workspace_id is not None else {},
            "result": row.result_json if user.role in (UserRole.OWNER, UserRole.ADMIN) or row.workspace_id is not None else {},
            "created_at": row.created_at,
            "started_at": row.started_at,
            "finished_at": row.finished_at,
        }
        for row in rows
    ]


@router.get("/tasks/summary")
async def task_summary(user: User = Depends(get_current_user),
                       session: AsyncSession = Depends(get_session)) -> dict[str, int]:
    active = await session.scalar(select(func.count()).select_from(TaskRecord).where(
        or_(TaskRecord.workspace_id == user.workspace_id, TaskRecord.workspace_id.is_(None)),
        TaskRecord.status.in_([TaskStatus.QUEUED, TaskStatus.DISPATCHED, TaskStatus.RUNNING, TaskStatus.RETRY]),
    ))
    return {"active": int(active or 0)}


@router.post("/tasks/{task_id}/hide", status_code=204)
async def hide_finished_task(
    task_id: str,
    request: Request,
    user: User = Depends(require_role_csrf(UserRole.OWNER, UserRole.ADMIN)),
    session: AsyncSession = Depends(get_session),
) -> Response:
    # Keep the row, deduplication key and dependent records intact; existing
    # retention later removes completed history. Shared tasks cannot be hidden
    # for other workspaces by an individual workspace.
    task = await session.scalar(select(TaskRecord).where(
        TaskRecord.id == task_id, TaskRecord.workspace_id == user.workspace_id,
    ).with_for_update())
    if task is None:
        raise HTTPException(404, "任务不存在")
    if task.hidden_at is not None:
        raise HTTPException(404, "任务不存在")
    if task.status not in {TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.CANCELED}:
        raise HTTPException(409, "只能隐藏已结束的任务")
    previous_status, task_type = task.status.value, task.task_type
    # The condition also protects SQLite, where FOR UPDATE has no effect.
    result = await session.execute(update(TaskRecord).where(
        TaskRecord.id == task_id,
        TaskRecord.workspace_id == user.workspace_id,
        TaskRecord.hidden_at.is_(None),
        TaskRecord.status.in_([TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.CANCELED]),
    ).values(hidden_at=utcnow()).execution_options(synchronize_session=False))
    if not result.rowcount:
        raise HTTPException(409, "任务状态已变化，请刷新后重试")
    await write_audit(session, action="task.hidden", user=user, request=request,
                      resource_type="task", resource_id=task_id,
                      metadata={"status": previous_status, "task_type": task_type})
    await session.commit()
    return Response(status_code=204)


@router.post("/tasks/{task_id}/restore", status_code=204)
async def restore_hidden_task(
    task_id: str,
    request: Request,
    user: User = Depends(require_role_csrf(UserRole.OWNER, UserRole.ADMIN)),
    session: AsyncSession = Depends(get_session),
) -> Response:
    result = await session.execute(update(TaskRecord).where(
        TaskRecord.id == task_id, TaskRecord.workspace_id == user.workspace_id,
        TaskRecord.hidden_at.is_not(None),
    ).values(hidden_at=None).execution_options(synchronize_session=False))
    if not result.rowcount:
        raise HTTPException(404, "已隐藏的任务不存在")
    await write_audit(session, action="task.restored", user=user, request=request,
                      resource_type="task", resource_id=task_id)
    await session.commit()
    return Response(status_code=204)


@router.post("/tasks/{task_id}/retry")
async def retry_task(task_id: str, request: Request, user: User = Depends(require_role_csrf(UserRole.OWNER, UserRole.ADMIN)), session: AsyncSession = Depends(get_session), settings: Settings = Depends(get_settings)) -> dict[str, str]:
    task = await session.get(TaskRecord, task_id)
    if task is None or task.workspace_id not in {None, user.workspace_id}:
        raise HTTPException(404, "任务不存在")
    if task.workspace_id is None and not await can_manage_shared_runtime(session, user, settings):
        raise HTTPException(403, "仅部署工作区所有者可重试共享任务")
    if task.task_type == "artifact.verify":
        raise HTTPException(409, "制品验证请在质量与复核页面重试")
    result = await session.execute(update(TaskRecord).where(
        TaskRecord.id == task_id,
        TaskRecord.hidden_at.is_(None),
        TaskRecord.status.in_([TaskStatus.FAILED, TaskStatus.RETRY]),
    ).values(status=TaskStatus.RETRY, not_before=utcnow(), last_error=None,
             dispatched_at=None, started_at=None, finished_at=None,
             lease_owner=None, lease_expires_at=None).execution_options(synchronize_session=False))
    if not result.rowcount:
        raise HTTPException(409, "只有失败或等待重试的任务可以重试")
    if task.task_type == "library.import" and (task.payload_json or {}).get("import_batch_id"):
        await session.execute(update(ImportBatch).where(
            ImportBatch.id == task.payload_json["import_batch_id"],
            ImportBatch.workspace_id == task.workspace_id,
        ).values(hidden_at=None).execution_options(synchronize_session=False))
    await write_audit(session, action="task.retried", user=user, request=request, resource_type="task", resource_id=task.id)
    await session.commit()
    return {"status": "retry"}


@router.post("/tasks/{task_id}/cancel")
async def cancel_task(task_id: str, request: Request, user: User = Depends(require_role_csrf(UserRole.OWNER, UserRole.ADMIN)), session: AsyncSession = Depends(get_session), settings: Settings = Depends(get_settings)) -> dict[str, str]:
    task = await session.get(TaskRecord, task_id)
    if task is None or task.workspace_id not in {None, user.workspace_id}:
        raise HTTPException(404, "任务不存在")
    if task.workspace_id is None and not await can_manage_shared_runtime(session, user, settings):
        raise HTTPException(403, "仅部署工作区所有者可取消共享任务")
    result = await session.execute(update(TaskRecord).where(
        TaskRecord.id == task_id,
        TaskRecord.hidden_at.is_(None),
        TaskRecord.status.in_([TaskStatus.QUEUED, TaskStatus.DISPATCHED, TaskStatus.RETRY]),
    ).values(status=TaskStatus.CANCELED, lease_owner=None, lease_expires_at=None,
             finished_at=utcnow()).execution_options(synchronize_session=False))
    if not result.rowcount:
        raise HTTPException(409, "只有排队、已分发或等待重试的任务可以取消")
    await write_audit(session, action="task.canceled", user=user, request=request, resource_type="task", resource_id=task.id)
    await session.commit()
    return {"status": "canceled"}



@router.get("/tasks/{task_id}", summary="按 ID 查询异步任务结果")
async def task_detail(task_id: str, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session), settings: Settings = Depends(get_settings)):
    rows=await list_tasks(task_type='',task_status='',include_hidden=True,hidden_only=False,limit=1,offset=0,task_id=task_id,user=user,session=session,settings=settings)
    if not rows:
        raise HTTPException(404,'任务不存在')
    return rows[0]


@router.get("/library/items/{item_id}", summary="按 ID 查询监控软件详情")
async def library_item_detail(item_id: str, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    item=await session.scalar(select(SoftwareLibraryItem).where(SoftwareLibraryItem.id==item_id,SoftwareLibraryItem.workspace_id==user.workspace_id))
    if item is None:
        raise HTTPException(404,'监控软件不存在')
    latest=await session.scalar(select(MonitoringCheck).where(MonitoringCheck.library_item_id==item.id).order_by(MonitoringCheck.created_at.desc()).limit(1))
    return item_dict(item,pending_review=bool((latest.evidence_summary or {}).get('review_pending')) if latest else False)


@router.get("/library/imports/{batch_id}", summary="按 ID 查询导入批次结果")
async def import_batch_detail(batch_id: str, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    batch=await session.scalar(select(ImportBatch).where(ImportBatch.id==batch_id,ImportBatch.workspace_id==user.workspace_id))
    if batch is None:
        raise HTTPException(404,'导入批次不存在')
    return import_dict(batch)
