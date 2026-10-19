"""Public read-only data API (`/api/v1/open/*`).

External-facing catalog queries for consumers such as download sites and
internal dashboards-of-record. Contract properties that intentionally differ
from the internal UI API:

- Authentication is API-key only (``X-API-Key`` or ``Authorization: Bearer
  psr_...``); session cookies are not honored. Keys need the
  ``catalog:read`` scope (``full`` keys are honored as a superset) and are
  rate limited per key by :mod:`app.security`.
- Every list response carries a ``{total, limit, offset, items}`` envelope.
- 404/400 errors return ``{"detail": {"code", "message"}}`` so callers can
  branch on machine-readable codes.

Data is the global store catalog (active sources, active listings only);
per-workspace data (monitor library, notifications) is never exposed here.
"""
from __future__ import annotations

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import Settings, get_settings
from app.db import get_session
from app.models import (
    ApiKey,
    DiscoveryEvent,
    EventType,
    SourceState,
    SoftwareEntity,
    StoreListing,
    VerificationStatus,
)
from app.schemas import (
    OpenEventOut,
    OpenListingDetailOut,
    OpenListingOut,
    OpenMetaOut,
    OpenPage,
    OpenSoftwareOut,
    OpenSourceOut,
)
from app.security import get_open_api_key
from app.services.normalization import like_escape
from app.source_registry import ACTIVE_SOURCES, ACTIVE_SOURCE_KEYS

router = APIRouter(prefix="/api/v1/open", tags=["open-data"])

_PAGE_SESSION = Annotated[AsyncSession, Depends(get_session)]
_KEY = Annotated[ApiKey, Depends(get_open_api_key)]
_SETTINGS = Annotated[Settings, Depends(get_settings)]


class OpenListingPage(OpenPage):
    items: list[OpenListingOut]


class OpenEventPage(OpenPage):
    items: list[OpenEventOut]


class OpenSoftwarePage(OpenPage):
    items: list[OpenSoftwareOut]


def _error(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"code": code, "message": message})


def _page(items: list, total: int, limit: int, offset: int) -> dict:
    return {"total": total, "limit": limit, "offset": offset, "items": items}


def _check_source(source: str | None) -> str | None:
    if source and source not in ACTIVE_SOURCE_KEYS:
        raise _error(400, "unknown_source", f"未知来源：{source}，可用值见 /sources")
    return source


async def _visible_listing(session: AsyncSession, listing_id: str) -> StoreListing:
    row = await session.get(StoreListing, listing_id)
    if row is None or not row.is_active or row.source not in ACTIVE_SOURCE_KEYS:
        raise _error(404, "listing_not_found", "条目不存在或已下架")
    return row


@router.get("/meta", response_model=OpenMetaOut, summary="开放 API 元信息")
async def open_meta(_key: _KEY, settings: _SETTINGS) -> OpenMetaOut:
    """Machine-readable entry point: version, auth header and the quota."""
    return OpenMetaOut(
        app_name=settings.app_name,
        app_version=settings.app_version,
        auth="X-API-Key 或 Authorization: Bearer <psr_ 开头的 API Key>",
        rate_limit_per_hour=settings.open_api_rate_limit_per_hour,
        endpoints=[
            "/api/v1/open/meta",
            "/api/v1/open/sources",
            "/api/v1/open/listings",
            "/api/v1/open/listings/{listing_id}",
            "/api/v1/open/listings/{listing_id}/events",
            "/api/v1/open/events",
            "/api/v1/open/software",
        ],
    )


@router.get("/sources", response_model=list[OpenSourceOut], summary="活跃来源与健康状态")
async def open_sources(_key: _KEY, session: _PAGE_SESSION) -> list[OpenSourceOut]:
    states = {
        row.source: row
        for row in (
            await session.scalars(select(SourceState).where(SourceState.source.in_(ACTIVE_SOURCE_KEYS)))
        ).all()
    }
    result: list[OpenSourceOut] = []
    for definition in ACTIVE_SOURCES:
        state = states.get(definition.key)
        result.append(
            OpenSourceOut(
                source=definition.key,
                name=definition.name,
                short_name=definition.short_name,
                health_status=state.health_status if state else None,
                last_success_at=state.last_success_at if state else None,
                consecutive_failures=state.consecutive_failures if state else 0,
            )
        )
    return result


@router.get("/listings", response_model=OpenListingPage, summary="目录条目列表")
async def open_listings(
    _key: _KEY,
    session: _PAGE_SESSION,
    q: Annotated[str | None, Query(max_length=200, description="按名称模糊匹配")] = None,
    source: str | None = None,
    category: str | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict:
    _check_source(source)
    conditions = [
        StoreListing.is_active.is_(True),
        StoreListing.source.in_(ACTIVE_SOURCE_KEYS),
    ]
    if source:
        conditions.append(StoreListing.source == source)
    if category:
        conditions.append(StoreListing.category == category.strip())
    if q:
        conditions.append(StoreListing.name.ilike(f"%{like_escape(q.strip())}%", escape="\\"))
    total = await session.scalar(select(func.count()).select_from(StoreListing).where(*conditions))
    rows = (
        await session.scalars(
            select(StoreListing)
            .where(*conditions)
            .order_by(desc(StoreListing.last_seen_at))
            .limit(limit)
            .offset(offset)
        )
    ).all()
    return _page([OpenListingOut.model_validate(row) for row in rows], int(total or 0), limit, offset)


@router.get("/listings/{listing_id}", response_model=OpenListingDetailOut, summary="目录条目详情")
async def open_listing_detail(listing_id: str, _key: _KEY, session: _PAGE_SESSION) -> OpenListingDetailOut:
    row = await _visible_listing(session, listing_id)
    return OpenListingDetailOut.model_validate(row)


@router.get("/listings/{listing_id}/events", response_model=OpenEventPage, summary="单条目事件历史")
async def open_listing_events(
    listing_id: str,
    _key: _KEY,
    session: _PAGE_SESSION,
    event_type: EventType | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict:
    listing = await _visible_listing(session, listing_id)
    conditions = [DiscoveryEvent.listing_id == listing_id]
    if event_type:
        conditions.append(DiscoveryEvent.event_type == event_type)
    total = await session.scalar(select(func.count()).select_from(DiscoveryEvent).where(*conditions))
    rows = (
        await session.scalars(
            select(DiscoveryEvent)
            .where(*conditions)
            .order_by(desc(DiscoveryEvent.created_at))
            .limit(limit)
            .offset(offset)
        )
    ).all()
    summary = OpenListingOut.model_validate(listing)
    items = [
        OpenEventOut(
            id=row.id,
            event_type=row.event_type,
            old_version=row.old_version,
            new_version=row.new_version,
            changed_fields=row.changed_fields or [],
            created_at=row.created_at,
            listing=summary,
        )
        for row in rows
    ]
    return _page(items, int(total or 0), limit, offset)


@router.get("/events", response_model=OpenEventPage, summary="全局版本事件流")
async def open_events(
    _key: _KEY,
    session: _PAGE_SESSION,
    q: Annotated[str | None, Query(max_length=200, description="按条目名称模糊匹配")] = None,
    source: str | None = None,
    event_type: EventType | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict:
    """Discovery timeline for the shared catalog (store events only).

    Per-workspace monitor-library events are private to the internal API and
    never appear here.
    """
    _check_source(source)
    conditions = [
        StoreListing.is_active.is_(True),
        StoreListing.source.in_(ACTIVE_SOURCE_KEYS),
    ]
    if source:
        conditions.append(StoreListing.source == source)
    if event_type:
        conditions.append(DiscoveryEvent.event_type == event_type)
    if q:
        conditions.append(StoreListing.name.ilike(f"%{like_escape(q.strip())}%", escape="\\"))
    if since:
        conditions.append(DiscoveryEvent.created_at >= since)
    if until:
        conditions.append(DiscoveryEvent.created_at < until)
    count_stmt = (
        select(func.count()).select_from(DiscoveryEvent).join(DiscoveryEvent.listing).where(*conditions)
    )
    total = await session.scalar(count_stmt)
    rows = (
        await session.scalars(
            select(DiscoveryEvent)
            .options(selectinload(DiscoveryEvent.listing))
            .join(DiscoveryEvent.listing)
            .where(*conditions)
            .order_by(desc(DiscoveryEvent.created_at))
            .limit(limit)
            .offset(offset)
        )
    ).all()
    items = [
        OpenEventOut(
            id=row.id,
            event_type=row.event_type,
            old_version=row.old_version,
            new_version=row.new_version,
            changed_fields=row.changed_fields or [],
            created_at=row.created_at,
            listing=OpenListingOut.model_validate(row.listing),
        )
        for row in rows
    ]
    return _page(items, int(total or 0), limit, offset)


@router.get("/software", response_model=OpenSoftwarePage, summary="归一软件实体列表")
async def open_software(
    _key: _KEY,
    session: _PAGE_SESSION,
    q: Annotated[str | None, Query(max_length=200, description="按归一名称模糊匹配")] = None,
    verification_status: VerificationStatus | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict:
    conditions = []
    if q:
        conditions.append(SoftwareEntity.canonical_name.ilike(f"%{like_escape(q.strip())}%", escape="\\"))
    if verification_status:
        conditions.append(SoftwareEntity.verification_status == verification_status)
    listing_count = (
        select(func.count())
        .select_from(StoreListing)
        .where(StoreListing.software_id == SoftwareEntity.id, StoreListing.is_active.is_(True))
        .correlate(SoftwareEntity)
        .scalar_subquery()
    )
    total = await session.scalar(select(func.count()).select_from(SoftwareEntity).where(*conditions))
    rows = (
        await session.execute(
            select(SoftwareEntity, listing_count.label("listing_count"))
            .where(*conditions)
            .order_by(desc(SoftwareEntity.last_seen_at))
            .limit(limit)
            .offset(offset)
        )
    ).all()
    items = [
        OpenSoftwareOut(
            id=row.id,
            canonical_name=row.canonical_name,
            publisher=row.publisher,
            verification_status=row.verification_status,
            confidence=row.confidence,
            first_seen_at=row.first_seen_at,
            last_seen_at=row.last_seen_at,
            listing_count=int(count or 0),
        )
        for row, count in rows
    ]
    return _page(items, int(total or 0), limit, offset)
