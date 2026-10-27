"""定向监控版块的共享逻辑：名单导入匹配、绑定管理、未匹配重算。

独立于 watch_rules（通知订阅）维护运营名单；活跃绑定与 watched_items
共同进入快速复查，繁忙来源的全量采集也优先核验到期的定向条目。
面板和开放 API /open/targeted/* 按名单展示版本更新。匹配复用 watchlist.match_names 的精确优先阶梯
（运营别名表 → 精确归一 → 保守模糊 ≥97 且长度 ±4，防误粘 guard），
匹配不到的名称原样返回给运营处置（补 data/watch_aliases.txt 或改名重导）。
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import DiscoveryEvent, EventType, StoreListing, TargetedWatchEntry, TargetedWatchMatch
from app.timeutil import ensure_utc, utcnow
from app.services.watchlist import (
    ListingHit,
    ListingIndex,
    MatchResult,
    _canonicalize,
    match_names,
)
from app.source_registry import ACTIVE_SOURCE_KEYS
from app.config import get_settings


def verification_status(checked_at, *, now, interval_minutes: int) -> str:
    checked = ensure_utc(checked_at)
    if checked is None or checked.year <= 2000:
        return "unverified"
    return "overdue" if checked < now - timedelta(minutes=max(1, interval_minutes)) else "fresh"


async def verification_health(session: AsyncSession, workspace_id: str) -> dict:
    """Measure actual detail coverage, independently of page/filter and service heartbeats."""
    from app.models import SourceState

    now = utcnow()
    interval = get_settings().watch_recheck_minutes
    rows = (await session.execute(select(StoreListing.source, StoreListing.detail_verified_at, StoreListing.detail_url).where(
        StoreListing.id.in_(listing_ids_query(workspace_id)),
        StoreListing.is_active.is_(True), StoreListing.source.in_(ACTIVE_SOURCE_KEYS),
    ))).all()
    states = {state.source: state for state in (await session.scalars(
        select(SourceState).where(SourceState.source.in_({row.source for row in rows}))
    )).all()}
    sources = {}
    for source, checked, detail_url in rows:
        if source not in sources:
            state = states.get(source)
            sources[source] = {
                "source": source, "total": 0, "fresh": 0, "overdue": 0, "unverified": 0, "missing_detail_links": 0,
                "health_status": state.health_status.value if state else "unknown",
                "cooldown_until": ensure_utc(state.cooldown_until) if state else None,
            }
        sources[source]["total"] += 1
        sources[source]["missing_detail_links"] += int(not detail_url or not detail_url.strip())
        sources[source][verification_status(checked, now=now, interval_minutes=interval)] += 1
    return {
        "checked_at": now, "interval_minutes": interval, "watch_enabled": interval > 0,
        **{key: sum(row[key] for row in sources.values()) for key in ("total", "fresh", "overdue", "unverified", "missing_detail_links")},
        "sources": list(sorted(sources.values(), key=lambda row: row["source"])),
    }


@dataclass
class TargetedImportReport:
    imported: int = 0
    merged: int = 0
    matched_names: int = 0
    bindings: int = 0
    unmatched: list[dict[str, str]] = field(default_factory=list)


async def _load_listing_hits(session: AsyncSession) -> ListingIndex:
    from app.services.watchlist import _load_aliases
    protected = {pair for pairs in _load_aliases().values() for pair in pairs}
    index = ListingIndex()
    statement = select(StoreListing.source, StoreListing.store_item_id, StoreListing.id,
                       StoreListing.name, StoreListing.is_active, StoreListing.detail_url,
                       StoreListing.raw_metadata["tencent_dead_detail"].as_string().label("dead_detail")).where(
        StoreListing.is_active.is_(True), StoreListing.source.in_(ACTIVE_SOURCE_KEYS),
    ).execution_options(yield_per=1000)
    rows = await session.stream(statement)
    try:
        async for row in rows:
            if not row.detail_url and row.dead_detail and (row.source, row.store_item_id) not in protected:
                continue  # Confirmed dead shells must not be auto-bound again.
            index.add(ListingHit(source=row.source, store_item_id=row.store_item_id,
                                 listing_id=row.id, name=row.name, is_active=row.is_active,
                                 has_detail_url=bool(row.detail_url)))
    finally:
        await rows.close()
    return index


async def prune_unverifiable_auto_bindings(session: AsyncSession, workspace_id: str) -> int:
    """Remove only redundant dead automatic bindings; retain catalog and audit.

    No inferred replacement is created. A fresh, exact, same-source/name binding
    must already exist on the SAME entry. Manual and operator alias bindings win.
    """
    from app.models import AuditLog, SourceExclusion
    from app.services.watchlist import _load_aliases

    protected = {pair for pairs in _load_aliases().values() for pair in pairs}
    rows = (await session.execute(
        select(TargetedWatchMatch, StoreListing)
        .join(StoreListing, StoreListing.id == TargetedWatchMatch.listing_id)
        .join(TargetedWatchEntry, TargetedWatchEntry.id == TargetedWatchMatch.entry_id)
        .where(TargetedWatchEntry.workspace_id == workspace_id, TargetedWatchEntry.is_active.is_(True))
    )).all()
    cutoff = utcnow() - timedelta(minutes=max(1, get_settings().watch_recheck_minutes))
    excluded = set((await session.execute(select(SourceExclusion.source, SourceExclusion.store_item_id))).all())
    live = {}
    for binding, row in rows:
        if (binding.match_type == "exact" and row.is_active and row.detail_url
                and row.detail_verified_at and ensure_utc(row.detail_verified_at) >= cutoff
                and (row.source, row.store_item_id) not in excluded):
            key = (binding.entry_id, row.source, row.name.casefold(), row.publisher_claimed, row.os_claimed)
            live.setdefault(key, row.id)
    count = 0
    for binding, row in rows:
        if (binding.match_type != "exact" or row.detail_url
                or not (row.raw_metadata or {}).get("tencent_dead_detail")
                or (row.source, row.store_item_id) in protected):
            continue
        replacement = live.get((binding.entry_id, row.source, row.name.casefold(), row.publisher_claimed, row.os_claimed))
        if replacement is None:
            continue
        removed = await session.scalar(delete(TargetedWatchMatch).where(
            TargetedWatchMatch.id == binding.id, TargetedWatchMatch.match_type == "exact"
        ).returning(TargetedWatchMatch.id))
        if removed is None:
            continue  # A concurrent manual edit takes precedence over cleanup.
        session.add(AuditLog(workspace_id=workspace_id, action="targeted.dead_auto_binding_pruned",
                            resource_type="targeted_watch_match", resource_id=binding.id,
                            metadata_json={"entry_id": binding.entry_id, "removed_listing_id": row.id,
                                           "removed_store_item_id": row.store_item_id, "source": row.source,
                                           "existing_live_listing_id": replacement, "match_type": binding.match_type}))
        count += 1
    await session.flush()
    return count


async def import_targeted_names(
    session: AsyncSession,
    workspace_id: str,
    names: list[str],
    *,
    aliases: dict[str, list[tuple[str, str]]] | None = None,
) -> TargetedImportReport:
    """导入一批名称：归一去重合并为条目、绑定目录匹配、返回报告。

    每个唯一的归一形都会成为条目——匹配不到的名称也落库（零绑定），
    这样"未匹配名单"可被面板/开放 API 持续看见，商店后续收录后重算
    即可自动补配。幂等：同 canonical 重复导入只补别名/补缺失绑定。
    """
    cleaned = [raw.strip() for raw in names if raw and raw.strip()]
    hits = await _load_listing_hits(session)
    matches, unmatched = await asyncio.to_thread(match_names, cleaned, hits, aliases=aliases)
    unmatched_names = [u["name"].strip() for u in unmatched]

    existing_entries = {
        entry.canonical_name: entry
        for entry in (
            await session.scalars(
                select(TargetedWatchEntry).where(TargetedWatchEntry.workspace_id == workspace_id)
            )
        ).all()
    }
    entry_ids = [entry.id for entry in existing_entries.values()]
    existing_bindings: set[tuple[str, str]] = set()
    if entry_ids:
        for m in (
            await session.scalars(
                select(TargetedWatchMatch).where(TargetedWatchMatch.entry_id.in_(entry_ids))
            )
        ).all():
            existing_bindings.add((m.entry_id, m.listing_id))

    report = TargetedImportReport(unmatched=unmatched)
    # 未匹配名称也建条目（零绑定）：名单完整性优先，绑定可以后补。
    pending: list[tuple[str, MatchResult | None]] = [
        (m.name, m) for m in matches
    ] + [(name, None) for name in unmatched_names]

    for name, m in pending:
        canonical = _canonicalize(name)
        entry = existing_entries.get(canonical)
        if entry is None:
            entry = TargetedWatchEntry(
                workspace_id=workspace_id,
                name=name,
                canonical_name=canonical,
                aliases_json=[],
                is_active=True,
            )
            session.add(entry)
            await session.flush()
            existing_entries[canonical] = entry
            report.imported += 1
        elif name != entry.name and name not in (entry.aliases_json or []):
            entry.aliases_json = [*(entry.aliases_json or []), name]
            report.merged += 1
        if m is None:
            continue
        report.matched_names += 1
        for h in m.hits:
            if (entry.id, h.listing_id) in existing_bindings:
                continue
            session.add(
                TargetedWatchMatch(
                    entry_id=entry.id,
                    listing_id=h.listing_id,
                    source=h.source,
                    store_item_id=h.store_item_id,
                    listing_name=h.name,
                    match_type="fuzzy" if m.fuzzy_used else "exact",
                )
            )
            existing_bindings.add((entry.id, h.listing_id))
            report.bindings += 1
    await session.commit()
    return report


async def recompute_unmatched(
    session: AsyncSession, workspace_id: str, *, listing_index: ListingIndex | None = None
) -> list[dict[str, str]]:
    """对当前名单全量重跑匹配：先把新入库软件补配到既有条目（副作用为
    追加缺失绑定），再返回此刻仍零绑定的条目（含原因）。仅供后台维护
    使用，页面 GET 通过 unmatched_names 读取，不在请求内重算。"""
    from app.services.watchlist import classify_unmatched

    entries = (
        await session.scalars(
            select(TargetedWatchEntry).where(
                TargetedWatchEntry.workspace_id == workspace_id,
                TargetedWatchEntry.is_active.is_(True),
            )
        )
    ).all()
    if not entries:
        return []
    names: list[str] = []
    for entry in entries:
        names.append(entry.name)
        names.extend(entry.aliases_json or [])
    hits = listing_index if listing_index is not None else await _load_listing_hits(session)
    matches, _ = await asyncio.to_thread(match_names, names, hits)

    by_canonical = {entry.canonical_name: entry for entry in entries}
    bindings = (
        await session.scalars(
            select(TargetedWatchMatch).where(
                TargetedWatchMatch.entry_id.in_([entry.id for entry in entries])
            )
        )
    ).all()
    existing_bindings: set[tuple[str, str]] = {(m.entry_id, m.listing_id) for m in bindings}
    has_match_ids = {entry_id for entry_id, _ in existing_bindings}
    dirty = False
    for m in matches:
        entry = by_canonical.get(_canonicalize(m.name))
        if entry is None or not m.hits:
            continue
        has_match_ids.add(entry.id)
        for h in m.hits:
            if (entry.id, h.listing_id) in existing_bindings:
                continue
            session.add(
                TargetedWatchMatch(
                    entry_id=entry.id,
                    listing_id=h.listing_id,
                    source=h.source,
                    store_item_id=h.store_item_id,
                    listing_name=h.name,
                    match_type="fuzzy" if m.fuzzy_used else "exact",
                )
            )
            existing_bindings.add((entry.id, h.listing_id))
            dirty = True
    pruned = await prune_unverifiable_auto_bindings(session, workspace_id)
    if dirty or pruned:
        await session.commit()
    return [
        {"name": entry.name, "reason": classify_unmatched(entry.name)}
        for entry in entries
        if entry.id not in has_match_ids
    ]


async def unmatched_names(session: AsyncSession, workspace_id: str) -> list[dict[str, str]]:
    """Read persisted bindings only: opening the dashboard never runs matching."""
    from app.services.watchlist import classify_unmatched
    bound = select(TargetedWatchMatch.id).where(TargetedWatchMatch.entry_id == TargetedWatchEntry.id).exists()
    names = (await session.scalars(
        select(TargetedWatchEntry.name).where(
            TargetedWatchEntry.workspace_id == workspace_id,
            TargetedWatchEntry.is_active.is_(True), ~bound,
        ).order_by(TargetedWatchEntry.created_at, TargetedWatchEntry.id)
    )).all()
    return [{"name": name, "reason": classify_unmatched(name)} for name in names]


def listing_ids_query(workspace_id: str):
    return select(TargetedWatchMatch.listing_id).join(
        TargetedWatchEntry, TargetedWatchEntry.id == TargetedWatchMatch.entry_id
    ).where(TargetedWatchEntry.workspace_id == workspace_id, TargetedWatchEntry.is_active.is_(True))


async def entry_page(session: AsyncSession, workspace_id: str, *, limit=50, offset=0, match_status="") -> dict:
    now = utcnow()
    interval = get_settings().watch_recheck_minutes
    bound = select(TargetedWatchMatch.id).where(TargetedWatchMatch.entry_id == TargetedWatchEntry.id).exists()
    conditions = [TargetedWatchEntry.workspace_id == workspace_id, TargetedWatchEntry.is_active.is_(True)]
    if match_status == "matched":
        conditions.append(bound)
    elif match_status == "unmatched":
        conditions.append(~bound)
    total = int(await session.scalar(select(func.count()).select_from(TargetedWatchEntry).where(*conditions)) or 0)
    entries = (await session.scalars(select(TargetedWatchEntry).where(*conditions)
               .order_by(TargetedWatchEntry.created_at, TargetedWatchEntry.id).limit(limit).offset(offset))).all()
    ids = [e.id for e in entries]
    matches = (await session.execute(
        select(TargetedWatchMatch, StoreListing).join(StoreListing, StoreListing.id == TargetedWatchMatch.listing_id)
        .where(TargetedWatchMatch.entry_id.in_(ids)).order_by(TargetedWatchMatch.source, TargetedWatchMatch.listing_name)
    )).all() if ids else []
    listing_ids = list({listing.id for _, listing in matches})
    latest = {}
    if listing_ids:
        ranked = select(
            DiscoveryEvent.listing_id, DiscoveryEvent.created_at, DiscoveryEvent.old_version, DiscoveryEvent.new_version,
            func.row_number().over(partition_by=DiscoveryEvent.listing_id,
                                   order_by=(DiscoveryEvent.created_at.desc(), DiscoveryEvent.id.desc())).label("rank"),
        ).where(DiscoveryEvent.listing_id.in_(listing_ids), DiscoveryEvent.event_type == EventType.STORE_VERSION_CHANGED).subquery()
        latest = {r.listing_id: r for r in (await session.execute(select(ranked).where(ranked.c.rank == 1))).all()}
    by_entry = {e.id: [] for e in entries}
    last_by_entry = {}
    for match, listing in matches:
        event = latest.get(listing.id)
        checked = ensure_utc(listing.detail_verified_at)
        by_entry[match.entry_id].append({
            "source": match.source, "store_item_id": match.store_item_id, "name": listing.name,
            "version_claimed": listing.version_claimed, "is_active": listing.is_active,
            "detail_url": listing.detail_url, "match_type": match.match_type,
            "last_update_at": event.created_at if event else None,
            "last_checked_at": checked if checked and checked.year > 2000 else None,
            "verification_status": verification_status(checked, now=now, interval_minutes=interval),
        })
        if event and (match.entry_id not in last_by_entry or ensure_utc(event.created_at) > ensure_utc(last_by_entry[match.entry_id][0].created_at)):
            last_by_entry[match.entry_id] = (event, match.source)
    items = []
    for entry in entries:
        last = last_by_entry.get(entry.id)
        items.append({
            "id": entry.id, "name": entry.name, "aliases": entry.aliases_json or [],
            "is_active": entry.is_active, "created_at": entry.created_at, "matches": by_entry[entry.id],
            "last_update_at": last[0].created_at if last else None,
            "last_old_version": last[0].old_version if last else None,
            "last_new_version": last[0].new_version if last else None,
            "last_update_source": last[1] if last else None,
        })
    return {"items": items, "total": total, "limit": limit, "offset": offset}


async def update_page(session: AsyncSession, workspace_id: str, *, limit=20, offset=0) -> dict:
    conditions = [DiscoveryEvent.listing_id.in_(listing_ids_query(workspace_id)),
                  DiscoveryEvent.event_type == EventType.STORE_VERSION_CHANGED,
                  StoreListing.source.in_(ACTIVE_SOURCE_KEYS)]
    total = int(await session.scalar(select(func.count()).select_from(DiscoveryEvent)
                .join(StoreListing, StoreListing.id == DiscoveryEvent.listing_id).where(*conditions)) or 0)
    rows = (await session.execute(select(
        DiscoveryEvent.id, DiscoveryEvent.old_version, DiscoveryEvent.new_version, DiscoveryEvent.created_at,
        StoreListing.name, StoreListing.source, StoreListing.detail_url,
    ).join(StoreListing, StoreListing.id == DiscoveryEvent.listing_id).where(*conditions)
        .order_by(DiscoveryEvent.created_at.desc(), DiscoveryEvent.id.desc()).limit(limit).offset(offset))).all()
    return {"items": [dict(r._mapping) for r in rows], "total": total, "limit": limit, "offset": offset}


async def dashboard(session: AsyncSession, workspace_id: str, *, limit=50, offset=0, match_status="", updates_offset=0) -> dict:
    page = await entry_page(session, workspace_id, limit=limit, offset=offset, match_status=match_status)
    unmatched = await unmatched_names(session, workspace_id)
    entries = int(await session.scalar(select(func.count()).select_from(TargetedWatchEntry).where(
        TargetedWatchEntry.workspace_id == workspace_id, TargetedWatchEntry.is_active.is_(True))) or 0)
    bindings = int(await session.scalar(select(func.count()).select_from(TargetedWatchMatch)
                    .join(TargetedWatchEntry, TargetedWatchEntry.id == TargetedWatchMatch.entry_id)
                    .where(TargetedWatchEntry.workspace_id == workspace_id, TargetedWatchEntry.is_active.is_(True))) or 0)
    updates_24h = int(await session.scalar(select(func.count()).select_from(DiscoveryEvent).where(
        DiscoveryEvent.listing_id.in_(listing_ids_query(workspace_id)),
        DiscoveryEvent.event_type == EventType.STORE_VERSION_CHANGED,
        DiscoveryEvent.created_at >= utcnow() - timedelta(hours=24))) or 0)
    return {**page, "unmatched": unmatched,
            "verification": await verification_health(session, workspace_id),
            "summary": {"entries": entries, "matched_entries": entries - len(unmatched),
                        "bindings": bindings, "unmatched_names": len(unmatched), "updates_24h": updates_24h},
            "updates": await update_page(session, workspace_id, offset=updates_offset)}


async def matched_listing_ids(session: AsyncSession, workspace_id: str) -> list[str]:
    """当前名单绑定的全部商店条目 ID（开放事件流的过滤集）。"""
    rows = (
        await session.scalars(
            select(TargetedWatchMatch.listing_id)
            .join(TargetedWatchEntry, TargetedWatchMatch.entry_id == TargetedWatchEntry.id)
            .where(
                TargetedWatchEntry.workspace_id == workspace_id,
                TargetedWatchEntry.is_active.is_(True),
            )
        )
    ).all()
    return list(rows)


async def zero_binding_count(session: AsyncSession, workspace_id: str) -> int:
    """当前仍无任何绑定的活跃条目数（纯 SQL，供开放 summary 只读调用）。

    注意与 recompute_unmatched 的区别：这里不做匹配重算、不写库——商店新
    收录的软件在导入或后台每小时补配后，该计数自然下降。
    """
    matched_ids = select(TargetedWatchMatch.entry_id).join(
        TargetedWatchEntry, TargetedWatchMatch.entry_id == TargetedWatchEntry.id
    ).where(TargetedWatchEntry.workspace_id == workspace_id)
    return int(
        await session.scalar(
            select(func.count())
            .select_from(TargetedWatchEntry)
            .where(
                TargetedWatchEntry.workspace_id == workspace_id,
                TargetedWatchEntry.is_active.is_(True),
                TargetedWatchEntry.id.not_in(matched_ids),
            )
        )
        or 0
    )


async def count_stats(session: AsyncSession, workspace_id: str) -> dict[str, int]:
    entries_total = int(
        await session.scalar(
            select(func.count())
            .select_from(TargetedWatchEntry)
            .where(TargetedWatchEntry.workspace_id == workspace_id)
        )
        or 0
    )
    entries_active = int(
        await session.scalar(
            select(func.count())
            .select_from(TargetedWatchEntry)
            .where(
                TargetedWatchEntry.workspace_id == workspace_id,
                TargetedWatchEntry.is_active.is_(True),
            )
        )
        or 0
    )
    bindings = int(
        await session.scalar(
            select(func.count())
            .select_from(TargetedWatchMatch)
            .join(TargetedWatchEntry, TargetedWatchMatch.entry_id == TargetedWatchEntry.id)
            .where(TargetedWatchEntry.workspace_id == workspace_id)
        )
        or 0
    )
    return {
        "entries": entries_total,
        "active_entries": entries_active,
        "matched_listings": bindings,
    }
