from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.algorithms.versions import normalize_version, version_is_newer
from app.db import get_session
from app.metrics import QUALITY_REVIEW_DECISIONS
from app.models import (
    ArtifactStatus,
    ArtifactVerification,
    MonitorEvent,
    ReviewStatus,
    SoftwareLibraryItem,
    TaskRecord,
    TaskStatus,
    UpdateReviewCase,
    User,
    UserRole,
)
from app.security import get_current_user, require_csrf
from app.services.artifacts import public_artifact_metadata
from app.services.audit import write_audit
from app.services.history_visibility import hide_workspace_history, restore_workspace_history
from app.services.monitor_notifications import enqueue_monitor_event_notifications
from app.tasks import create_task

from app.timeutil import utcnow

router = APIRouter(prefix="/api/v1/quality", tags=["quality-control"])


class ReviewDecisionIn(BaseModel):
    note: str = Field(default="", max_length=4000)


class ArtifactCreateIn(BaseModel):
    url: str = Field(min_length=8, max_length=4000)
    expected_sha256: str | None = Field(default=None, max_length=128)
    library_item_id: str | None = None
    review_case_id: str | None = None
    prefer_windows: bool = False



def _require_quality_admin(user: User) -> None:
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(403, "当前账号没有此操作权限")


def _review_dict(row: UpdateReviewCase, item: SoftwareLibraryItem | None = None) -> dict[str, Any]:
    return {
        "id": row.id,
        "workspace_id": row.workspace_id,
        "library_item_id": row.library_item_id,
        "check_id": row.check_id,
        "status": row.status.value,
        "hidden_at": row.hidden_at,
        "severity": row.severity.value,
        "risk_score": row.risk_score,
        "current_version": row.current_version,
        "proposed_version": row.proposed_version,
        "confidence": row.confidence,
        "selected_source_type": row.selected_source_type,
        "selected_source_name": row.selected_source_name,
        "selected_source_url": row.selected_source_url,
        "reasons": row.reasons_json,
        "evidence": row.evidence_json,
        "resolution_note": row.resolution_note,
        "created_at": row.created_at,
        "decided_at": row.decided_at,
        "expires_at": row.expires_at,
        "software": None if item is None else {"id": item.id, "name": item.name, "publisher": item.publisher, "current_version": item.current_version, "official_url": item.official_url},
    }


def _artifact_dict(row: ArtifactVerification, item: SoftwareLibraryItem | None = None) -> dict[str, Any]:
    metadata = public_artifact_metadata(row.metadata_json)
    return {
        "id": row.id,
        "library_item_id": row.library_item_id,
        "review_case_id": row.review_case_id,
        "task_id": row.task_id,
        "url": row.url,
        "filename": row.filename,
        "expected_sha256": row.expected_sha256,
        "sha256": row.sha256,
        "size_bytes": row.size_bytes,
        "content_type": row.content_type,
        "status": row.status.value,
        "hidden_at": row.hidden_at,
        "signature_status": row.signature_status,
        "signer_subject": row.signer_subject,
        "certificate_thumbprint": row.certificate_thumbprint,
        "file_version": row.file_version,
        "product_name": row.product_name,
        "publisher_match": row.publisher_match,
        "error": row.error,
        "metadata": metadata,
        "created_at": row.created_at,
        "started_at": row.started_at,
        "finished_at": row.finished_at,
        "software": None if item is None else {"id": item.id, "name": item.name, "publisher": item.publisher},
    }


@router.get("/summary")
async def quality_summary(user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    pending = await session.scalar(select(func.count()).select_from(UpdateReviewCase).where(UpdateReviewCase.workspace_id == user.workspace_id, UpdateReviewCase.status == ReviewStatus.PENDING)) or 0
    high = await session.scalar(select(func.count()).select_from(UpdateReviewCase).where(UpdateReviewCase.workspace_id == user.workspace_id, UpdateReviewCase.status == ReviewStatus.PENDING, UpdateReviewCase.risk_score >= 60)) or 0
    verifying = await session.scalar(select(func.count()).select_from(ArtifactVerification).where(ArtifactVerification.workspace_id == user.workspace_id, ArtifactVerification.status.in_([ArtifactStatus.QUEUED, ArtifactStatus.DOWNLOADING]))) or 0
    failed = await session.scalar(select(func.count()).select_from(ArtifactVerification).where(ArtifactVerification.workspace_id == user.workspace_id, ArtifactVerification.status == ArtifactStatus.FAILED)) or 0
    return {"pending_reviews": pending, "high_risk_reviews": high, "artifacts_in_progress": verifying, "artifact_failures": failed}


@router.get("/reviews")
async def list_reviews(
    status: ReviewStatus | None = None,
    severity: str | None = None,
    include_hidden: bool = False,
    hidden_only: bool = False,
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> list[dict[str, Any]]:
    statement = select(UpdateReviewCase).where(UpdateReviewCase.workspace_id == user.workspace_id)
    if hidden_only:
        statement = statement.where(UpdateReviewCase.hidden_at.is_not(None))
    elif not include_hidden:
        statement = statement.where(UpdateReviewCase.hidden_at.is_(None))
    if status is not None:
        statement = statement.where(UpdateReviewCase.status == status)
    if severity:
        statement = statement.where(UpdateReviewCase.severity == severity)
    rows = list((await session.scalars(statement.order_by(UpdateReviewCase.created_at.desc(), UpdateReviewCase.id.desc()).offset(offset).limit(limit))).all())
    item_ids = {row.library_item_id for row in rows}
    items = {row.id: row for row in (await session.scalars(select(SoftwareLibraryItem).where(SoftwareLibraryItem.id.in_(item_ids)))).all()} if item_ids else {}
    return [_review_dict(row, items.get(row.library_item_id)) for row in rows]


@router.post("/reviews/{review_id}/hide", status_code=204)
async def hide_review(review_id: str, request: Request, user: User = Depends(require_csrf),
                      session: AsyncSession = Depends(get_session)) -> Response:
    _require_quality_admin(user)
    return await hide_workspace_history(session, UpdateReviewCase, review_id, user, request,
        allowed_statuses=[ReviewStatus.APPROVED, ReviewStatus.REJECTED, ReviewStatus.IGNORED, ReviewStatus.EXPIRED],
        action="quality.review_hidden", resource_type="update_review")


@router.post("/reviews/{review_id}/restore", status_code=204)
async def restore_review(review_id: str, request: Request, user: User = Depends(require_csrf),
                         session: AsyncSession = Depends(get_session)) -> Response:
    _require_quality_admin(user)
    return await restore_workspace_history(session, UpdateReviewCase, review_id, user, request,
        action="quality.review_restored", resource_type="update_review")


@router.get("/reviews/{review_id}")
async def review_detail(review_id: str, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    row = await session.get(UpdateReviewCase, review_id)
    if row is None or row.workspace_id != user.workspace_id:
        raise HTTPException(404, "复核记录不存在")
    item = await session.get(SoftwareLibraryItem, row.library_item_id)
    artifacts = list((await session.scalars(select(ArtifactVerification).where(ArtifactVerification.review_case_id == row.id).order_by(ArtifactVerification.created_at.desc()))).all())
    return {**_review_dict(row, item), "artifacts": [_artifact_dict(x, item) for x in artifacts]}


async def _load_pending_review(session: AsyncSession, review_id: str, user: User) -> tuple[UpdateReviewCase, SoftwareLibraryItem]:
    row = await session.scalar(select(UpdateReviewCase).where(UpdateReviewCase.id == review_id).with_for_update())
    if row is None or row.workspace_id != user.workspace_id:
        raise HTTPException(404, "复核记录不存在")
    if row.status != ReviewStatus.PENDING:
        raise HTTPException(409, "该复核记录已经处理")
    item = await session.scalar(select(SoftwareLibraryItem).where(SoftwareLibraryItem.id == row.library_item_id).with_for_update())
    if item is None:
        raise HTTPException(404, "监控软件不存在")
    return row, item


@router.post("/reviews/{review_id}/approve")
async def approve_review(
    review_id: str,
    data: ReviewDecisionIn,
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    _require_quality_admin(user)
    row, item = await _load_pending_review(session, review_id, user)
    old_version = item.current_version
    # 确认型 case（proposed == current，人工确认当前基线版本）放行：它本来就
    # 不是“更新”，走 approve 只是把复核结论落库。仅当 proposed 与 old 不同且
    # 又不构成更新（降级/乱序）时才拦截。
    if old_version and row.proposed_version != old_version and not version_is_newer(row.proposed_version, old_version):
        raise HTTPException(409, f"当前版本已经是 {old_version}，候选 {row.proposed_version} 不再是更新")
    item.current_version = row.proposed_version
    item.normalized_version = normalize_version(row.proposed_version)
    item.confidence = row.confidence
    event = MonitorEvent(
        workspace_id=item.workspace_id,
        library_item_id=item.id,
        check_id=row.check_id,
        old_version=old_version,
        new_version=row.proposed_version,
        confidence=row.confidence,
        payload_json={
            "evidence_source": row.selected_source_type,
            "source_name": row.selected_source_name,
            "source_url": row.selected_source_url,
            "review_case_id": row.id,
            "review_approved": True,
            "risk_score": row.risk_score,
        },
    )
    session.add(event)
    await session.flush()
    await enqueue_monitor_event_notifications(session, event, item)
    row.status = ReviewStatus.APPROVED
    QUALITY_REVIEW_DECISIONS.labels("approved").inc()
    row.resolution_note = data.note or "管理员确认更新"
    row.decided_by_user_id = user.id
    row.decided_at = utcnow()
    await write_audit(session, action="quality.review_approved", user=user, request=request, resource_type="update_review", resource_id=row.id, metadata={"old_version": old_version, "new_version": row.proposed_version, "risk_score": row.risk_score})
    await session.commit()
    return {"status": row.status.value, "event_id": event.id, "new_version": item.current_version}


@router.post("/reviews/{review_id}/reject")
async def reject_review(
    review_id: str,
    data: ReviewDecisionIn,
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    _require_quality_admin(user)
    row, _ = await _load_pending_review(session, review_id, user)
    row.status = ReviewStatus.REJECTED
    QUALITY_REVIEW_DECISIONS.labels("rejected").inc()
    row.resolution_note = data.note or "管理员判定为误报"
    row.decided_by_user_id = user.id
    row.decided_at = utcnow()
    await write_audit(session, action="quality.review_rejected", user=user, request=request, resource_type="update_review", resource_id=row.id, metadata={"proposed_version": row.proposed_version, "risk_score": row.risk_score})
    await session.commit()
    return {"status": row.status.value}


@router.post("/reviews/{review_id}/ignore")
async def ignore_review(
    review_id: str,
    data: ReviewDecisionIn,
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    _require_quality_admin(user)
    row, _ = await _load_pending_review(session, review_id, user)
    row.status = ReviewStatus.IGNORED
    QUALITY_REVIEW_DECISIONS.labels("ignored").inc()
    row.resolution_note = data.note or "暂不处理"
    row.decided_by_user_id = user.id
    row.decided_at = utcnow()
    await write_audit(session, action="quality.review_ignored", user=user, request=request, resource_type="update_review", resource_id=row.id)
    await session.commit()
    return {"status": row.status.value}


@router.get("/artifacts")
async def list_artifacts(
    status: ArtifactStatus | None = None,
    include_hidden: bool = False,
    hidden_only: bool = False,
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> list[dict[str, Any]]:
    statement = select(ArtifactVerification).where(ArtifactVerification.workspace_id == user.workspace_id)
    active_task = select(TaskRecord.id).where(
        TaskRecord.id == ArtifactVerification.task_id,
        TaskRecord.status.in_([TaskStatus.QUEUED, TaskStatus.DISPATCHED, TaskStatus.RUNNING, TaskStatus.RETRY]),
    ).exists()
    if hidden_only:
        statement = statement.where(ArtifactVerification.hidden_at.is_not(None),
                                    ArtifactVerification.status.not_in([ArtifactStatus.QUEUED, ArtifactStatus.DOWNLOADING]), ~active_task)
    elif not include_hidden:
        statement = statement.where(or_(ArtifactVerification.hidden_at.is_(None),
            ArtifactVerification.status.in_([ArtifactStatus.QUEUED, ArtifactStatus.DOWNLOADING]), active_task))
    if status is not None:
        statement = statement.where(ArtifactVerification.status == status)
    rows = list((await session.scalars(statement.order_by(ArtifactVerification.created_at.desc(), ArtifactVerification.id.desc()).offset(offset).limit(limit))).all())
    ids = {row.library_item_id for row in rows if row.library_item_id}
    items = {row.id: row for row in (await session.scalars(select(SoftwareLibraryItem).where(SoftwareLibraryItem.id.in_(ids)))).all()} if ids else {}
    task_ids = [row.task_id for row in rows if row.task_id]
    active_ids = set((await session.scalars(select(TaskRecord.id).where(
        TaskRecord.id.in_(task_ids),
        TaskRecord.status.in_([TaskStatus.QUEUED, TaskStatus.DISPATCHED, TaskStatus.RUNNING, TaskStatus.RETRY]),
    ))).all()) if task_ids else set()
    return [{**_artifact_dict(row, items.get(row.library_item_id or "")), "active_task": row.task_id in active_ids} for row in rows]


@router.post("/artifacts/{artifact_id}/hide", status_code=204)
async def hide_artifact(artifact_id: str, request: Request, user: User = Depends(require_csrf),
                        session: AsyncSession = Depends(get_session)) -> Response:
    _require_quality_admin(user)
    artifact = await session.scalar(select(ArtifactVerification).where(
        ArtifactVerification.id == artifact_id, ArtifactVerification.workspace_id == user.workspace_id,
    ))
    if artifact is None:
        raise HTTPException(404, "制品记录不存在")
    old_task_id = artifact.task_id
    active_statuses = [TaskStatus.QUEUED, TaskStatus.DISPATCHED, TaskStatus.RUNNING, TaskStatus.RETRY]
    if old_task_id:
        task = await session.scalar(select(TaskRecord).where(TaskRecord.id == old_task_id).with_for_update())
        if task and task.status in active_statuses:
            raise HTTPException(409, "关联验证任务仍在执行或等待重试")
    active_task = select(TaskRecord.id).where(
        TaskRecord.id == ArtifactVerification.task_id, TaskRecord.status.in_(active_statuses),
    ).exists()
    return await hide_workspace_history(session, ArtifactVerification, artifact_id, user, request,
        allowed_statuses=[ArtifactStatus.VERIFIED, ArtifactStatus.FAILED, ArtifactStatus.SKIPPED],
        action="quality.artifact_hidden", resource_type="artifact",
        extra_conditions=[ArtifactVerification.task_id == old_task_id, ~active_task])


@router.post("/artifacts/{artifact_id}/restore", status_code=204)
async def restore_artifact(artifact_id: str, request: Request, user: User = Depends(require_csrf),
                           session: AsyncSession = Depends(get_session)) -> Response:
    _require_quality_admin(user)
    return await restore_workspace_history(session, ArtifactVerification, artifact_id, user, request,
        action="quality.artifact_restored", resource_type="artifact")


@router.post("/artifacts")
async def create_artifact(
    data: ArtifactCreateIn,
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    _require_quality_admin(user)
    expected = (data.expected_sha256 or "").strip().casefold() or None
    if expected and not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise HTTPException(422, "expected_sha256 必须是 64 位十六进制")
    item = None
    if data.library_item_id:
        item = await session.get(SoftwareLibraryItem, data.library_item_id)
        if item is None or item.workspace_id != user.workspace_id:
            raise HTTPException(404, "监控软件不存在")
    review = None
    if data.review_case_id:
        review = await session.get(UpdateReviewCase, data.review_case_id)
        if review is None or review.workspace_id != user.workspace_id:
            raise HTTPException(404, "复核记录不存在")
    existing = await session.scalar(select(ArtifactVerification).where(ArtifactVerification.workspace_id == user.workspace_id, ArtifactVerification.url == data.url, ArtifactVerification.expected_sha256 == expected))
    if existing and existing.status in {ArtifactStatus.QUEUED, ArtifactStatus.DOWNLOADING, ArtifactStatus.VERIFIED}:
        if existing.hidden_at is not None:
            existing.hidden_at = None
            await write_audit(session, action="quality.artifact_restored", user=user, request=request,
                              resource_type="artifact", resource_id=existing.id)
            await session.commit()
        return {"artifact": _artifact_dict(existing, item), "existing": True}
    artifact = ArtifactVerification(
        workspace_id=user.workspace_id,
        library_item_id=data.library_item_id,
        review_case_id=data.review_case_id,
        url=data.url,
        expected_sha256=expected,
        created_by_user_id=user.id,
    )
    session.add(artifact)
    await session.flush()
    subject = "radar.task.artifact.windows" if data.prefer_windows else "radar.task.artifact.default"
    task, _ = await create_task(session, task_type="artifact.verify", subject=subject, dedupe_key=f"artifact:{artifact.id}", payload={"artifact_id": artifact.id}, workspace_id=user.workspace_id, priority=90)
    artifact.task_id = task.id
    await write_audit(session, action="quality.artifact_requested", user=user, request=request, resource_type="artifact", resource_id=artifact.id, metadata={"url": data.url, "prefer_windows": data.prefer_windows})
    await session.commit()
    return {"artifact": _artifact_dict(artifact, item), "task_id": task.id, "existing": False}


@router.post("/artifacts/{artifact_id}/retry")
async def retry_artifact(
    artifact_id: str,
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    _require_quality_admin(user)
    artifact = await session.get(ArtifactVerification, artifact_id)
    if artifact is None or artifact.workspace_id != user.workspace_id:
        raise HTTPException(404, "制品记录不存在")
    if artifact.task_id:
        previous_task = await session.scalar(select(TaskRecord).where(
            TaskRecord.id == artifact.task_id,
        ).with_for_update())
        if previous_task and previous_task.status in {
            TaskStatus.QUEUED, TaskStatus.DISPATCHED, TaskStatus.RUNNING, TaskStatus.RETRY,
        }:
            raise HTTPException(409, "关联任务仍在执行或等待重试，请稍后再试")
    claimed = await session.execute(update(ArtifactVerification).where(
        ArtifactVerification.id == artifact_id,
        ArtifactVerification.workspace_id == user.workspace_id,
        ArtifactVerification.task_id == artifact.task_id,
        or_(ArtifactVerification.status == ArtifactStatus.FAILED,
            and_(ArtifactVerification.status.in_([ArtifactStatus.VERIFIED, ArtifactStatus.SKIPPED]),
                 ArtifactVerification.signature_status == "unsupported_platform")),
    ).values(status=ArtifactStatus.QUEUED, hidden_at=None, error=None, started_at=None, finished_at=None)
        .execution_options(synchronize_session=False))
    if not claimed.rowcount:
        raise HTTPException(409, "只有失败或需要 Windows 复验的已完成记录可以重试")
    task, _ = await create_task(session, task_type="artifact.verify", subject="radar.task.artifact.windows", dedupe_key=f"artifact-retry:{artifact.id}:{uuid.uuid4().hex}", payload={"artifact_id": artifact.id}, workspace_id=user.workspace_id, priority=95)
    artifact.task_id = task.id
    await write_audit(session, action="quality.artifact_retried", user=user, request=request, resource_type="artifact", resource_id=artifact.id)
    await session.commit()
    return {"status": ArtifactStatus.QUEUED.value, "task_id": task.id}
