"""External data API surface (contract: docs/EXTERNAL_API_DESIGN.md).

New-surface code for the public ``/api/v1`` contract lives here so
``app/open_api.py`` keeps its original shape and this module grows as one
reviewable unit:

- ``GET /api/v1/ping`` — liveness probe, no auth, no database.
- ``GET /api/v1/open/software/{id}`` and ``/software/{id}/events`` — the
  cross-source software entity view.
- ``GET /api/v1/open/evidence/{id}`` and ``/content`` — provenance metadata
  plus the locally stored snapshot body (pure file read, no outbound request).
- ``GET/POST/DELETE /api/v1/open/subscriptions`` (+ ``/{id}/test``) — the
  per-key webhook subscription shell over ``watch_rules`` +
  ``notification_channels``; outbound delivery reuses the existing pipeline
  with its full SSRF guard (http/https only, host screened before every
  request, loopback/private/reserved addresses refused).
- The unified error envelope for the open surface (``/api/v1/open/*`` and
  ``/api/v1/ping``), mapped from ``HTTPException``/``RequestValidationError``
  and unexpected 500s; internal endpoints keep FastAPI's default shapes.
- ``X-RateLimit-*`` response headers plus the 304 quota compensation.
- ``/openapi.json`` schema trimming (open paths only) and ``/docs`` backed by
  the vendored Swagger UI assets under ``app/static/vendor/swagger-ui/``.
- The incremental cursor codec shared with ``app/open_api.py``.

Wiring is a single call: :func:`setup_external_api` from ``app.main``.
"""
from __future__ import annotations

from starlette._utils import get_route_path

import base64
import binascii
import gzip
import hashlib
import json
import logging
import html
import secrets
import time
import uuid as uuid_module
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import desc, func, select, tuple_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from starlette.exceptions import HTTPException as StarletteHTTPException

from app import db as app_db
from app.config import Settings, get_settings
from app.db import get_session
from app.models import (
    API_KEY_SCOPE_CATALOG_WEBHOOK,
    API_KEY_SCOPE_FULL,
    ApiKey,
    ApiKeyRateWindow,
    ApiRequestLog,
    ChannelType,
    DiscoveryEvent,
    EventType,
    EvidenceSnapshot,
    NotificationChannel,
    SoftwareEntity,
    StoreListing,
    WatchRule,
)
from app.schemas import (
    OpenEventOut,
    OpenEvidenceOut,
    OpenListingOut,
    OpenPage,
    OpenPingOut,
    OpenSoftwareDetailOut,
    OpenSubscriptionCreate,
    OpenSubscriptionCreated,
    OpenSubscriptionOut,
)
from app.security import (
    api_key_scopes,
    decrypt_secret,
    encrypt_secret,
    get_open_api_key,
)
from app.services.audit import write_audit
from app.services.notifications import send_channel_config, test_payload
from app.services.url_safety import UnsafeSourceUrl, ensure_safe_source_url, validate_url_syntax
from app.source_registry import ACTIVE_SOURCE_KEYS
from app.timeutil import ensure_utc, utcnow

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/open", tags=["open-data"])
ping_router = APIRouter(tags=["open-data"])

_SESSION = Annotated[AsyncSession, Depends(get_session)]
_KEY = Annotated[ApiKey, Depends(get_open_api_key)]
_SETTINGS = Annotated[Settings, Depends(get_settings)]
EventTypesQuery = Annotated[list[EventType] | None, Query(max_length=4, description="重复传入 event_types，按任一类型匹配，最多 4 项；不能与 event_type 同时使用")]


def selected_event_types(event_type, event_types, default=None):
    if event_type is not None and event_types is not None:
        raise _error(400, "conflicting_event_types", "event_type 与 event_types 不能同时使用，请只选择一种筛选方式")
    if event_types is not None:
        return list(dict.fromkeys(event_types))
    return [event_type] if event_type is not None else default


class OpenEventPage(OpenPage):
    items: list[OpenEventOut]

# The open surface whose errors/responses follow the external contract.
_OPEN_PATH_PREFIXES = ("/api/v1/open", "/api/v1/ping")

# Snapshot bodies are third-party store pages: only serve content types from
# this whitelist, everything else falls back to octet-stream (forced download).
_ALLOWED_CONTENT_TYPES = {
    "text/html": "text/html; charset=utf-8",
    "application/xhtml+xml": "application/xhtml+xml",
    "application/json": "application/json",
    "text/plain": "text/plain; charset=utf-8",
    "application/xml": "application/xml",
    "text/xml": "text/xml",
    "application/pdf": "application/pdf",
    "image/png": "image/png",
    "image/jpeg": "image/jpeg",
}
# Hard cap for one snapshot body read; store pages are far below this and a
# runaway file must not pin the API worker.
_MAX_SNAPSHOT_BYTES = 64 * 1024 * 1024

# Cursor/events pagination: page size bounds are enforced by FastAPI Query
# constraints (limit ge=1 le=500, offset ge=0) exactly like the rest of the
# open API — no silent clamping, out-of-range values are a 422.

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_CURSOR_VERSION = "v1"


class OpenApiError(HTTPException):
    """HTTPException carrying the machine-readable open-API envelope."""

    def __init__(self, status_code: int, code: str, message: str, headers: dict | None = None):
        super().__init__(status_code=status_code, detail={"code": code, "message": message}, headers=headers)


def _error(status_code: int, code: str, message: str, headers: dict | None = None) -> HTTPException:
    return OpenApiError(status_code, code, message, headers)


# ---------------------------------------------------------------------------
# Incremental cursor codec (5.3): opaque base64url("v1:<epoch micros>:<id>").
# Microsecond precision is load-bearing: the resume predicate compares
# (created_at, id) strictly greater, so truncating to milliseconds would replay
# the cursor event itself and everything sharing its millisecond.
# ---------------------------------------------------------------------------


def encode_event_cursor(created_at: datetime, event_id: str) -> str:
    aware = ensure_utc(created_at)
    assert aware is not None
    delta = aware - _EPOCH
    micros = delta.days * 86_400_000_000 + delta.seconds * 1_000_000 + delta.microseconds
    raw = f"{_CURSOR_VERSION}:{micros}:{event_id}".encode("ascii")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def decode_event_cursor(cursor: str) -> tuple[datetime, str]:
    if cursor == "start":
        return _EPOCH, str(uuid_module.UUID(int=0))
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii")).decode("ascii")
        version, micros_text, event_id = raw.split(":", 2)
        micros = int(micros_text)
        if version != _CURSOR_VERSION or micros < 0:
            raise ValueError("unsupported cursor")
        uuid_module.UUID(event_id)
    except (ValueError, UnicodeDecodeError, binascii.Error):
        raise _error(400, "invalid_cursor", "游标无效，请使用响应返回的 next_cursor 或 latest_cursor") from None
    return _EPOCH + timedelta(microseconds=micros), event_id


# ---------------------------------------------------------------------------
# Response envelopes (5.1). Offset mode keeps total/offset; cursor mode skips
# the expensive count (total/offset null) and carries next_cursor/has_more.
# ---------------------------------------------------------------------------


def offset_page(items: list, total: int, limit: int, offset: int, latest_cursor: str | None = None) -> dict:
    return {
        "generated_at": utcnow(),
        "total": total,
        "limit": limit,
        "offset": offset,
        "next_cursor": None,
        "latest_cursor": latest_cursor,
        "has_more": offset + len(items) < total,
        "items": items,
    }


def cursor_page(
    items: list,
    limit: int,
    next_cursor: str | None,
    latest_cursor: str | None = None,
    resume_cursor: str | None = None,
) -> dict:
    return {
        "generated_at": utcnow(),
        "total": None,
        "limit": limit,
        "offset": None,
        "next_cursor": next_cursor,
        "latest_cursor": latest_cursor,
        "resume_cursor": resume_cursor,
        "has_more": next_cursor is not None,
        "items": items,
    }


def event_out(row: DiscoveryEvent, listing_summary: OpenListingOut | None = None) -> OpenEventOut:
    return OpenEventOut(
        id=row.id,
        event_type=row.event_type,
        old_version=row.old_version,
        new_version=row.new_version,
        changed_fields=row.changed_fields or [],
        created_at=row.created_at,
        evidence_id=row.evidence_snapshot_id,
        manual_import_id=row.manual_import_id,
        listing=listing_summary or OpenListingOut.model_validate(row.listing),
    )


async def event_stream_page(
    session: AsyncSession,
    conditions: list,
    *,
    limit: int,
    offset: int,
    cursor: str | None,
    with_latest_cursor: bool = True,
) -> dict:
    """Shared pagination body for every event endpoint.

    Offset mode browses ``created_at`` desc (id desc breaks ties); cursor mode
    resumes strictly after ``(created_at, id)`` in ascending order so no event
    is skipped or replayed, same-microsecond events included (the id is the
    tie-breaker inside the cursor itself).
    """
    if cursor is not None:
        cursor_ts, cursor_id = decode_event_cursor(cursor)
        rows = (
            await session.scalars(
                select(DiscoveryEvent)
                .options(selectinload(DiscoveryEvent.listing))
                .join(DiscoveryEvent.listing)
                .where(
                    *conditions,
                    tuple_(DiscoveryEvent.created_at, DiscoveryEvent.id) > (cursor_ts, cursor_id),
                )
                .order_by(DiscoveryEvent.created_at.asc(), DiscoveryEvent.id.asc())
                .limit(limit + 1)
            )
        ).all()
        has_more = len(rows) > limit
        page_rows = rows[:limit]
        # 记账必须用不含 cursor 谓词的基础过滤：消费方追平时 latest_cursor
        # 仍是数据集末尾的增量游标，否则轮询配方 §8.3 断链、退化为全量重拉
        # （docs-0 审计残留：谓词并入 conditions 再记账，追平即 null）。
        latest = await _latest_event_cursor(session, conditions) if with_latest_cursor else None
        return cursor_page(
            [event_out(row) for row in page_rows],
            limit,
            encode_event_cursor(page_rows[-1].created_at, page_rows[-1].id) if has_more and page_rows else None,
            latest,
            encode_event_cursor(page_rows[-1].created_at, page_rows[-1].id) if page_rows else cursor,
        )

    total = await session.scalar(
        select(func.count())
        .select_from(DiscoveryEvent)
        .join(DiscoveryEvent.listing)
        .where(*conditions)
    )
    rows = (
        await session.scalars(
            select(DiscoveryEvent)
            .options(selectinload(DiscoveryEvent.listing))
            .join(DiscoveryEvent.listing)
            .where(*conditions)
            .order_by(desc(DiscoveryEvent.created_at), desc(DiscoveryEvent.id))
            .limit(limit)
            .offset(offset)
        )
    ).all()
    latest = await _latest_event_cursor(session, conditions) if with_latest_cursor else None
    return offset_page([event_out(row) for row in rows], int(total or 0), limit, offset, latest)


async def _latest_event_cursor(session: AsyncSession, conditions: list) -> str | None:
    """Cursor of the dataset's current last event (client sync bookmark)."""
    row = await session.scalar(
        select(DiscoveryEvent)
        .join(DiscoveryEvent.listing)
        .where(*conditions)
        .order_by(desc(DiscoveryEvent.created_at), desc(DiscoveryEvent.id))
        .limit(1)
    )
    if row is None:
        return None
    return encode_event_cursor(row.created_at, row.id)


# ---------------------------------------------------------------------------
# ETag helpers (5.5): single-object endpoints support If-None-Match -> 304.
# ---------------------------------------------------------------------------


def compute_etag(*parts: object) -> str:
    digest = hashlib.sha256("|".join(str(part) for part in parts).encode("utf-8")).hexdigest()
    return digest[:16]


def etag_matches(request: Request, etag: str) -> bool:
    header = request.headers.get("if-none-match")
    if not header:
        return False
    candidates = [candidate.strip() for candidate in header.split(",")]
    for candidate in candidates:
        if candidate == "*":
            return True
        if candidate.startswith("W/"):
            candidate = candidate[2:]
        if candidate.strip('"') == etag:
            return True
    return False


def not_modified(etag: str) -> Response:
    return Response(status_code=304, headers={"ETag": f'"{etag}"'})


# ---------------------------------------------------------------------------
# New open endpoints
# ---------------------------------------------------------------------------


@ping_router.get("/api/v1/ping", response_model=OpenPingOut, summary="探活")
async def ping(settings: _SETTINGS) -> OpenPingOut:
    """Liveness for reverse proxies and consumers: no auth, no DB, no quota."""
    return OpenPingOut(pong=True, version=settings.app_version, generated_at=utcnow())


@router.get("/software/{software_id}", response_model=OpenSoftwareDetailOut, summary="软件实体详情")
async def open_software_detail(
    software_id: str, request: Request, response: Response, _key: _KEY, session: _SESSION
) -> Response:
    entity = await session.get(SoftwareEntity, software_id)
    if entity is None:
        raise _error(404, "software_not_found", "软件实体不存在")
    etag = compute_etag(ensure_utc(entity.last_seen_at), entity.id)
    response.headers["ETag"] = f'"{etag}"'
    if etag_matches(request, etag):
        return not_modified(etag)
    listings = (
        await session.scalars(
            select(StoreListing)
            .where(
                StoreListing.software_id == entity.id,
                StoreListing.is_active.is_(True),
                StoreListing.source.in_(ACTIVE_SOURCE_KEYS),
            )
            .order_by(desc(StoreListing.last_seen_at))
        )
    ).all()
    return OpenSoftwareDetailOut(
        id=entity.id,
        canonical_name=entity.canonical_name,
        publisher=entity.publisher,
        verification_status=entity.verification_status,
        confidence=entity.confidence,
        first_seen_at=entity.first_seen_at,
        last_seen_at=entity.last_seen_at,
        listing_count=len(listings),
        listings=[OpenListingOut.model_validate(row) for row in listings],
    )


@router.get("/software/{software_id}/events", response_model=OpenEventPage, summary="软件实体跨源事件历史")
async def open_software_events(
    software_id: str,
    _key: _KEY,
    session: _SESSION,
    event_type: EventType | None = None,
    event_types: EventTypesQuery = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    cursor: str | None = None,
) -> dict:
    """Version history across every source for one software entity.

    Like the global stream, the event ledger stays visible for delisted
    listings (tombstones) — only the ``source in ACTIVE_SOURCE_KEYS`` filter
    applies; the detail endpoints are the ones that hide inactive listings.
    """
    entity = await session.get(SoftwareEntity, software_id)
    if entity is None:
        raise _error(404, "software_not_found", "软件实体不存在")
    conditions = [
        StoreListing.software_id == entity.id,
        StoreListing.source.in_(ACTIVE_SOURCE_KEYS),
    ]
    kinds = selected_event_types(event_type, event_types)
    if kinds:
        conditions.append(DiscoveryEvent.event_type.in_(kinds))
    return await event_stream_page(session, conditions, limit=limit, offset=offset, cursor=cursor)


def _snapshot_file(row: EvidenceSnapshot) -> Path:
    """Resolve the stored gzip path, refusing anything outside the snapshot dir."""
    path = Path(row.storage_path)
    try:
        resolved = path.resolve()
        resolved.relative_to(Path(get_settings().snapshot_dir).resolve())
    except (ValueError, OSError):
        raise _error(404, "evidence_not_found", "证据快照不存在") from None
    return resolved


def _snapshot_suffix(row: EvidenceSnapshot, path: Path) -> str:
    name = path.name
    if name.startswith(row.sha256) and name.endswith(".gz"):
        suffix = name[len(row.sha256): -len(".gz")]
        return suffix if suffix.startswith(".") else ".html"
    return ".html"


@router.get("/evidence/{evidence_id}", response_model=OpenEvidenceOut, summary="证据快照元数据")
async def open_evidence_meta(
    evidence_id: str, request: Request, response: Response, _key: _KEY, session: _SESSION
) -> Response:
    row = await session.get(EvidenceSnapshot, evidence_id)
    if row is None:
        raise _error(404, "evidence_not_found", "证据快照不存在")
    response.headers["ETag"] = f'"{row.sha256}"'
    if etag_matches(request, row.sha256):
        return not_modified(row.sha256)
    event_id = await session.scalar(
        select(DiscoveryEvent.id).where(DiscoveryEvent.evidence_snapshot_id == row.id).limit(1)
    )
    path = _snapshot_file(row)
    size_bytes: int | None = None
    try:
        with gzip.open(path, "rb") as handle:
            size_bytes = 0
            while chunk := handle.read(1024 * 1024):
                size_bytes += len(chunk)
    except (OSError, EOFError, gzip.BadGzipFile):
        size_bytes = None  # file pruned/corrupt: metadata stays available
    retention = get_settings().snapshot_retention_days
    return OpenEvidenceOut(
        id=row.id,
        event_id=event_id,
        source=row.source,
        url=row.url,
        fetched_at=row.fetched_at,
        http_status=row.http_status,
        content_type=row.content_type,
        sha256=row.sha256,
        size_bytes=size_bytes,
        available_until=(ensure_utc(row.fetched_at) or utcnow()) + timedelta(days=retention),
    )


@router.get("/evidence/{evidence_id}/content", summary="证据快照原文", response_class=Response)
async def open_evidence_content(evidence_id: str, request: Request, _key: _KEY, session: _SESSION) -> Response:
    row = await session.get(EvidenceSnapshot, evidence_id)
    if row is None:
        raise _error(404, "evidence_not_found", "证据快照不存在")
    path = _snapshot_file(row)
    if not path.is_file():
        # Row present, body pruned by the retention worker: 410 separates this
        # from 404 (row gone) so consumers can distinguish the two states.
        raise _error(410, "evidence_expired", "证据快照原文已超出保留期被清理，元数据仍可查询")
    if etag_matches(request, row.sha256):
        return not_modified(row.sha256)
    try:
        with gzip.open(path, "rb") as handle:
            data = handle.read(_MAX_SNAPSHOT_BYTES + 1)
    except (OSError, EOFError, gzip.BadGzipFile):
        raise _error(410, "evidence_expired", "证据快照原文不可读，元数据仍可查询") from None
    if len(data) > _MAX_SNAPSHOT_BYTES:
        raise _error(410, "evidence_expired", "证据快照原文超出可服务大小")
    content_type = _ALLOWED_CONTENT_TYPES.get((row.content_type or "").split(";")[0].strip().lower())
    suffix = _snapshot_suffix(row, path)
    return Response(
        content=data,
        media_type=content_type or "application/octet-stream",
        headers={
            "ETag": f'"{row.sha256}"',
            # Route-set cache/CSP/disposition headers survive the global
            # middleware because it uses setdefault (app.main wiring).
            "Cache-Control": "public, max-age=86400, immutable",
            "Content-Disposition": f'attachment; filename="{row.sha256}{suffix}"',
            "Content-Security-Policy": "sandbox",
        },
    )


# ---------------------------------------------------------------------------
# Webhook subscriptions (7): a thin per-key shell over watch_rules +
# notification_channels. Delivery itself stays the existing outbox pipeline.
# ---------------------------------------------------------------------------


async def _require_webhook_scope(
    key: Annotated[ApiKey, Depends(get_open_api_key)],
    session: _SESSION,
) -> ApiKey:
    scopes = api_key_scopes(key)
    if not {API_KEY_SCOPE_CATALOG_WEBHOOK,API_KEY_SCOPE_FULL,'business:write','operations:manage'}.intersection(scopes):
        raise HTTPException(
            status_code=403,
            detail={"code": "forbidden", "message": "此 API Key 无订阅管理权限，需要 catalog:webhook、business:write、operations:manage 或 full scope"},
        )
    if not {API_KEY_SCOPE_CATALOG_WEBHOOK,API_KEY_SCOPE_FULL}.intersection(scopes):
        from app.models import User,UserRole
        creator=await session.get(User,key.created_by_user_id) if key.created_by_user_id else None
        if creator is None or not creator.is_active or creator.workspace_id!=key.workspace_id or creator.role not in {UserRole.OWNER,UserRole.ADMIN}:
            raise HTTPException(403,detail={'code':'forbidden','message':'业务 Key 的订阅管理需要有效管理员或所有者角色'})
    return key


_WEBHOOK_KEY = Annotated[ApiKey, Depends(_require_webhook_scope)]


def _require_subscriptions_enabled(settings: Settings) -> None:
    if not settings.open_api_subscriptions_enabled:
        raise _error(404, "not_found", "订阅功能未启用")


def _mask_url(url: str) -> str:
    parsed = urlparse(url)
    netloc = parsed.netloc
    return f"{parsed.scheme}://{netloc}/***" if netloc else "***"


def _mask_configs(channel: NotificationChannel, settings: Settings) -> str:
    try:
        config = json.loads(decrypt_secret(channel.config_encrypted, settings))
        return _mask_url(str(config.get("url") or ""))
    except Exception:
        return "***"


async def _owned_subscription(session: AsyncSession, key: ApiKey, subscription_id: str) -> WatchRule:
    row = await session.get(WatchRule, subscription_id)
    # Soft-deleted (disabled) subscriptions are gone for their owner: a second
    # DELETE or a test delivery reports 404, never resurrects state.
    if row is None or row.created_by_api_key_id != key.id or not row.is_enabled:
        raise _error(404, "subscription_not_found", "订阅不存在")
    return row


def _subscription_out(rule: WatchRule, channel: NotificationChannel | None, settings: Settings) -> OpenSubscriptionOut:
    return OpenSubscriptionOut(
        id=rule.id,
        name=rule.name,
        url=_mask_configs(channel, settings) if channel else "***",
        event_types=list(rule.event_types or []),
        sources=list(rule.sources or []),
        categories=list(rule.categories or []),
        keywords=list(rule.keywords or []),
        enabled=bool(rule.is_enabled and (channel.is_enabled if channel else False)),
        created_at=rule.created_at,
    )


@router.get("/subscriptions", response_model=list[OpenSubscriptionOut], summary="列出本 Key 名下订阅")
async def list_subscriptions(
    key: _WEBHOOK_KEY, session: _SESSION, settings: _SETTINGS
) -> list[OpenSubscriptionOut]:
    _require_subscriptions_enabled(settings)
    rules = (
        await session.scalars(
            select(WatchRule).where(WatchRule.created_by_api_key_id == key.id).order_by(WatchRule.created_at)
        )
    ).all()
    channel_ids = [cid for rule in rules for cid in (rule.channel_ids or [])]
    channels = {
        row.id: row
        for row in (
            await session.scalars(select(NotificationChannel).where(NotificationChannel.id.in_(channel_ids or ["-"])))
        ).all()
    }
    return [_subscription_out(rule, channels.get((rule.channel_ids or [""])[0]), settings) for rule in rules]


@router.post("/subscriptions", response_model=OpenSubscriptionCreated, status_code=200, summary="创建订阅")
async def create_subscription(
    data: OpenSubscriptionCreate, response: Response, key: _WEBHOOK_KEY, session: _SESSION, settings: _SETTINGS
) -> OpenSubscriptionCreated:
    _require_subscriptions_enabled(settings)
    response.headers["Cache-Control"] = "no-store"
    # SSRF guard, creation time (hard constraint): http/https only, hostname
    # screened, literal and DNS-resolved addresses must be global — the same
    # app/services/url_safety.py chain the delivery path enforces per hop.
    try:
        validate_url_syntax(data.url)
        await ensure_safe_source_url(data.url)
    except UnsafeSourceUrl as exc:
        raise _error(400, "unsafe_webhook_url", str(exc)) from None
    bad_sources = [source for source in data.sources if source not in ACTIVE_SOURCE_KEYS]
    if bad_sources:
        raise _error(400, "unknown_source", f"未知来源：{bad_sources[0]}，可用值见 /sources")
    name = data.name.strip()

    # Serialize subscription count + INSERT with revocation and scope edits.
    # Auth committed before DNS validation; reload under the lock so a Key
    # revoked/expired while validation ran cannot create another subscription.
    locked_key = await session.scalar(select(ApiKey).where(ApiKey.id == key.id)
                                      .with_for_update().execution_options(populate_existing=True))
    if (locked_key is None or not locked_key.is_active
            or (locked_key.expires_at is not None and ensure_utc(locked_key.expires_at) <= utcnow())
            or not {API_KEY_SCOPE_CATALOG_WEBHOOK, API_KEY_SCOPE_FULL}.intersection(api_key_scopes(locked_key))):
        raise _error(401, "unauthorized", "无效 API Key")

    # Quota is checked AFTER payload safety/duplicate validation so callers get
    # the actionable error (a bad URL is bad regardless of remaining quota).
    # Soft-deleted (is_enabled=False) subscriptions are gone for their owner
    # (see _owned_subscription), so they no longer count against the ceiling —
    # otherwise DELETE would never release quota and the per-key cap silently
    # becomes a lifetime cap.
    owned = await session.scalar(
        select(func.count())
        .select_from(WatchRule)
        .where(WatchRule.created_by_api_key_id == key.id, WatchRule.is_enabled.is_(True))
    )
    if int(owned or 0) >= settings.open_api_max_subscriptions_per_key:
        raise _error(
            409,
            "subscription_limit_reached",
            f"每个 Key 最多创建 {settings.open_api_max_subscriptions_per_key} 条订阅",
        )
    duplicate_rule = await session.scalar(
        select(WatchRule.id).where(WatchRule.workspace_id == key.workspace_id, WatchRule.name == name)
    )
    duplicate_channel = await session.scalar(
        select(NotificationChannel.id).where(
            NotificationChannel.workspace_id == key.workspace_id, NotificationChannel.name == name
        )
    )
    if duplicate_rule or duplicate_channel:
        raise _error(409, "duplicate_name", "同名订阅或通知渠道已存在")

    signing_secret = secrets.token_urlsafe(32)
    channel = NotificationChannel(
        workspace_id=key.workspace_id,
        name=name,
        channel_type=ChannelType.WEBHOOK,
        is_enabled=True,
        config_encrypted=encrypt_secret(json.dumps({"url": data.url, "signing_secret": signing_secret}), settings),
        created_by_api_key_id=key.id,
    )
    session.add(channel)
    try:
        # Both INSERTs inside one IntegrityError guard: notification_channels
        # carries the same UNIQUE(workspace, name) as watch_rules, so the
        # concurrent-race loser can surface on either flush — both must map
        # to 409 duplicate_name, never a bare 500 (§7.1).
        await session.flush()  # channel 先落库：需要 channel.id 填 channel_ids
        rule = WatchRule(
            workspace_id=key.workspace_id,
            name=name,
            is_enabled=True,
            event_types=[event.value for event in data.event_types],
            sources=list(data.sources),
            categories=list(data.categories),
            keywords=list(data.keywords),
            channel_ids=[channel.id],
            created_by_api_key_id=key.id,
        )
        session.add(rule)
        await session.flush()
    except IntegrityError:
        # Concurrent same-name create lost the UNIQUE(workspace, name) race.
        await session.rollback()
        raise _error(409, "duplicate_name", "同名订阅或通知渠道已存在") from None
    await write_audit(
        session,
        action="subscription.created",
        workspace_id=key.workspace_id,
        resource_type="subscription",
        resource_id=rule.id,
        metadata={"name": rule.name, "api_key_prefix": key.prefix},
    )
    await session.commit()
    return OpenSubscriptionCreated(
        id=rule.id,
        name=rule.name,
        url=_mask_url(data.url),
        event_types=[event.value for event in data.event_types],
        sources=list(data.sources),
        categories=list(data.categories),
        keywords=list(data.keywords),
        enabled=True,
        created_at=rule.created_at,
        signing_secret=signing_secret,
    )


@router.delete("/subscriptions/{subscription_id}", summary="删除订阅（软删：停用关联规则与渠道）")
async def delete_subscription(
    subscription_id: str, key: _WEBHOOK_KEY, session: _SESSION, settings: _SETTINGS
) -> dict[str, str]:
    _require_subscriptions_enabled(settings)
    rule = await _owned_subscription(session, key, subscription_id)
    rule.is_enabled = False
    channel_id = (rule.channel_ids or [""])[0]
    if channel_id:
        channel = await session.get(NotificationChannel, channel_id)
        if channel is not None:
            channel.is_enabled = False
    await write_audit(
        session,
        action="subscription.deleted",
        workspace_id=key.workspace_id,
        resource_type="subscription",
        resource_id=rule.id,
        metadata={"name": rule.name, "api_key_prefix": key.prefix},
    )
    await session.commit()
    return {"status": "deleted"}


@router.post("/subscriptions/{subscription_id}/test", summary="向订阅 URL 投递一条测试事件")
async def test_subscription(
    subscription_id: str, key: _WEBHOOK_KEY, session: _SESSION, settings: _SETTINGS
) -> dict[str, str]:
    _require_subscriptions_enabled(settings)
    rule = await _owned_subscription(session, key, subscription_id)
    channel_id = (rule.channel_ids or [""])[0]
    channel = await session.get(NotificationChannel, channel_id) if channel_id else None
    if channel is None or not channel.is_enabled:
        raise _error(404, "subscription_not_found", "订阅不存在或已停用")
    try:
        config = json.loads(decrypt_secret(channel.config_encrypted, settings))
        result = await send_channel_config(
            ChannelType.WEBHOOK.value, config, test_payload(settings), settings=settings
        )
    except Exception as exc:  # delivery failures are the caller's diagnostic
        channel.last_test_status = "failed"
        channel.last_error = str(exc)[:2000]
        channel.last_test_at = utcnow()
        await session.commit()
        return {"status": "failed", "error": str(exc)[:500]}
    channel.last_test_status = "success"
    channel.last_error = None
    channel.last_test_at = utcnow()
    await session.commit()
    return {"status": "sent", "response_code": str(result.status_code)}


# ---------------------------------------------------------------------------
# Middleware: X-RateLimit-* headers on the open surface + 304 compensation.
# The auth dependency already recorded the accounting snapshot on
# request.state.open_rate_limit; 304 responses get their single counted
# request refunded here (fixed current window, count > 0 only).
# ---------------------------------------------------------------------------


def _is_open_path(path: str) -> bool:
    return path.startswith(_OPEN_PATH_PREFIXES)


async def _compensate_304(key_id: str, window_started_at: datetime) -> None:
    current_window = utcnow().replace(minute=0, second=0, microsecond=0)
    try:
        # app_db.SessionLocal is read lazily: tests rebind it on the module and
        # the api service builds it from DATABASE_URL at import.
        async with app_db.SessionLocal() as session:
            if ensure_utc(window_started_at) != current_window:
                return
            await session.execute(
                update(ApiKeyRateWindow).where(
                    ApiKeyRateWindow.api_key_id == key_id,
                    ApiKeyRateWindow.window_started_at == current_window,
                    ApiKeyRateWindow.request_count > 0,
                ).values(request_count=ApiKeyRateWindow.request_count - 1)
            )
            await session.commit()
    except Exception:
        # Compensation is best-effort, matching the fail-open counting design.
        logger.exception("open-api 304 quota compensation failed")


async def _open_rate_headers(request: Request, call_next):
    response = await call_next(request)
    if get_route_path(request.scope).startswith('/api/v1/open/business/') or get_route_path(request.scope)=='/api/v1/open/capabilities':
        response.headers['Cache-Control']='no-store'
    if _is_open_path(get_route_path(request.scope)):
        info = getattr(request.state, "open_rate_limit", None)
        if info is not None:
            limit = int(info["limit"])
            count = int(info["count"])
            started = ensure_utc(info["window_started_at"]) or utcnow()
            response.headers["X-RateLimit-Limit"] = str(limit)
            response.headers["X-RateLimit-Remaining"] = str(max(0, limit - count))
            response.headers["X-RateLimit-Reset"] = str(int(started.timestamp()) + 3600)
            if response.status_code == 304:
                await _compensate_304(str(info["key_id"]), started)
    return response


# ---------------------------------------------------------------------------
# Per-request access log for the operator console (api_request_logs).
# Ping is exempt: it is the liveness probe and must stay "不查库、不限流".
# Best-effort like the quota accounting — a logging failure never fails the
# request. api_key_id stays NULL for anonymous/rejected attempts (401/403).
# ---------------------------------------------------------------------------

_PING_PATH = "/api/v1/ping"


async def _write_open_access_log(
    request: Request, status_code: int, duration_ms: int, info: dict | None
) -> None:
    try:
        user_agent = (request.headers.get("user-agent") or "").strip()[:300]
        # app_db.SessionLocal is read lazily, mirroring _compensate_304 above:
        # tests rebind it on the module.
        async with app_db.SessionLocal() as session:
            session.add(
                ApiRequestLog(
                    api_key_id=str(info["key_id"]) if info else None,
                    method=request.method[:8],
                    request_id=getattr(request.state, "open_request_id", None),
                    path=request.url.path[:500],
                    status_code=status_code,
                    duration_ms=max(0, duration_ms),
                    client_ip=request.client.host if request.client else None,
                    user_agent=user_agent or None,
                )
            )
            await session.commit()
    except Exception:
        logger.debug("open-api access log write failed", exc_info=True)


async def _open_access_log(request: Request, call_next):
    started = time.perf_counter()
    # Generate correlation IDs server-side; never persist arbitrary header
    # content or credentials accidentally supplied as a request ID.
    request.state.open_request_id = uuid_module.uuid4().hex
    try:
        response = await call_next(request)
    except Exception:
        if _is_open_path(get_route_path(request.scope)) and get_route_path(request.scope) != _PING_PATH:
            await _write_open_access_log(request, 500, int((time.perf_counter() - started) * 1000),
                                         getattr(request.state, "open_rate_limit", None))
        raise
    try:
        path = get_route_path(request.scope)
        if _is_open_path(path) and path != _PING_PATH:
            response.headers["X-Request-ID"] = request.state.open_request_id
            info = getattr(request.state, "open_rate_limit", None)
            duration_ms = int((time.perf_counter() - started) * 1000)
            await _write_open_access_log(request, response.status_code, duration_ms, info)
    except Exception:
        logger.debug("open-api access log middleware failed", exc_info=True)
    return response


# ---------------------------------------------------------------------------
# Unified error envelope (5.4). Open paths only; internal endpoints keep the
# FastAPI defaults verbatim.
# ---------------------------------------------------------------------------

_STATUS_CODE_MAP = {
    400: "invalid_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    410: "gone",
    422: "validation_error",
    429: "rate_limited",
    503: "service_unavailable",
    500: "internal_error",
    503: "service_unavailable",
}

_STATUS_MESSAGES = {
    400: "请求参数不合法",
    401: "无效 API Key",
    403: "无权访问该资源",
    404: "资源不存在",
    405: "该端点不支持此方法",
    409: "请求与当前状态冲突",
    410: "资源已过期",
    429: "请求过于频繁，请稍后重试",
    500: "服务器内部错误",
    503: "依赖服务暂不可用，请稍后重试",
}


def _envelope(status_code: int, detail: object) -> dict:
    if isinstance(detail, dict) and isinstance(detail.get("code"), str):
        message = detail.get("message") or _STATUS_MESSAGES.get(status_code, "请求失败")
        return {"code": detail["code"], "message": message}
    message = detail if isinstance(detail, str) and detail else _STATUS_MESSAGES.get(status_code, "请求失败")
    return {"code": _STATUS_CODE_MAP.get(status_code, "internal_error"), "message": message}


def _install_error_envelope(app) -> None:
    def _with_request_id(request: Request, headers: dict | None) -> dict:
        # Contract (5.4): open-surface errors carry X-Request-ID. The global
        # middleware sets one too; this guards the envelope on its own.
        merged = dict(headers or {})
        merged.setdefault("X-Request-ID", getattr(request.state, "open_request_id", None) or uuid_module.uuid4().hex)
        return merged

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> Response:
        if not _is_open_path(get_route_path(request.scope)):
            return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)
        return JSONResponse(
            {"detail": _envelope(exc.status_code, exc.detail)},
            status_code=exc.status_code,
            headers=_with_request_id(request, exc.headers),
        )

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError) -> Response:
        if not _is_open_path(get_route_path(request.scope)):
            # Byte-for-byte the FastAPI default shape for internal endpoints.
            return JSONResponse({"detail": jsonable_encoder(exc.errors())}, status_code=422)
        return JSONResponse(
            {"detail": {"code": "validation_error", "message": "请求参数校验失败"}},
            status_code=422,
            headers=_with_request_id(request, None),
        )

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception) -> Response:
        if not _is_open_path(get_route_path(request.scope)):
            # Same body/status Starlette would have produced without a handler.
            return JSONResponse({"detail": "Internal Server Error"}, status_code=500)
        logger.exception("open-api unhandled error", extra={"path": request.url.path})
        return JSONResponse(
            {"detail": {"code": "internal_error", "message": "服务器内部错误"}},
            status_code=500,
            headers=_with_request_id(request, None),
        )


# ---------------------------------------------------------------------------
# Schema trimming (8) + local Swagger UI (6.0)
# ---------------------------------------------------------------------------

_OPENAPI_ALLOWED_PREFIXES = ("/api/v1/open", "/api/v1/ping")


def _install_schema_trim(app) -> None:
    original_openapi = app.openapi

    def trimmed_openapi() -> dict:
        schema = original_openapi()
        schema["paths"] = {
            path: operations
            for path, operations in schema.get("paths", {}).items()
            if path.startswith(_OPENAPI_ALLOWED_PREFIXES)
        }
        return schema

    app.openapi = trimmed_openapi


def _install_docs(app, settings: Settings) -> None:
    if not settings.api_docs_enabled or not app.openapi_url:
        return
    # Swagger UI served strictly from the vendored assets (app/static/vendor/
    # swagger-ui/, v5.34.0): the global CSP forbids CDN scripts, which is why
    # the docs page was disabled historically.
    async def swagger_ui(request: Request) -> HTMLResponse:
        # FastAPI's default initializer is inline and blocked by script-src
        # 'self'. Keep the same CSP and initialize from a local external file.
        root = html.escape(request.scope.get("root_path", ""), quote=True)
        return HTMLResponse(
            '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>'+html.escape(settings.app_name)+' 开放 API 文档 · 华军软件园</title>'
            '<link rel="stylesheet" href="'+root+'/static/vendor/swagger-ui/swagger-ui.css">'
            '<link rel="icon" href="'+root+'/static/huajun.ico"></head><body>'
            '<div id="swagger-ui" data-openapi-url="'+root+html.escape(app.openapi_url,quote=True)+'"></div>'
            '<script src="'+root+'/static/vendor/swagger-ui/swagger-ui-bundle.js"></script>'
            '<script src="'+root+'/static/swagger-init.js"></script></body></html>'
        )

    app.add_route("/docs", swagger_ui, include_in_schema=False)
    # Compatibility for clients which previously guessed /api/openapi.json.
    async def schema_alias(request: Request):
        return JSONResponse(app.openapi())
    app.add_route("/api/openapi.json", schema_alias, include_in_schema=False)


def setup_external_api(app, settings: Settings | None = None) -> None:
    """Single wiring entry point for app.main (and the test harnesses)."""
    settings = settings or get_settings()
    app.include_router(router)
    app.include_router(ping_router)
    app.middleware("http")(_open_rate_headers)
    app.middleware("http")(_open_access_log)
    _install_error_envelope(app)
    _install_schema_trim(app)
    _install_docs(app, settings)
