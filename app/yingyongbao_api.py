"""Operator upload and the dedicated API-key protected daily snapshot API."""
from __future__ import annotations

import asyncio
import hashlib
import uuid as uuid_module
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db import get_session
from app.external_api import offset_page
from app.models import ApiKey, StoreListing, User, UserRole, YingyongbaoCheck, YingyongbaoImport
from app.security import get_open_api_key, require_role_csrf
from app.services.api_access import can_manage_shared_runtime
from app.services.audit import write_audit
from app.services.yingyongbao_daily import (
    MAX_BYTES,
    archive_daily_workbook,
    import_daily_workbook,
    parse_daily_workbook,
)
from app.timeutil import ensure_utc

# Include bounded multipart framing overhead. The file itself still has the
# stricter MAX_BYTES bound after parsing; neither guard relies on a proxy.
MAX_MULTIPART_BYTES = MAX_BYTES + 256 * 1024


class BoundedUploadRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()

        async def bounded(request: Request):
            if request.method != "POST":
                return await original(request)
            length = request.headers.get("content-length")
            if length is not None:
                try:
                    declared = int(length)
                except ValueError as exc:
                    raise HTTPException(400, "无效Content-Length") from exc
                if declared < 0:
                    raise HTTPException(400, "无效Content-Length")
                if declared > MAX_MULTIPART_BYTES:
                    raise HTTPException(413, "上传请求超过大小限制")
            consumed = 0

            async def limited_receive():
                nonlocal consumed
                message = await request.receive()
                if message["type"] == "http.request":
                    consumed += len(message.get("body", b""))
                    if consumed > MAX_MULTIPART_BYTES:
                        raise HTTPException(413, "上传请求超过大小限制")
                return message

            return await original(Request(request.scope, receive=limited_receive))

        return bounded


router = APIRouter(tags=["yingyongbao"], route_class=BoundedUploadRoute)
Session = Annotated[AsyncSession, Depends(get_session)]
Key = Annotated[ApiKey, Depends(get_open_api_key)]


class ImportOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    sha256: str
    filename: str
    checked_at: datetime
    imported_at: datetime
    summary: dict


class CheckOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    import_id: str
    listing_id: str | None
    huajun_id: str
    huajun_name: str
    package_name: str
    detail_url: str | None
    app_name: str | None
    version: str | None
    baseline_version: str | None
    upstream_updated_on: str | None
    status: str
    status_text: str
    package_valid: bool


class SnapshotPage(BaseModel):
    generated_at: datetime
    total: int
    limit: int
    offset: int
    # 增量读取兼容字段：latest_cursor = "yyb:<snapshot.id>"。调用方保存它，
    # 下次请求带 cursor=<latest_cursor>；快照未变时返回空 items（已追平），
    # 有新导入快照时返回该快照的更新行与新 latest_cursor。
    next_cursor: str | None = None
    latest_cursor: str | None = None
    resume_cursor: str | None = None
    has_more: bool = False
    snapshot: ImportOut | None
    items: list[CheckOut]


class ImportResult(BaseModel):
    duplicate: bool
    snapshot: ImportOut


@router.post("/api/v1/yingyongbao/imports", response_model=ImportResult, summary="导入每日应用宝核对表")
async def upload_daily(
    request: Request, session: Session,
    user: Annotated[User, Depends(require_role_csrf(UserRole.OWNER, UserRole.ADMIN))],
    settings: Annotated[Settings, Depends(get_settings)],
    file: Annotated[UploadFile, File(...)],
):
    if not await can_manage_shared_runtime(session, user, settings):
        raise HTTPException(403, "只有部署工作区所有者可导入共享软件目录")
    filename = file.filename or "daily.xlsx"
    if not filename.lower().endswith(".xlsx"):
        raise HTTPException(400, "请选择xlsx核对表")
    content = await file.read(MAX_BYTES + 1)
    try:
        workbook = await asyncio.to_thread(parse_daily_workbook, content)
        directory = Path(settings.import_dir) / "yingyongbao"
        await asyncio.to_thread(archive_daily_workbook, directory, workbook, content)
        batch, duplicate = await import_daily_workbook(session, workbook, filename)
        if not duplicate:
            await write_audit(session, action="yingyongbao.daily_import", user=user, request=request,
                resource_type="yingyongbao_import", resource_id=batch.id,
                metadata={"sha256": batch.sha256, **batch.summary})
        await session.commit()
        return {"duplicate": duplicate, "snapshot": ImportOut.model_validate(batch)}
    except ValueError as exc:
        await session.rollback()
        raise HTTPException(400, str(exc)) from exc
    finally:
        await file.close()


def _evidence_block(batch: YingyongbaoImport) -> dict:
    """原始证据：导入的核对表工作簿（sha256 已校验、文件已归档）。"""
    return {
        "type": "operator_workbook",
        "import_id": batch.id,
        "sha256": batch.sha256,
        "filename": batch.filename,
        "checked_at": ensure_utc(batch.checked_at),
        "imported_at": ensure_utc(batch.imported_at),
        "content_url": f"/api/v1/open/yingyongbao/imports/{batch.id}/content",
    }


def _event_from_check(check, listing, batch) -> dict:
    """把核对表行映射成软件雷达事件格式（与 /open/events 的 item 对齐）。"""
    return {
        "id": check.id,
        "event_type": "store_version_changed",
        "old_version": check.baseline_version,
        "new_version": check.version,
        "changed_fields": ["version_claimed"],
        "created_at": ensure_utc(batch.checked_at) or ensure_utc(batch.imported_at),
        "evidence_id": None,
        "listing": {
            "id": listing.id if listing else None,
            "source": "yingyongbao",
            "store_item_id": check.package_name,
            "name": (listing.name if listing else None) or check.app_name or check.huajun_name,
            "normalized_name": listing.normalized_name if listing else None,
            "version_claimed": check.version,
            "software_id": listing.software_id if listing else None,
            "icon_url": listing.icon_url if listing else None,
            "detail_url": check.detail_url,
            "first_seen_at": listing.first_seen_at if listing else None,
            "last_seen_at": listing.last_seen_at if listing else None,
            "huajun_mappings": [
                {"huajun_id": check.huajun_id, "huajun_name": check.huajun_name, "page_type": "未注明"}
            ],
        },
        # 保留华军字段，便于按华军ID直接匹配。
        "huajun_id": check.huajun_id,
        "huajun_name": check.huajun_name,
        "package_name": check.package_name,
        "status": check.status,
        "status_text": check.status_text,
        "baseline_version": check.baseline_version,
        "upstream_updated_on": check.upstream_updated_on,
        # 追溯链：event.manual_import_id → 快照 → 证据原文工作簿
        "manual_import_id": batch.id,
    }


@router.get("/api/v1/open/yingyongbao", response_model=None, summary="应用宝每日核对数据（独立接口）")
async def daily_checks(
    _key: Key, session: Session,
    huajun_id: Annotated[str | None, Query(max_length=100)] = None,
    package_name: Annotated[str | None, Query(max_length=300)] = None,
    status: Literal["updated", "unchanged", "unavailable", "failed"] | None = None,
    check_date: date | None = None,
    import_id: str | None = None,
    updated_only: bool = False,
    limit: Annotated[int, Query(ge=1, le=2000)] = 100,
    offset: Annotated[int, Query(ge=0, le=2**63 - 1)] = 0,
    cursor: Annotated[str | None, Query(max_length=200)] = None,
    format: Annotated[str, Query(max_length=60)] = "checks",
):
    """默认最近一次完整快照，updated_only=true取表中有更新的华军映射。

    checked_at为核对时间，imported_at为入库时间。unavailable为未收录或已下架，
    failed为待重试，都不能当作确定下架。每条记录为华军ID与包名组合。
    分页时传回snapshot.id作为import_id固定快照；check_date为北京时间日期。
    format=events 时 items 映射为软件雷达事件格式（event_type/old_version/
    new_version/changed_fields/created_at/listing），只返回 status=updated 的行，
    便于通用更新调度台直接消费。
    """
    query = select(YingyongbaoImport)
    if import_id:
        query = query.where(YingyongbaoImport.id == import_id)
    if check_date:
        start = datetime.combine(check_date, datetime.min.time(), timezone(timedelta(hours=8)))
        # UTC conversion of year 1 at UTC+8 would underflow in asyncpg.
        lower = datetime.min.replace(tzinfo=UTC) if check_date == date.min else start
        query = query.where(YingyongbaoImport.checked_at >= lower)
        if check_date < date.max:
            query = query.where(YingyongbaoImport.checked_at < start + timedelta(days=1))
    batch = await session.scalar(query.order_by(desc(YingyongbaoImport.checked_at), desc(YingyongbaoImport.imported_at)).limit(1))
    # 第三方工作台会把路径后缀拼进 URL（如 format=events/targeted/updates），
    # 这里只认第一段，避免因为客户端拼接方式不同而 422。
    format_kind = format.split("/", 1)[0].strip().lower()
    if format_kind not in {"checks", "events"}:
        raise HTTPException(400, detail={"code": "invalid_format", "message": "format 仅支持 checks 或 events"})
    if batch is None:
        if import_id:
            raise HTTPException(404, detail={"code": "not_found", "message": "导入快照不存在"})
        return {**offset_page([], 0, limit, offset), "snapshot": None}
    latest_cursor = f"yyb:{batch.id}"
    if cursor is not None:
        if not cursor.startswith("yyb:"):
            raise HTTPException(
                400, detail={"code": "invalid_cursor", "message": "cursor 无效，请使用响应返回的 latest_cursor"}
            )
        try:
            uuid_module.UUID(cursor[4:])
        except (ValueError, AttributeError):
            raise HTTPException(
                400, detail={"code": "invalid_cursor", "message": "cursor 无效，请使用响应返回的 latest_cursor"}
            ) from None
        if cursor == latest_cursor:
            # 已追平：快照未变，只回游标不回数据，便于定时任务增量读取。
            return {
                **offset_page([], 0, limit, offset),
                "snapshot": ImportOut.model_validate(batch),
                "latest_cursor": latest_cursor,
                "resume_cursor": latest_cursor,
                "evidence": _evidence_block(batch),
            }
    conditions = [YingyongbaoCheck.import_id == batch.id]
    if huajun_id:
        conditions.append(YingyongbaoCheck.huajun_id == huajun_id)
    if package_name:
        conditions.append(YingyongbaoCheck.package_name == package_name)
    if status:
        conditions.append(YingyongbaoCheck.status == status)
    if updated_only:
        conditions.append(YingyongbaoCheck.status == "updated")
    if format_kind == "events":
        # 事件语义：只有"今日有更新"的行才构成事件。
        conditions.append(YingyongbaoCheck.status == "updated")
    total = await session.scalar(select(func.count()).select_from(YingyongbaoCheck).where(*conditions))
    rows = (await session.scalars(select(YingyongbaoCheck).where(*conditions)
        .order_by(YingyongbaoCheck.huajun_id, YingyongbaoCheck.package_name)
        .offset(offset).limit(limit))).all()
    if format_kind == "events":
        listing_ids = [row.listing_id for row in rows if row.listing_id]
        listings = {}
        if listing_ids:
            listing_rows = (await session.scalars(
                select(StoreListing).where(StoreListing.id.in_(listing_ids))
            )).all()
            listings = {item.id: item for item in listing_rows}
        items = [_event_from_check(row, listings.get(row.listing_id), batch) for row in rows]
    else:
        items = [CheckOut.model_validate(row) for row in rows]
    return {**offset_page(items, total, limit, offset, latest_cursor),
            "snapshot": ImportOut.model_validate(batch),
            "resume_cursor": latest_cursor,
            "evidence": _evidence_block(batch)}


@router.get(
    "/api/v1/open/yingyongbao/imports/{import_id}/content",
    response_class=FileResponse,
    summary="下载应用宝核对表原始文件（证据原文）",
)
async def download_snapshot(
    import_id: str,
    _key: Key,
    session: Session,
    settings: Annotated[Settings, Depends(get_settings)],
):
    """流式下载归档的核对表工作簿；响应头带 X-Checksum-SHA256 供调用方校验。"""
    batch = await session.get(YingyongbaoImport, import_id)
    if batch is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "导入快照不存在"})
    path = Path(settings.import_dir) / "yingyongbao" / f"{batch.sha256}.xlsx"
    if not path.is_file():
        raise HTTPException(404, detail={"code": "evidence_missing", "message": "证据文件不在归档目录，无法下载"})
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != batch.sha256:
        raise HTTPException(409, detail={"code": "evidence_corrupt", "message": "证据文件摘要与快照记录不一致"})
    filename = batch.filename if batch.filename.lower().endswith(".xlsx") else f"{batch.filename}.xlsx"
    return FileResponse(
        path,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}",
            "X-Checksum-SHA256": batch.sha256,
            "Cache-Control": "private, max-age=0, no-store",
        },
    )
