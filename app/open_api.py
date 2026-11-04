"""Public read-only data API (`/api/v1/open/*`).

External-facing catalog queries for consumers such as download sites and
internal dashboards-of-record. Contract properties that intentionally differ
from the internal UI API:

- Authentication is API-key only (``X-API-Key`` or ``Authorization: Bearer
  psr_...``); session cookies are not honored. Keys need the
  ``catalog:read`` scope (``catalog:webhook``/``full`` keys are honored as
  supersets) and are rate limited per key by :mod:`app.security`.
- Every list response carries the unified envelope (``generated_at``,
  ``total``/``limit``/``offset`` or cursor fields, ``items`` — see
  app/external_api.py).
- All errors return ``{"detail": {"code", "message"}}`` on the open surface
  (handlers installed by app/external_api.py).

Data is the global store catalog; list endpoints expose only active listings
while the event streams are the historical ledger (delisted entries stay
visible there, see open_events). Per-workspace data (monitor library,
notifications) is never exposed here.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db import get_session
from app.external_api import (
    EventTypesQuery,
    etag_matches,
    event_stream_page,
    not_modified,
    offset_page,
    selected_event_types,
)
from app.models import (
    ApiKey,
    DiscoveryEvent,
    EventType,
    SourceState,
    SoftwareEntity,
    StoreListing,
    TargetedWatchEntry,
    TargetedWatchMatch,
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
    OpenTargetedMatchOut,
    OpenTargetedSoftwareOut,
    OpenTargetedSoftwarePage,
    OpenTargetedSummaryOut,
)
from app.security import get_open_api_key
from app.services import targeted_watch
from app.services.normalization import like_escape
from app.source_registry import ACTIVE_SOURCES, ACTIVE_SOURCE_KEYS
from app.timeutil import ensure_utc, utcnow

router = APIRouter(prefix="/api/v1/open", tags=["open-data"])

# 全站事件流只覆盖三个 PC 商店；应用宝是运营者人工导入的移动应用数据，
# 字段口径与 PC 目录不同，统一走独立接口 /api/v1/open/yingyongbao，
# 避免两套数据混在同一条事件流里（2026-11-02 按运营方要求拆开）。
CATALOG_EVENT_SOURCE_KEYS = tuple(
    source for source in ACTIVE_SOURCE_KEYS if source != "yingyongbao"
)

_PAGE_SESSION = Annotated[AsyncSession, Depends(get_session)]
_KEY = Annotated[ApiKey, Depends(get_open_api_key)]
_SETTINGS = Annotated[Settings, Depends(get_settings)]
_ENTRY_IDS = Annotated[list[UUID] | None, Query(max_length=100, description="重复传入 entry_ids，最多 100 个名单 UUID；省略则查询全部；不属于当前工作区的 ID 不返回")]


class OpenListingPage(OpenPage):
    items: list[OpenListingOut]


class OpenEventPage(OpenPage):
    items: list[OpenEventOut]


class OpenSoftwarePage(OpenPage):
    items: list[OpenSoftwareOut]


def _error(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"code": code, "message": message})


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
            "/api/v1/open/capabilities",
            "/api/v1/ping",
            "/api/v1/open/meta",
            "/api/v1/open/yingyongbao",
            "/api/v1/open/yingyongbao/discoveries",
            "/api/v1/open/sources",
            "/api/v1/open/listings",
            "/api/v1/open/listings/{listing_id}",
            "/api/v1/open/listings/{listing_id}/events",
            "/api/v1/open/events",
            "/api/v1/open/software",
            "/api/v1/open/software/{software_id}",
            "/api/v1/open/software/{software_id}/events",
            "/api/v1/open/targeted/software",
            "/api/v1/open/targeted/updates",
            "/api/v1/open/targeted/summary",
            "/api/v1/open/evidence/{evidence_id}",
            "/api/v1/open/evidence/{evidence_id}/content",
            "/api/v1/open/subscriptions",
            "/api/v1/open/subscriptions/{subscription_id}",
            "/api/v1/open/subscriptions/{subscription_id}/test",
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
    publisher: str | None = None,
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
    if publisher:
        conditions.append(StoreListing.publisher_claimed == publisher.strip())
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
    return offset_page([OpenListingOut.model_validate(row) for row in rows], int(total or 0), limit, offset)


@router.get("/listings/{listing_id}", response_model=OpenListingDetailOut, summary="目录条目详情")
async def open_listing_detail(
    listing_id: str, request: Request, response: Response, _key: _KEY, session: _PAGE_SESSION
) -> Response:
    row = await _visible_listing(session, listing_id)
    etag = row.content_fingerprint
    response.headers["ETag"] = f'"{etag}"'
    if etag_matches(request, etag):
        return not_modified(etag)
    return OpenListingDetailOut.model_validate(row)


@router.get("/listings/{listing_id}/events", response_model=OpenEventPage, summary="单条目事件历史")
async def open_listing_events(
    listing_id: str,
    _key: _KEY,
    session: _PAGE_SESSION,
    event_type: EventType | None = None,
    event_types: EventTypesQuery = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    cursor: str | None = None,
) -> dict:
    listing = await _visible_listing(session, listing_id)
    conditions = [DiscoveryEvent.listing_id == listing.id]
    kinds = selected_event_types(event_type, event_types)
    if kinds:
        conditions.append(DiscoveryEvent.event_type.in_(kinds))
    return await event_stream_page(session, conditions, limit=limit, offset=offset, cursor=cursor)


@router.get("/events", response_model=OpenEventPage, summary="全局版本事件流")
@router.get(
    "/events/targeted/updates",
    include_in_schema=False,
    summary="（兼容别名）第三方工作台会把该后缀拼进路径，行为与 /events 完全一致",
)
async def open_events(
    _key: _KEY,
    session: _PAGE_SESSION,
    q: Annotated[str | None, Query(max_length=200, description="按条目名称模糊匹配")] = None,
    source: str | None = None,
    event_type: EventType | None = None,
    event_types: EventTypesQuery = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    cursor: str | None = None,
) -> dict:
    """Discovery timeline for the shared PC catalog (three store sources only).

    The stream is a historical ledger: events on delisted (is_active=false)
    listings stay visible — the ``store_disappeared`` tombstones are exactly
    how consumers learn an item ended — so only ``source in
    CATALOG_EVENT_SOURCE_KEYS`` applies here. Yingyongbao (operator-imported
    mobile data) is deliberately excluded; use /api/v1/open/yingyongbao for
    it. The listing/detail endpoints are the ones restricted to active
    entries. Per-workspace monitor-library events are private to the internal
    API and never appear here.
    """
    _check_source(source)
    if source == "yingyongbao":
        raise _error(
            400,
            "source_not_in_catalog_stream",
            "应用宝数据不在全站事件流中，请使用 /api/v1/open/yingyongbao 接口",
        )
    conditions = [StoreListing.source.in_(CATALOG_EVENT_SOURCE_KEYS)]
    if source:
        conditions.append(StoreListing.source == source)
    kinds = selected_event_types(event_type, event_types)
    if kinds:
        conditions.append(DiscoveryEvent.event_type.in_(kinds))
    if q:
        conditions.append(StoreListing.name.ilike(f"%{like_escape(q.strip())}%", escape="\\"))
    if since:
        # API 契约全为 UTC-Z：naive 输入按 UTC 解释，而非数据库会话时区
        # （correctness-3：Asia/Shanghai 部署下 naive 会静默偏移 8 小时）。
        conditions.append(DiscoveryEvent.created_at >= ensure_utc(since))
    if until:
        conditions.append(DiscoveryEvent.created_at < ensure_utc(until))
    return await event_stream_page(session, conditions, limit=limit, offset=offset, cursor=cursor)


# ---------------------------------------------------------------------------
# Targeted watch (定向监控版块): the operator-curated name list pinned to
# catalog listings, exposed as a first-class open surface so consumers can
# pull version updates for exactly this list.
# ---------------------------------------------------------------------------

_TARGETED_UPDATE_TYPES = [EventType.STORE_VERSION_CHANGED, EventType.STORE_DISAPPEARED]


async def _targeted_entry_page(
    session: AsyncSession, workspace_id: str, *, q: str | None, limit: int, offset: int,
    entry_ids: list[UUID] | None = None,
) -> tuple[int, list[TargetedWatchEntry]]:
    conditions = [TargetedWatchEntry.workspace_id == workspace_id]
    if entry_ids is not None:
        conditions.append(TargetedWatchEntry.id.in_([str(value) for value in entry_ids]))
    if q:
        needle = f"%{like_escape(q.strip())}%"
        conditions.append(
            TargetedWatchEntry.canonical_name.ilike(needle, escape="\\")
            | TargetedWatchEntry.name.ilike(needle, escape="\\")
        )
    total = int(
        await session.scalar(
            select(func.count())
            .select_from(TargetedWatchEntry)
            .where(*conditions, TargetedWatchEntry.is_active.is_(True))
        )
        or 0
    )
    rows = (
        await session.scalars(
            select(TargetedWatchEntry)
            .where(*conditions, TargetedWatchEntry.is_active.is_(True))
            .order_by(TargetedWatchEntry.created_at.asc(), TargetedWatchEntry.id.asc())
            .limit(limit)
            .offset(offset)
        )
    ).all()
    return total, list(rows)


@router.get("/targeted/software", response_model=OpenTargetedSoftwarePage, summary="定向监控名单与当前版本")
async def open_targeted_software(
    _key: _KEY,
    session: _PAGE_SESSION,
    entry_ids: _ENTRY_IDS = None,
    q: Annotated[str | None, Query(max_length=200, description="按名单名称过滤")] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict:
    """定向库条目 + 每个绑定的实时当前版本（store_listings.version_claimed）。"""
    total, entries = await _targeted_entry_page(
        session, _key.workspace_id, q=q, limit=limit, offset=offset, entry_ids=entry_ids
    )
    if not entries:
        return offset_page([], total, limit, offset)
    entry_ids = [entry.id for entry in entries]
    match_rows = (
        await session.execute(
            select(TargetedWatchMatch, StoreListing)
            .join(StoreListing, TargetedWatchMatch.listing_id == StoreListing.id)
            .where(TargetedWatchMatch.entry_id.in_(entry_ids))
            .order_by(TargetedWatchMatch.source.asc(), TargetedWatchMatch.listing_name.asc())
        )
    ).all()
    listing_ids = [listing.id for _, listing in match_rows]
    last_update: dict[str, object] = {}
    if listing_ids:
        # "最近更新"只统计更新语义事件（版本变化/疑似下架）——新收录不算更新。
        update_rows = (
            await session.execute(
                select(DiscoveryEvent.listing_id, func.max(DiscoveryEvent.created_at))
                .where(
                    DiscoveryEvent.listing_id.in_(listing_ids),
                    DiscoveryEvent.event_type.in_(
                        [EventType.STORE_VERSION_CHANGED, EventType.STORE_DISAPPEARED]
                    ),
                )
                .group_by(DiscoveryEvent.listing_id)
            )
        ).all()
        last_update = {lid: ts for lid, ts in update_rows}

    matches_by_entry: dict[str, list[OpenTargetedMatchOut]] = {entry.id: [] for entry in entries}
    entry_last: dict[str, object] = {entry.id: None for entry in entries}
    for match, listing in match_rows:
        matches_by_entry[match.entry_id].append(
            OpenTargetedMatchOut(
                source=match.source,
                listing_id=listing.id,
                software_id=listing.software_id,
                store_item_id=match.store_item_id,
                name=listing.name,
                version_claimed=listing.version_claimed,
                is_active=listing.is_active,
                detail_url=listing.detail_url,
                match_type=match.match_type,
                detail_verified_at=listing.detail_verified_at,
            )
        )
        # 混合绑定下部分 listing 可能没有任何事件（ts=None）——直接 max(datetime, None)
        # 会 TypeError（生产实测 500），必须跳过 None 再比较。
        ts = last_update.get(listing.id)
        if ts is not None:
            current = entry_last[match.entry_id]
            entry_last[match.entry_id] = ts if current is None else max(current, ts)
    items = [
        OpenTargetedSoftwareOut(
            id=entry.id,
            name=entry.name,
            aliases=entry.aliases_json or [],
            created_at=entry.created_at,
            is_active=entry.is_active,
            matches=matches_by_entry[entry.id],
            last_update_at=entry_last[entry.id],
        )
        for entry in entries
    ]
    return offset_page(items, total, limit, offset)


@router.get("/targeted/updates", response_model=OpenEventPage, summary="定向库版本更新事件流")
async def open_targeted_updates(
    _key: _KEY,
    session: _PAGE_SESSION,
    entry_ids: _ENTRY_IDS = None,
    event_type: EventType | None = None,
    event_types: EventTypesQuery = None,
    source: str | None = None,
    q: Annotated[str | None, Query(max_length=200, description="按条目名称模糊匹配")] = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    cursor: str | None = None,
) -> dict:
    """定向名单绑定条目的更新事件。缺省 event_type 时返回版本变化 + 疑似
    下架（"更新"语义）；显式传 event_type 则精确过滤。since/until 按 UTC
    解释，支持 offset 与 cursor 两种翻页。"""
    _check_source(source)
    listing_ids = select(TargetedWatchMatch.listing_id).join(
        TargetedWatchEntry, TargetedWatchEntry.id == TargetedWatchMatch.entry_id
    ).where(TargetedWatchEntry.workspace_id == _key.workspace_id, TargetedWatchEntry.is_active.is_(True))
    if entry_ids is not None:
        listing_ids = listing_ids.where(TargetedWatchEntry.id.in_([str(value) for value in entry_ids]))
    conditions = [
        StoreListing.source.in_(ACTIVE_SOURCE_KEYS),
        DiscoveryEvent.listing_id.in_(listing_ids),
    ]
    kinds = selected_event_types(event_type, event_types, _TARGETED_UPDATE_TYPES)
    if kinds:
        conditions.append(DiscoveryEvent.event_type.in_(kinds))
    if source:
        conditions.append(StoreListing.source == source)
    if q:
        conditions.append(StoreListing.name.ilike(f"%{like_escape(q.strip())}%", escape="\\"))
    if since:
        conditions.append(DiscoveryEvent.created_at >= ensure_utc(since))
    if until:
        conditions.append(DiscoveryEvent.created_at < ensure_utc(until))
    return await event_stream_page(session, conditions, limit=limit, offset=offset, cursor=cursor)


@router.get("/targeted/summary", response_model=OpenTargetedSummaryOut, summary="定向库概览")
async def open_targeted_summary(_key: _KEY, session: _PAGE_SESSION) -> OpenTargetedSummaryOut:
    """只读概览。unmatched_names 是当前零绑定条目数（SQL 计数，不做匹配
    重算——补配发生在名单导入与管理端重算，见 docs §5.18）。"""
    stats = await targeted_watch.count_stats(session, _key.workspace_id)
    unmatched_count = await targeted_watch.zero_binding_count(session, _key.workspace_id)
    listing_ids = await targeted_watch.matched_listing_ids(session, _key.workspace_id)
    now = utcnow()
    window_counts: dict[str, int] = {"24h": 0, "7d": 0}
    by_source: dict[str, int] = {}
    if listing_ids:
        update_types = [EventType.STORE_VERSION_CHANGED, EventType.STORE_DISAPPEARED]
        rows = (
            await session.execute(
                select(DiscoveryEvent, StoreListing.source)
                .join(StoreListing, DiscoveryEvent.listing_id == StoreListing.id)
                .where(
                    DiscoveryEvent.listing_id.in_(listing_ids),
                    DiscoveryEvent.event_type.in_(update_types),
                    DiscoveryEvent.created_at >= now - timedelta(days=7),
                )
            )
        ).all()
        for row, src in rows:
            window_counts["7d"] += 1
            if ensure_utc(row.created_at) >= now - timedelta(hours=24):
                window_counts["24h"] += 1
                by_source[src] = by_source.get(src, 0) + 1
    return OpenTargetedSummaryOut(
        entries=stats["entries"],
        active_entries=stats["active_entries"],
        matched_listings=stats["matched_listings"],
        unmatched_names=unmatched_count,
        updates_24h=window_counts["24h"],
        updates_7d=window_counts["7d"],
        updates_24h_by_source=by_source,
    )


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
    return offset_page(items, int(total or 0), limit, offset)
