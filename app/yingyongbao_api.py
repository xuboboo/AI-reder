"""Operator upload and the dedicated API-key protected daily snapshot API."""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import uuid as uuid_module
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy import desc, func, select, tuple_, or_
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db import get_session
from app.external_api import offset_page
from app.models import ApiKey, DiscoveryEvent, StoreListing, User, UserRole, YingyongbaoCheck, YingyongbaoImport, YingyongbaoImportEvent
from app.algorithms.versions import versions_equal
from app.security import get_open_api_key, require_role_csrf
from app.services.api_access import can_manage_shared_runtime
from app.services.audit import write_audit
from app.services.yingyongbao_page_types import (
    PageTypeRegistryError, load_page_types, huajun_mapping, page_type_for, mapping_pair_valid,
)
from app.services.yingyongbao_daily import (
    MAX_BYTES,
    archive_daily_workbook,
    import_daily_workbook,
    parse_daily_workbook,
    daily_version,
    mapping_quality,
    latest_mapping_authority,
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
    # dedupe=package 时给出该包名在本快照内的全部华军ID（按 huajun_id 升序）
    huajun_ids: list[str] = []
    page_type: str = "未注明"
    huajun_mappings: list[dict[str, str]] = []
    mapping_status: str = "ambiguous"
    mapping_score: float = 0.0

    @field_validator('page_type', mode='before')
    @classmethod
    def legacy_page_type(cls, value):
        return value or '未注明'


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
    except PageTypeRegistryError:
        await session.rollback()
        raise HTTPException(503, detail={"code": "page_type_registry_unavailable", "message": "华军页面类型表不可用，请联系管理员"}) from None
    except ValueError as exc:
        await session.rollback()
        raise HTTPException(400, str(exc)) from exc
    finally:
        await file.close()


def _evidence_block(batch: YingyongbaoImport, root: str = "") -> dict:
    """原始证据：导入的核对表工作簿（sha256 已校验、文件已归档）。"""
    return {
        "type": "operator_workbook",
        "import_id": batch.id,
        "sha256": batch.sha256,
        "filename": batch.filename,
        "checked_at": ensure_utc(batch.checked_at),
        "imported_at": ensure_utc(batch.imported_at),
        "id": batch.id,
        "content_url": f"{root}/api/v1/open/yingyongbao/imports/{batch.id}/content",
    }


def _event_from_check(check, listing, batch, mappings=None, *, event, root="") -> dict:
    """把核对表行映射成软件雷达事件格式（与 /open/events 的 item 对齐）。

    mappings 为同一个包名下的全部核对行（dedupe=package 时聚合），
    用于在 listing.huajun_mappings / huajun_ids 中给出完整的华军映射。
    """
    mapping_rows = mappings or [check]
    typed_mappings = [huajun_mapping(row) for row in mapping_rows]
    old, new = daily_version(event.old_version), daily_version(event.new_version)
    same = versions_equal(old, new)
    return {
        "id": event.id,
        "event_type": "store_metadata_changed" if same else "store_version_changed",
        "old_version": old,
        "new_version": new,
        "changed_fields": ["upstream_updated_on"] if same else ["version_claimed"],
        "created_at": ensure_utc(event.created_at),
        "checked_at": ensure_utc(batch.checked_at),
        "imported_at": ensure_utc(batch.imported_at),
        "evidence_id": batch.id,
        "evidence_type": "operator_workbook",
        "evidence": _evidence_block(batch, root),
        "listing": {
            "id": listing.id if listing else None,
            "source": "yingyongbao",
            "store_item_id": check.package_name,
            "name": (listing.name if listing else None) or check.app_name or check.huajun_name,
            "normalized_name": listing.normalized_name if listing else None,
            "version_claimed": new,
            "software_id": listing.software_id if listing else None,
            "icon_url": listing.icon_url if listing else None,
            "detail_url": check.detail_url,
            "first_seen_at": listing.first_seen_at if listing else None,
            "last_seen_at": listing.last_seen_at if listing else None,
            "huajun_mappings": typed_mappings,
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
        # 同一包名在该快照内的全部华军ID（dedupe=package 时用于下游匹配）
        "huajun_ids": [row.huajun_id for row in mapping_rows],
        "page_type": huajun_mapping(check)['page_type'],
        "huajun_mappings": typed_mappings,
        "event_import_id":event.manual_import_id,
        "mapping_correction":event.manual_import_id!=batch.id,
        "mapping_status": "matched",
    }


def _invalid_cursor():
    return HTTPException(400, detail={"code": "invalid_cursor", "message": "游标无效、快照不存在或查询条件已改变，请使用同一查询返回的游标"})


def _page_token(batch_id, position, fingerprint, secret):
    raw = json.dumps([batch_id, position, fingerprint], separators=(",", ":")).encode()
    payload = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    signature = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"yybp:{payload}.{signature}"


def _decode_page_token(cursor, fingerprint, secret):
    try:
        payload, signature = cursor[5:].split(".")
        expected = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            raise ValueError
        batch_id, position, bound = json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))
        uuid_module.UUID(batch_id)
        if bound != fingerprint or not isinstance(position, list) or not all(isinstance(p, str) for p in position):
            raise ValueError
        return batch_id, position
    except (ValueError, TypeError, UnicodeError, binascii.Error):
        raise _invalid_cursor() from None


@router.get("/api/v1/open/yingyongbao", response_model=None, summary="应用宝每日核对数据（独立接口）")
@router.get(
    "/api/v1/open/yingyongbao/targeted/updates",
    include_in_schema=False,
    summary="（兼容别名）第三方工作台会把该后缀拼进路径，行为与主接口完全一致",
)
async def daily_checks(
    request: Request, _key: Key, session: Session,
    settings: Annotated[Settings, Depends(get_settings)],
    huajun_id: Annotated[str | None, Query(max_length=100)] = None,
    package_name: Annotated[str | None, Query(max_length=300)] = None,
    status: Literal["updated", "unchanged", "unavailable", "failed", "pending", "baseline"] | None = None,
    check_date: date | None = None,
    import_id: str | None = None,
    updated_only: bool | None = None,
    limit: Annotated[int, Query(ge=1, le=2000)] = 100,
    offset: Annotated[int, Query(ge=0, le=2**63 - 1)] = 0,
    cursor: Annotated[str | None, Query(max_length=4096)] = None,
    format: Annotated[str, Query(max_length=60)] = "checks",
    dedupe: Literal["auto", "package", "none"] = "auto",
    event_type: Literal["store_version_changed", "store_metadata_changed"] | None = None,
):
    """默认只读更新；updated_only=false 显式读取全量核对表。

    format=checks 保留原始映射行，format=events 输出实际落库的去重事件。
    next_cursor 用于同一快照内翻页，resume_cursor 在末页变成增量检查点。
    翻页须保持过滤条件不变，limit 可以调整。offset 与分页游标不可混用。
    """
    format_kind = format.split("/", 1)[0].strip().lower()
    if format_kind not in {"checks", "events"}:
        raise HTTPException(400, detail={"code": "invalid_format", "message": "format 仅支持 checks 或 events"})
    if event_type and format_kind != "events":
        raise HTTPException(400, detail={"code": "invalid_filter", "message": "event_type 仅适用于 format=events"})
    only_updates = updated_only if updated_only is not None else status is None
    fingerprint = hashlib.sha256(json.dumps([
        huajun_id, package_name, status, str(check_date) if check_date else None,
        only_updates, format_kind, dedupe, event_type,
    ], separators=(",", ":")).encode()).hexdigest()[:24]
    position = None
    checkpoint = None
    pinned_id = import_id
    if cursor is not None:
        if cursor.startswith("yybp:"):
            pinned, position = _decode_page_token(cursor, fingerprint, settings.app_secret_key)
            if offset or (import_id and import_id != pinned):
                raise _invalid_cursor()
            pinned_id = pinned
        else:
            try:
                checkpoint_id = str(uuid_module.UUID(cursor[4:] if cursor.startswith("yyb:") else cursor))
            except (ValueError, AttributeError):
                raise _invalid_cursor() from None
            checkpoint = await session.get(YingyongbaoImport, checkpoint_id)
            if checkpoint is None or checkpoint.kind != 'updates':
                raise _invalid_cursor()
    query = select(YingyongbaoImport).where(YingyongbaoImport.kind=='updates')
    if pinned_id:
        query = query.where(YingyongbaoImport.id == pinned_id)
    if check_date:
        start = datetime.combine(check_date, datetime.min.time(), timezone(timedelta(hours=8)))
        lower = datetime.min.replace(tzinfo=UTC) if check_date == date.min else start
        query = query.where(YingyongbaoImport.checked_at >= lower)
        if check_date < date.max:
            query = query.where(YingyongbaoImport.checked_at < start + timedelta(days=1))
    order = (func.coalesce(YingyongbaoImport.sequence_at,YingyongbaoImport.checked_at), YingyongbaoImport.imported_at, YingyongbaoImport.id)
    batch = await session.scalar(query.order_by(*(desc(column) for column in order)).limit(1))
    if pinned_id and batch is None:
        if position is not None:
            raise _invalid_cursor()
        raise HTTPException(404, detail={"code": "not_found", "message": "导入快照不存在"})
    # Consume every intermediate import rather than silently jumping over them.
    caught_up = False
    if checkpoint:
        if batch is None:
            raise _invalid_cursor()
        cp_key = (ensure_utc(checkpoint.sequence_at or checkpoint.checked_at), ensure_utc(checkpoint.imported_at), checkpoint.id)
        batch_key = (ensure_utc(batch.sequence_at or batch.checked_at), ensure_utc(batch.imported_at), batch.id)
        if cp_key > batch_key:
            raise _invalid_cursor()
        if cp_key == batch_key:
            caught_up = True
        elif pinned_id:
            raise _invalid_cursor()
        else:
            batch = await session.scalar(query.where(tuple_(*order) > tuple_(checkpoint.sequence_at or checkpoint.checked_at, checkpoint.imported_at, checkpoint.id))
                .order_by(*order).limit(1))
            if batch is None:
                raise _invalid_cursor()
    root = request.scope.get("root_path", "").rstrip("/")
    latest = f"yyb:{batch.id}" if batch else None
    authority=await latest_mapping_authority(session)
    revision=batch.summary.get('mapping_revision') if batch else None
    if batch and authority and revision!=authority.summary.get('mapping_revision'):
        raise HTTPException(409,detail={'code':'mapping_revision_changed',
            'message':'华军ID和页面类型已订正，请清除旧游标，从最新快照重新同步',
            'mapping_revision':authority.summary.get('mapping_revision')})
    invalid_pairs = []
    if batch and not authority:
        try:
            pairs = (await session.execute(select(YingyongbaoCheck.huajun_id,
                YingyongbaoCheck.package_name).where(YingyongbaoCheck.import_id == batch.id))).all()
            # 基线确认错误的映射按行剔除并随响应警告，接口保持可用；
            # 订正版导入后（出现 authority）该剔除逻辑自动让位。
            invalid_pairs = [(hid, package) for hid, package in pairs
                if mapping_pair_valid(hid, package) is False]
        except PageTypeRegistryError:
            raise HTTPException(503, detail={'code':'page_type_registry_unavailable',
                'message':'华军映射基线不可用，请联系管理员'}) from None
    def envelope(items, total, next_token=None):
        result = {**offset_page(items, total, limit, offset, latest),
                "format": format_kind, "schema_version": "3" if revision else "2", "total_estimate": total,
                "mapping_revision":revision,
                "mapping_reference":_evidence_block(authority,root) if authority and revision else None,
                "next_cursor": next_token, "has_more": next_token is not None,
                "resume_cursor": next_token or latest,
                "snapshot": ImportOut.model_validate(batch) if batch else None,
                "evidence": _evidence_block(batch, root) if batch else None,
                "mapping_warnings": {"invalid_pairs_excluded": len(invalid_pairs),
                    "note": "已剔除基线确认错误的华军映射，导入完整订正版后自动恢复"} if invalid_pairs else None}
        if format_kind == "events":
            result["summary"] = {"events_available": total,
                "events_created_at_import": batch.summary.get("events_created", 0) if batch else 0,
                "events_reused_at_import":batch.summary.get('events_reused',0) if batch else 0,
                "count_basis": "stored_and_reused_events_with_validated_mappings" if revision else "stored_events_with_validated_mappings"}
        return result
    if batch is None or caught_up:
        return envelope([], 0)
    try:
        load_page_types()
    except PageTypeRegistryError:
        raise HTTPException(503, detail={"code": "page_type_registry_unavailable", "message": "华军页面类型表不可用，请联系管理员"}) from None
    conditions = [YingyongbaoCheck.import_id == batch.id]
    if huajun_id:
        conditions.append(YingyongbaoCheck.huajun_id == huajun_id)
    if package_name:
        conditions.append(YingyongbaoCheck.package_name == package_name)
    if status:
        conditions.append(YingyongbaoCheck.status == status)
    if only_updates or format_kind == "events":
        conditions.append(YingyongbaoCheck.status == "updated")
    if invalid_pairs:
        conditions.append(tuple_(YingyongbaoCheck.huajun_id, YingyongbaoCheck.package_name).not_in(invalid_pairs))
    if format_kind == "events":
        # Read stored facts; check rows are mapping/evidence, not new events.
        # Scoring uses the immutable snapshot names, never mutable catalog names.
        checks = (await session.scalars(select(YingyongbaoCheck).where(*conditions)
            .order_by(YingyongbaoCheck.huajun_id, YingyongbaoCheck.id))).all()
        mappings = {}
        for row in checks:
            if row.package_valid and mapping_quality(row)["mapping_status"] == "matched":
                mappings.setdefault(row.package_name, []).append(row)
        facts = (await session.execute(select(DiscoveryEvent, StoreListing)
            .join(StoreListing, StoreListing.id == DiscoveryEvent.listing_id)
            .where(or_(DiscoveryEvent.manual_import_id == batch.id,DiscoveryEvent.id.in_(select(
                YingyongbaoImportEvent.event_id).where(YingyongbaoImportEvent.import_id==batch.id))), StoreListing.source == "yingyongbao")
            .order_by(DiscoveryEvent.created_at.desc(), DiscoveryEvent.id.desc()))).all()
        # Legacy data may contain duplicates. Keep the latest fact per listing,
        # while preserving all validated business mappings in that one event.
        eligible, seen = [], set()
        for event, listing in facts:
            if listing.store_item_id not in mappings or listing.id in seen:
                continue
            seen.add(listing.id)
            kind = "store_metadata_changed" if versions_equal(daily_version(event.old_version), daily_version(event.new_version)) else "store_version_changed"
            if event_type and event_type != kind:
                continue
            eligible.append((event, listing))
        total = len(eligible)
        if position is not None:
            if len(position) != 2 or not any([ensure_utc(e.created_at).isoformat(), e.id] == position for e, _ in eligible):
                raise _invalid_cursor()
            eligible = [(e, l) for e, l in eligible if [ensure_utc(e.created_at).isoformat(), e.id] < position]
        page = eligible[offset:offset + limit + 1]
        more = len(page) > limit
        page = page[:limit]
        items = [_event_from_check(mappings[l.store_item_id][0], l, batch, mappings[l.store_item_id], event=e, root=root) for e, l in page]
        next_token = _page_token(batch.id, [ensure_utc(page[-1][0].created_at).isoformat(), page[-1][0].id], fingerprint, settings.app_secret_key) if more else None
        return envelope(items, total, next_token)
    by_package = dedupe == "package"
    group_ids = select(func.min(YingyongbaoCheck.id)).where(*conditions).group_by(YingyongbaoCheck.package_name)
    base = select(YingyongbaoCheck).where(YingyongbaoCheck.id.in_(group_ids)) if by_package else select(YingyongbaoCheck).where(*conditions)
    total = int(await session.scalar(select(func.count()).select_from(base.subquery())) or 0)
    columns = (YingyongbaoCheck.package_name,) if by_package else (YingyongbaoCheck.huajun_id, YingyongbaoCheck.package_name, YingyongbaoCheck.id)
    if position is not None:
        if len(position) != len(columns):
            raise _invalid_cursor()
        anchor = await session.scalar(base.where(*(column == value for column, value in zip(columns, position))))
        if anchor is None:
            raise _invalid_cursor()
        base = base.where(tuple_(*columns) > tuple_(*position)) if len(columns) > 1 else base.where(columns[0] > position[0])
    rows = (await session.scalars(base.order_by(*columns).offset(offset).limit(limit + 1))).all()
    more = len(rows) > limit
    rows = rows[:limit]
    mappings = {}
    if by_package and rows:
        mapping_rows = (await session.scalars(select(YingyongbaoCheck).where(*conditions,
            YingyongbaoCheck.package_name.in_([row.package_name for row in rows])).order_by(YingyongbaoCheck.huajun_id))).all()
        for row in mapping_rows:
            mappings.setdefault(row.package_name, []).append(row)
    items = []
    for row in rows:
        item = CheckOut.model_validate(row)
        item.huajun_ids = [m.huajun_id for m in mappings.get(row.package_name) or [row]]
        item.page_type = huajun_mapping(row)['page_type']
        item.huajun_mappings = [huajun_mapping(m) for m in mappings.get(row.package_name) or [row]]
        quality = mapping_quality(row)
        item.mapping_status, item.mapping_score = quality["mapping_status"], quality["mapping_score"]
        items.append(item)
    position = ([rows[-1].package_name] if by_package else [rows[-1].huajun_id, rows[-1].package_name, rows[-1].id]) if rows else None
    next_token = _page_token(batch.id, position, fingerprint, settings.app_secret_key) if more else None
    return envelope(items, total, next_token)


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
