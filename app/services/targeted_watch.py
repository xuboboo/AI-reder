"""定向监控版块的共享逻辑：名单导入匹配、绑定管理、未匹配重算。

独立于 watch_rules（通知订阅）与 watched_items（快轮转）：这里是纯"名单"
语义——把运营关心的软件名钉在商店目录条目上，供开放 API /open/targeted/*
按名单吐版本更新。匹配复用 watchlist.match_names 的精确优先阶梯
（运营别名表 → 精确归一 → 保守模糊 ≥97 且长度 ±4，防误粘 guard），
匹配不到的名称原样返回给运营处置（补 data/watch_aliases.txt 或改名重导）。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import StoreListing, TargetedWatchEntry, TargetedWatchMatch
from app.services.watchlist import (
    ListingHit,
    MatchResult,
    _canonicalize,
    match_names,
)
from app.source_registry import ACTIVE_SOURCE_KEYS


@dataclass
class TargetedImportReport:
    imported: int = 0
    merged: int = 0
    matched_names: int = 0
    bindings: int = 0
    unmatched: list[dict[str, str]] = field(default_factory=list)


async def _load_listing_hits(session: AsyncSession) -> list[ListingHit]:
    rows = (
        await session.scalars(
            select(StoreListing).where(
                StoreListing.is_active.is_(True),
                StoreListing.source.in_(ACTIVE_SOURCE_KEYS),
            )
        )
    ).all()
    return [
        ListingHit(
            source=row.source,
            store_item_id=row.store_item_id,
            listing_id=row.id,
            name=row.name,
            is_active=row.is_active,
            has_detail_url=bool(row.detail_url),
        )
        for row in rows
    ]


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
    matches, unmatched = match_names(cleaned, hits, aliases=aliases)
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
    session: AsyncSession, workspace_id: str
) -> list[dict[str, str]]:
    """对当前名单全量重跑匹配：先把新入库软件补配到既有条目（副作用为
    追加缺失绑定），再返回此刻仍零绑定的条目（含原因）。实时重算保证
    面板/开放 API 永远反映最新目录。"""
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
    hits = await _load_listing_hits(session)
    matches, _ = match_names(names, hits)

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
    if dirty:
        await session.commit()
    return [
        {"name": entry.name, "reason": classify_unmatched(entry.name)}
        for entry in entries
        if entry.id not in has_match_ids
    ]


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
    收录的软件要等导入/管理端重算时才补配绑定，之后该计数自然下降。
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
