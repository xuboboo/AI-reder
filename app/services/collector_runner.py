from __future__ import annotations

import asyncio
import logging
import os
import random
import re
import socket
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from packaging.version import InvalidVersion, Version
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

import httpx

from app.collectors import COLLECTOR_TYPES
from app.collectors.base import CollectedItem, CollectorError, SourceHTTPError
from app.config import Settings, get_settings
from app.db import SessionLocal
from app.models import (
    CrawlRun,
    CrawlStatus,
    DiscoveryEvent,
    EventType,
    EvidenceSnapshot,
    NotificationOutbox,
    SourceExclusion,
    SourceState,
    SourceProbeType,
    StoreListing,
    VersionChangeCandidate,
    TencentVersionObservation,
    WatchedItem,
    TargetedWatchEntry,
    TargetedWatchMatch,
)
from app.algorithms.versions import (
    ComparableVersion,
    _truncation_equivalent,
    clean_version,
    version_is_newer,
    versions_equal,
)
from app.services.entity_resolution import resolve_or_create_software
from app.services.normalization import clean_text, has_cjk, normalize_name, stable_fingerprint, strip_display_brackets
from app.services.notifications import enqueue_event_notifications
from app.services.snapshots import store_snapshot
from app.services.watch_reconciliation import reconcile_watch_links
from app.timeutil import ensure_utc, utcnow
from app.services.source_health import (
    ensure_source_state,
    prepare_source_run,
    record_source_failure,
    record_source_success,
)


logger = logging.getLogger(__name__)
settings = get_settings()

TRACKED_FIELDS = [
    "name",
    "publisher_claimed",
    "version_claimed",
    "category",
    "license_type",
    "store_date",
    "detail_url",
    "download_reference",
    # icon_url intentionally excluded: store CDNs alternate icon URLs (size
    # suffixes, cache-busting paths) on nearly every crawl, which used to emit
    # tens of thousands of meaningless "信息变化" events per day and bury the
    # version-update feed. Icons are still updated silently in _upsert_item.
    "os_claimed",
    "description",
]


@dataclass(slots=True)
class UpsertOutcome:
    status: str
    notification_count: int = 0


# "Re-check this listing on the very next detail rotation" marker.
#
# The rotation orders by `detail_verified_at ASC NULLS FIRST`, so clearing the
# column to NULL would put the row at the head of the queue — but NULL also
# means "a detail page was NEVER parsed for this row", which is what
# _first_build_reveal() uses to adopt a first build silently. Overloading the
# two made every announced/held bump look like a first reveal and swallowed the
# next version-change event. A far-past timestamp keeps the queue priority
# while preserving NULL's single meaning.
DETAIL_RECHECK_ASAP = datetime(1970, 1, 1, tzinfo=timezone.utc)
# How long an unconfirmed version-bump candidate stays on the shelf before it
# expires (see the confirmation window in _upsert_item).
VERSION_BUMP_WINDOW = timedelta(days=14)

# Keys in StoreListing.raw_metadata owned by the runner, not by the collectors.
# Every crawl ships a fresh raw_metadata dict, so the upsert merge (see
# _upsert_item) must carry these over or the first-seen bookkeeping (announce
# idempotency flag, hold state, creation-time baseline anchor) is silently
# lost and re-derived on every rotation.
# First-seen init-tail window: rows first observed within this span after the
# baseline that introduced them are bulk-init content, not new software
# (ece8639). first_seen_window_deferred lets an operator opt into announcing
# them once the wall clock passes the window instead of silencing forever.
FIRST_SEEN_INIT_TAIL_WINDOW = timedelta(hours=48)
FIRST_SEEN_CONTROL_KEYS = (
    "first_seen_announced",
    "manual_version_baseline",
    "manual_daily_check",
    "manual_daily_version_baseline",
    "manual_discovery",
    "manual_discovery_baseline",
    "manual_huajun_mappings",
    "mapping_revision",
    "manual_mapping_status",
    "first_seen_hold",
    "first_seen_baseline",
    "first_seen_window_deferred",
)

# raw_metadata keys tracking the per-id detail-fallback backoff (microsoft):
# apps.microsoft.com bot protection answers 403 for every fallback fetch once
# tripped, so a failed id must leave the poll rotation until its window
# lapses. The collector stamps msstore_blocked_403 on a 403; _upsert_item
# escalates/clears the keys below; the rotation filters active ones via
# _backoff_rotation_filter().
BACKOFF_KEYS = ("detail_backoff_until", "detail_backoff_count")
BACKOFF_MARKER = "msstore_blocked_403"


def _targeted_listing_ids(source: str):
    return select(TargetedWatchMatch.listing_id).join(
        TargetedWatchEntry, TargetedWatchEntry.id == TargetedWatchMatch.entry_id
    ).where(TargetedWatchEntry.is_active.is_(True), TargetedWatchMatch.source == source)


def _detail_poll_query(
    source: str,
    update_counts,
    *,
    hot_names: set[str],
    auto_hot_sids: set[str],
    excluded_ids: set[str],
    limit: int,
    include_unlinked_ids: set[str] | None = None,
):
    """Build the bounded known-id detail rotation.

    Exclusions are applied before LIMIT so deleted or permanently rejected
    listings cannot consume slots that should verify other software versions.
    `include_unlinked_ids` is reserved for active 360 listings confirmed in a
    complete official snapshot: it lets the collector reconstruct their detail
    URL from that snapshot without admitting arbitrary null-link rows.
    """
    link_eligible = and_(StoreListing.detail_url.is_not(None), StoreListing.detail_url != "")
    if include_unlinked_ids:
        link_eligible = or_(link_eligible, StoreListing.store_item_id.in_(include_unlinked_ids))
    stmt = (
        select(StoreListing.store_item_id)
        .where(
            StoreListing.source == source,
            link_eligible,
            _backoff_rotation_filter(),
        )
        .outerjoin(update_counts, update_counts.c.listing_id == StoreListing.id)
    )
    if source == "yingyongbao":
        stmt = stmt.where(or_(StoreListing.raw_metadata["monitor_mode"].as_string().is_(None),
                             StoreListing.raw_metadata["monitor_mode"].as_string() != "manual_import"))
    if excluded_ids:
        stmt = stmt.where(StoreListing.store_item_id.not_in(excluded_ids))
    # Full crawls can hold the source lease for an entire watch interval.
    # Prioritize overdue targeted entries in that crawl as well, so a busy
    # source cannot starve them while the separate watch lane waits its turn.
    targeted_due = and_(
        StoreListing.id.in_(_targeted_listing_ids(source)),
        or_(StoreListing.detail_verified_at.is_(None),
            StoreListing.detail_verified_at < utcnow() - timedelta(minutes=max(1, settings.watch_recheck_minutes))),
    )
    # Reserve a bounded slice for recent unannounced discoveries. Otherwise
    # they wait behind the full FIFO/hot rotation, even after a flood cap frees
    # up. Keep at least 90% of a normal budget for existing monitoring work.
    recent_candidates = select(StoreListing.id).where(
        StoreListing.source == source, StoreListing.is_active.is_(True),
        StoreListing.detail_url.is_not(None), StoreListing.detail_url != "",
        StoreListing.first_seen_at >= utcnow() - timedelta(days=7),
        StoreListing.raw_metadata["first_seen_announced"].as_boolean().is_not(True),
        StoreListing.raw_metadata["first_seen_hold"].as_boolean().is_(True),
        ~select(DiscoveryEvent.id).where(
            DiscoveryEvent.listing_id == StoreListing.id,
            DiscoveryEvent.event_type == EventType.STORE_FIRST_SEEN,
        ).exists(),
        _backoff_rotation_filter(),
    ).order_by(StoreListing.detail_verified_at.asc().nullsfirst(), StoreListing.first_seen_at.desc()).limit(max(1, min(100, limit // 10)))
    if excluded_ids:
        recent_candidates = recent_candidates.where(StoreListing.store_item_id.not_in(excluded_ids))
    # Tencent strict mode: a pending version-change candidate waits on a
    # second detail confirmation. Put those listings at the head of the detail
    # rotation so they confirm in the next run instead of waiting out the full
    # 39k-row FIFO rotation (~33h).
    pending_candidates = select(VersionChangeCandidate.listing_id).where(
        VersionChangeCandidate.source == source,
        VersionChangeCandidate.status == "pending",
    )
    stmt = stmt.order_by(
        StoreListing.id.in_(pending_candidates).desc(),
        StoreListing.id.in_(recent_candidates).desc(),
        targeted_due.desc(),
    )
    auto_hot_match = StoreListing.store_item_id.in_(auto_hot_sids) if auto_hot_sids else None
    hot_match = StoreListing.name.in_(hot_names) if hot_names else None
    if auto_hot_match is not None:
        stmt = stmt.order_by(auto_hot_match.desc())
    if hot_match is not None:
        stmt = stmt.order_by(hot_match.desc())
    return stmt.order_by(*_poll_rotation_ordering(source, update_counts)).limit(limit)


def _poll_rotation_ordering(source: str, update_counts):
    """Known-id detail poll rotation ordering (after the hot-list match keys).

    Legacy: frequently-updating apps first, then short-version-string apps,
    then longest-unverified. Those priority classes let the same head apps
    re-win slots every round — measured 8,835 distinct verifications out of
    ~19k daily detail slots, starving 52% of the catalog >72h.

    tencent_poll_strict_fifo / qihoo360_poll_strict_fifo /
    microsoft_poll_strict_fifo: pure longest-unverified rotation. Same
    request volume and pacing, roughly double the distinct coverage per day;
    the hot recheck and watch lanes stay the fast paths for priority apps.
    (qihoo360 measured 2026-09-26: the legacy keys stretched full-catalog
    re-verification to ~3 days over the ~10k URL catalog — 43% of rows <24h,
    52% 1-3d.) (microsoft measured 2026-09-26: the legacy keys additionally
    pinned ~1.6k null-version rows at the head via the short-version
    boolean's NULLS FIRST sort, so two fixed classes consumed ~99% of the
    budget and the tail rotated on a ~2-week cadence.)
    """
    if source == "yingyongbao":
        return (StoreListing.version_claimed.is_(None).desc(), StoreListing.detail_verified_at.asc().nullsfirst(), StoreListing.id.asc())
    if (
        (source == "tencent" and settings.tencent_poll_strict_fifo)
        or (source == "qihoo360" and settings.qihoo360_poll_strict_fifo)
        or (source == "microsoft" and settings.microsoft_poll_strict_fifo)
        or source == "yingyongbao"
    ):
        return (
            StoreListing.detail_verified_at.asc().nullsfirst(),
            StoreListing.last_seen_at.desc(),
        )
    return (
        func.coalesce(update_counts.c.cnt, 0).desc(),
        (func.length(StoreListing.version_claimed) - func.length(func.replace(StoreListing.version_claimed, ".", "")) + 1 <= 2).desc(),
        StoreListing.detail_verified_at.asc().nullsfirst(),
        StoreListing.last_seen_at.desc(),
    )


def _backoff_rotation_filter():
    """WHERE fragment matching listings whose detail backoff is NOT active.

    ISO timestamps compare lexicographically == chronologically here (every
    stamp is UTC +00:00 in the same format), so no timestamptz cast is needed
    and the clause works on both PostgreSQL (->>) and SQLite (json_extract).
    """
    until = StoreListing.raw_metadata["detail_backoff_until"].as_string()
    return or_(until.is_(None), until <= utcnow().isoformat())


def _apply_detail_backoff(listing: StoreListing, item: CollectedItem) -> None:
    """Escalate or clear the per-id detail-fallback backoff on a stored row.

    Escalate when this run's fallback hit the 403 wall (doubles the window,
    capped, with jitter so a lifted block is probed continuously instead of
    in synchronized bursts). Clear when the detail was just verified — the
    id may safely rejoin normal rotation. Any other payload leaves existing
    state alone; the wholesale raw_metadata replacement carries it forward
    via the preserved-keys merge.
    """
    meta = {
        key: value
        for key, value in (listing.raw_metadata or {}).items()
        if key != BACKOFF_MARKER
    }
    if item.raw_metadata.get(BACKOFF_MARKER):
        count = int(meta.get("detail_backoff_count") or 0) + 1
        delay = min(
            settings.microsoft_detail_backoff_base_seconds * (2 ** max(0, count - 1)),
            settings.microsoft_detail_backoff_max_seconds,
        )
        delay *= 0.8 + 0.4 * random.random()
        meta["detail_backoff_count"] = count
        meta["detail_backoff_until"] = (utcnow() + timedelta(seconds=delay)).isoformat()
        listing.raw_metadata = meta
        return
    if any(key in meta for key in BACKOFF_KEYS):
        listing.raw_metadata = {key: value for key, value in meta.items() if key not in BACKOFF_KEYS}


# Keep the original import surface and injectable probes for older integrations.
from app.services import process_identity as _process_identity
from app.services.process_identity import _pid_alive, _pid_start_epoch


def make_lease_owner() -> str:
    return _process_identity.make_lease_owner(start_probe=_pid_start_epoch)


def _lease_owner_alive(lease_owner: str | None) -> bool | None:
    return _process_identity._lease_owner_alive(lease_owner, alive_probe=_pid_alive, start_probe=_pid_start_epoch)


def _item_payload(item: CollectedItem) -> dict[str, Any]:
    version = clean_text(item.version_claimed)
    if version and version.casefold() in {"unknown", "未知", "n/a", "-", "--"}:
        version = None
    return {
        "source": item.source,
        "store_item_id": item.store_item_id,
        "name": clean_text(item.name) or item.name,
        "normalized_name": normalize_name(item.name),
        "publisher_claimed": clean_text(item.publisher_claimed),
        "version_claimed": version,
        "category": clean_text(item.category),
        "license_type": clean_text(item.license_type),
        "store_date": item.store_date,
        "detail_url": item.detail_url,
        "download_reference": item.download_reference,
        "icon_url": item.icon_url,
        "os_claimed": clean_text(item.os_claimed),
        "description": clean_text(item.description),
        "raw_metadata": item.raw_metadata,
    }


def _fingerprint_view(payload: dict[str, Any], listing: StoreListing | None) -> dict[str, Any]:
    """Effective catalog-content view of a collected item for fingerprinting.

    Payload Nones mean "not observed this run" (collectors that refresh only
    part of their catalog blank the rest), and raw_metadata is collector
    bookkeeping. Fingerprinting the raw payload makes one row's fingerprint
    flap between an enriched run and a blanked run — every blanked pass then
    misses the fingerprint fast path and rewrites the row (mass UPDATE churn
    with no event value), while the stored fingerprint stops describing the
    stored column values. Merge stored values over the Nones and drop
    raw_metadata so the fingerprint describes catalog content only.
    """
    view = {key: value for key, value in payload.items() if key != "raw_metadata"}
    if listing is not None:
        for field in (*TRACKED_FIELDS, "icon_url"):
            if view.get(field) is None:
                view[field] = getattr(listing, field)
    return view


def _enrichment_escalation(previous_walk: dict | None, walk_report: dict | None) -> bool:
    """Enrichment channel degraded in this AND the previous run."""
    return bool((walk_report or {}).get("enrich_failed")) and bool((previous_walk or {}).get("enrich_failed"))


async def _get_or_create_source_state(session: AsyncSession, source: str) -> SourceState:
    return await ensure_source_state(session, source, settings)


async def _hot_candidates(session: AsyncSession, source: str, limit: int) -> list[str]:
    """Frequently-updated + longest-unverified candidates for a source.

    Used by the hot recheck lane for qihoo360 and lenovo: rows that have
    produced the most STORE_VERSION_CHANGED events, then those verified least
    recently, within the source's live catalog with a fetchable detail page.
    """
    update_counts = (
        select(DiscoveryEvent.listing_id, func.count().label("cnt"))
        .where(DiscoveryEvent.event_type == EventType.STORE_VERSION_CHANGED)
        .group_by(DiscoveryEvent.listing_id)
        .subquery()
    )
    rows = (
        await session.execute(
            select(StoreListing.store_item_id)
            .where(
                StoreListing.source == source,
                StoreListing.is_active.is_(True),
                StoreListing.detail_url.is_not(None),
                StoreListing.detail_url != "",
            )
            .outerjoin(update_counts, update_counts.c.listing_id == StoreListing.id)
            .order_by(
                func.coalesce(update_counts.c.cnt, 0).desc(),
                StoreListing.detail_verified_at.asc().nullsfirst(),
            )
            .limit(limit),
        )
    ).scalars().all()
    return list(rows)


def _lane_gate_blocked(state: SourceState, now: datetime) -> bool:
    """Shared hot/watch lane gate, one place for the entry check and the
    mid-run re-check so the two can never drift:

    1. source protection (disabled/maintenance/blocked/cooldown),
    2. an active cooldown window,
    3. a live lease whose owner process still exists — a dead owner's stale
       lease (crash / restart mid-crawl) must not blind the lane until the
       150-minute expiry lapses, the same liveness rule run_collector
       applies before taking a lease.
    """
    if state.health_status.value in {"disabled", "maintenance", "blocked", "cooldown"}:
        return True
    cooldown_until = ensure_utc(state.cooldown_until)
    if cooldown_until is not None and cooldown_until > now:
        return True
    lease_expires = ensure_utc(state.lease_expires_at)
    # 三态: None（探测失败）视为存活——车道不得与可能活着的全量爬并发；
    # 只有 owner 确认死亡（False）才放行，与 run_collector 同一规则。
    return bool(
        state.lease_owner is not None
        and lease_expires is not None
        and lease_expires > now
        and _lease_owner_alive(state.lease_owner) is not False
    )


async def recheck_hot_source(source: str, settings: Settings | None = None) -> dict[str, int]:
    """Fast-lane detail re-check between full rounds.

    Fetch each candidate softwares detail page and push it through the normal
    upsert pipeline so build-level updates surface within the recheck
    interval instead of waiting for the next ~4h round. Candidate selection:
    tencent uses the luban recommendation hot list; qihoo360 uses the
    frequently-updated + oldest-verified ranking. All event guards apply.
    """
    settings = settings or get_settings()
    stats: dict[str, int] = {"checked": 0, "changed": 0, "failed": 0, "skipped": 0}
    if source == "tencent":
        if not settings.tencent_enabled:
            stats["skipped"] = -1
            return stats
        sids = sorted(_load_auto_hot_sids())[: max(10, settings.tencent_hot_auto_top)]
        if not sids:
            stats["skipped"] = -2
            return stats
    elif source == "qihoo360":
        if not settings.qihoo360_enabled:
            stats["skipped"] = -1
            return stats
        sids = []  # resolves inside the session below
    elif source == "lenovo":
        if not settings.lenovo_enabled:
            stats["skipped"] = -1
            return stats
        sids = []  # resolves inside the session below
    else:
        stats["skipped"] = -3
        return stats
    collector = COLLECTOR_TYPES[source](settings=settings)
    try:
        async with SessionLocal() as session:
            state = await _get_or_create_source_state(session, source)
            now = utcnow()
            # Gates 1-3 mirror the watch lane: the fast lane must never hammer
            # a source the health system cooled/blocked, steal work from an
            # active full crawl, or outrun the source's dynamic rate limit.
            # (Before this guard the hot lane ignored cooldowns entirely and
            # could race a manual full crawl of the same source.)
            if _lane_gate_blocked(state, now):
                stats["skipped"] = -4
                return stats
            # The collector was constructed before the gates; apply the
            # dynamic traffic policy now so the lane honours cooldown-scaled
            # RPM caps just like the watch lane does.
            collector.traffic_policy = {
                "rpm_limit": max(0.1, state.current_rpm_limit or state.base_rpm_limit),
                "max_concurrency": state.current_concurrency or state.base_concurrency or 2,
                "health_status": state.health_status.value,
            }
            baseline_ready = state.baseline_completed_at is not None
            target_ids = list(sids)
            if source in {"qihoo360", "lenovo"}:
                target_ids = await _hot_candidates(
                    session, source, max(10, settings.tencent_hot_auto_top)
                )
            if not target_ids:
                stats["skipped"] = -2
                return stats
            watched_sids = {
                row.store_item_id
                for row in (
                    await session.execute(
                        select(WatchedItem.store_item_id).where(
                            WatchedItem.source == source,
                            WatchedItem.is_active.is_(True),
                        )
                    )
                ).all()
            }
            for sid in target_ids:
                # TOCTOU 缓解：外部进程（手动全量爬取、运维冷却、健康探针）
                # 随时可能改写健康/租约。lanes 循环内从不写 state 行（写的
                # 是 listing/watched 戳），refresh 不会丢本地未落库的修改，
                # 只是让外部变化在处理下一项前可见；命中门即以 -7 哨兵中断，
                # 已处理项的成果保留。
                await session.refresh(state)
                if _lane_gate_blocked(state, utcnow()):
                    stats["skipped"] = -7
                    logger.info("recheck lane %s aborted mid-run by source gate", source)
                    break
                listing = await session.scalar(
                    select(StoreListing).where(
                        StoreListing.source == source,
                        StoreListing.store_item_id == sid,
                        StoreListing.is_active.is_(True),
                    )
                )
                if listing is None or not listing.detail_url:
                    stats["skipped"] += 1
                    continue
                item = CollectedItem(
                    source=source,
                    store_item_id=sid,
                    name=listing.name or "",
                    version_claimed=listing.version_claimed,
                    publisher_claimed=listing.publisher_claimed,
                    category=listing.category,
                    license_type=listing.license_type,
                    store_date=listing.store_date,
                    detail_url=listing.detail_url,
                    download_reference=listing.download_reference,
                    icon_url=listing.icon_url,
                    os_claimed=listing.os_claimed,
                    description=listing.description,
                    raw_metadata=dict(listing.raw_metadata or {}),
                    evidence_url=listing.detail_url,
                )
                try:
                    response, parsed = await collector.fetch_detail_for_recheck(listing)
                    if not parsed.version_claimed:
                        stats["skipped"] += 1
                        continue
                    # Lift ONLY the version onto the stored-shaped item so the
                    # payload equals the row except for real release changes —
                    # zero metadata-event churn per recheck cycle.
                    item.version_claimed = parsed.version_claimed
                    # A successful detail fetch counts as a build-level check:
                    # mark it so the rotation timestamp (detail_verified_at)
                    # and watch last_checked_at stay coherent across lanes.
                    item.raw_metadata["detail_verified"] = True
                    if source == "tencent":
                        item.raw_metadata["tencent_detail_observed"] = True
                        item.raw_metadata["tencent_detail_version"] = clean_version(parsed.version_claimed)
                    item.evidence_body = response.content
                    item.evidence_status = response.status_code
                    item.evidence_content_type = response.headers.get("content-type")
                    item.evidence_headers = dict(response.headers)
                    item.evidence_url = str(response.url)
                except CollectorError:
                    stats["skipped"] += 1
                    continue
                except Exception:
                    stats["failed"] += 1
                    continue
                try:
                    outcome = await _upsert_item(
                        session, item, notify=baseline_ready,
                        confirm_client=None, collector=collector,
                        crawl_run_id=f"recheck:{source}:{int(now.timestamp())}",
                    )
                    if sid in watched_sids:
                        stamp = await session.scalar(
                            select(WatchedItem).where(
                                WatchedItem.source == source,
                                WatchedItem.store_item_id == sid,
                            )
                        )
                        if stamp is not None:
                            stamp.last_checked_at = now
                    await session.commit()
                    stats["checked"] += 1
                    if outcome.status in {"new", "changed"}:
                        stats["changed"] += 1
                except Exception:
                    logger.exception("hot recheck upsert failed %s", sid)
                    await session.rollback()
                    stats["failed"] += 1
    finally:
        await collector.client.aclose()
    logger.info("hot recheck done source=%s %s", source, stats)
    return stats


async def recheck_watch_source(source: str, settings: Settings | None = None) -> dict[str, int]:
    """Watch-list detail re-check: operationally curated software, build-level.

    Same mechanics as recheck_hot_source (detail fetch -> parse -> lift the
    version -> normal upsert with all guards), but candidates come from
    watched_items plus active targeted bindings instead of the auto hot list, and the run is gate-aware:
    never fires while the full collector holds the source lease, never fires
    during cooldown/disabled/blocked protection, and excludes hot ids plus
    permanently excluded ids.
    """
    settings = settings or get_settings()
    stats: dict[str, int] = {"checked": 0, "changed": 0, "failed": 0, "skipped": 0}
    # Supported lanes: tencent/qihoo360 HTML detail pages, lenovo's encrypted
    # detail API (fetch_detail_for_recheck override — the SPA page itself is
    # not fetchable) and microsoft batched detail pages all flow through
    # collector.fetch_detail_for_recheck (microsoft's hits apps.microsoft.com —
    # operator-curated watch lists are small, so the page volume stays polite).
    if source not in COLLECTOR_TYPES:
        stats["skipped"] = -3
        return stats
    if not getattr(settings, f"{source}_enabled", True):
        stats["skipped"] = -1
        return stats

    collector = COLLECTOR_TYPES[source](settings=settings)
    traffic_policy: dict[str, Any] = {}
    try:
        async with SessionLocal() as session:
            repaired = await reconcile_watch_links(session, source)
            await session.commit()
            if any(repaired.values()):
                logger.info("watch links source=%s %s", source, repaired)
            state = await _get_or_create_source_state(session, source)
            now = utcnow()
            # Gates 1-3 (shared helper, mirrors the hot lane): the watch pass
            # must never hammer a source the health system cooled/blocked and
            # must never steal work from a live full-crawl lease.
            if _lane_gate_blocked(state, now):
                stats["skipped"] = -4
                return stats
            baseline_ready = state.baseline_completed_at is not None
            traffic_policy = {
                "rpm_limit": max(0.1, state.current_rpm_limit or state.base_rpm_limit),
                "max_concurrency": state.current_concurrency or state.base_concurrency or 2,
                "health_status": state.health_status.value,
            }
            # The collector was constructed before the gates; apply the dynamic
            # traffic policy now so the lane honours cooldown-scaled RPM caps.
            collector.traffic_policy = traffic_policy

            async def _recent_hot_verified(src: str) -> set[str]:
                # Coverage gap fix: the hot 300 rotates hourly and some entries
                # stay in the pool but are never actually checked that hour, so
                # naive watch-dedup left them unchecked by both lanes. Only
                # stand aside for hot candidates verified within the last
                # ~1.5h — everything else falls to the watch lane. (Shared by
                # qihoo360 and lenovo, which run the same ranking hot lane.)
                hot_all = (
                    set(_load_auto_hot_sids()) if src == "tencent"
                    else set(await _hot_candidates(session, src, max(10, settings.tencent_hot_auto_top)))
                )
                if not hot_all:
                    return set()
                hot_rows = (
                    await session.execute(
                        select(StoreListing.store_item_id)
                        .where(
                            StoreListing.source == src,
                            StoreListing.store_item_id.in_(hot_all),
                            StoreListing.detail_verified_at.is_not(None),
                            StoreListing.detail_verified_at > utcnow() - timedelta(minutes=90),
                        )
                    )
                ).scalars().all()
                return set(hot_rows)

            if source in {"tencent", "qihoo360", "lenovo"}:
                hot_ids = await _recent_hot_verified(source)
            else:
                # microsoft: no auto hot lane — every watched id is checked.
                hot_ids = set()
            excluded_ids = {
                row.store_item_id
                for row in (
                    await session.execute(
                        select(SourceExclusion.store_item_id).where(SourceExclusion.source == source)
                    )
                ).all()
            }
            rows = (
                await session.execute(
                    select(StoreListing.store_item_id)
                    .where(
                        StoreListing.source == source,
                        or_(
                            StoreListing.id.in_(select(WatchedItem.listing_id).where(
                                WatchedItem.source == source, WatchedItem.is_active.is_(True))),
                            StoreListing.id.in_(_targeted_listing_ids(source)),
                        ),
                        StoreListing.is_active.is_(True),
                        StoreListing.detail_url.is_not(None),
                        StoreListing.detail_url != "",
                        StoreListing.store_item_id.not_in(hot_ids | excluded_ids),
                    )
                    .order_by(StoreListing.detail_verified_at.asc().nullsfirst())
                    .limit(max(10, settings.watch_recheck_max_items)),
                )
            ).scalars().all()
            target_ids = [sid for sid in rows if sid not in hot_ids and sid not in excluded_ids]
            if not target_ids:
                stats["skipped"] = -2
                return stats

            for sid in target_ids:
                # TOCTOU 缓解，与热车道一致：逐项前 refresh + 复查共享门。
                await session.refresh(state)
                if _lane_gate_blocked(state, utcnow()):
                    stats["skipped"] = -7
                    logger.info("recheck lane %s aborted mid-run by source gate", source)
                    break
                listing = await session.scalar(
                    select(StoreListing).where(
                        StoreListing.source == source,
                        StoreListing.store_item_id == sid,
                        StoreListing.is_active.is_(True),
                    )
                )
                if listing is None or not listing.detail_url:
                    stats["skipped"] += 1
                    continue
                item = CollectedItem(
                    source=source,
                    store_item_id=sid,
                    name=listing.name or "",
                    version_claimed=listing.version_claimed,
                    publisher_claimed=listing.publisher_claimed,
                    category=listing.category,
                    license_type=listing.license_type,
                    store_date=listing.store_date,
                    detail_url=listing.detail_url,
                    download_reference=listing.download_reference,
                    icon_url=listing.icon_url,
                    os_claimed=listing.os_claimed,
                    description=listing.description,
                    raw_metadata=dict(listing.raw_metadata or {}),
                    evidence_url=listing.detail_url,
                )
                try:
                    response, parsed = await collector.fetch_detail_for_recheck(listing)
                    if not parsed.version_claimed:
                        stats["skipped"] += 1
                        continue
                    item.version_claimed = parsed.version_claimed
                    item.raw_metadata["detail_verified"] = True
                    if source == "tencent":
                        item.raw_metadata["tencent_detail_observed"] = True
                        item.raw_metadata["tencent_detail_version"] = clean_version(parsed.version_claimed)
                    item.evidence_body = response.content
                    item.evidence_status = response.status_code
                    item.evidence_content_type = response.headers.get("content-type")
                    item.evidence_headers = dict(response.headers)
                    item.evidence_url = str(response.url)
                    # A stale error from a failed full-crawl batch no longer
                    # applies once this detail fetch succeeded.
                    item.raw_metadata.pop("detail_error", None)
                    if source == "microsoft":
                        # apps.microsoft.com bot protection: keep the watch
                        # lane under the same per-page pacing the full-crawl
                        # fallback uses (unpaced bursts trip 403s at ~900
                        # sequential pages).
                        await asyncio.sleep(max(0.0, settings.microsoft_detail_page_delay_seconds))
                except CollectorError:
                    stats["skipped"] += 1
                    continue
                except Exception:
                    stats["failed"] += 1
                    continue
                try:
                    outcome = await _upsert_item(
                        session, item, notify=baseline_ready,
                        confirm_client=None, collector=collector,
                        crawl_run_id=f"recheck:{source}:{int(now.timestamp())}",
                    )
                    stamp = await session.scalar(
                        select(WatchedItem).where(
                            WatchedItem.source == source,
                            WatchedItem.store_item_id == sid,
                        )
                    )
                    if stamp is not None:
                        stamp.last_checked_at = now
                    await session.commit()
                    stats["checked"] += 1
                    if outcome.status in {"new", "changed"}:
                        stats["changed"] += 1
                except Exception:
                    logger.exception("watch recheck upsert failed %s", sid)
                    await session.rollback()
                    stats["failed"] += 1
    finally:
        await collector.client.aclose()
    logger.info("watch recheck done source=%s %s", source, stats)
    return stats


async def _reap_producer(producer_task: asyncio.Task, queue: asyncio.Queue) -> None:
    """Cancel + 收割生产者。取消路径下它可能停在满队列的 put 上，
    其 finally 里的哨兵 put 会二次挂起（asyncio 取消一次性）且永远
    等不到读者；必须边等边排水制造空位（get_nowait 会唤醒挂起的
    putter），否则 task 与 collector 的 httpx client 一起泄漏。"""
    producer_task.cancel()
    while True:
        done, _ = await asyncio.wait({producer_task}, timeout=0.05)
        if done:
            return
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            pass


async def _lenovo_walk_detail_verdict(listing: StoreListing, *, collector: Any | None = None) -> str:
    """'alive' | 'dead' | 'inconclusive' for a walk-miss delisting candidate.

    Dead means the encrypted detail API answered but the id no longer resolves
    to a product (business-envelope error, missing softID, HTTP 4xx). A live
    detail page means the walk merely rotated the row between category and
    homepage slots — that is the dominant false-positive source, since ~300
    catalog rows legitimately trail the class-page walk on any given round.
    Challenge-style responses (blocked / rate-limit / robots), transient 5xx
    and timeouts are inconclusive: the same soft-404 evidence discipline the
    tencent dead-detail gate applies — one round of weak evidence decides
    nothing.
    """
    if collector is None:
        async with COLLECTOR_TYPES["lenovo"](settings=get_settings()) as owned:
            return await _lenovo_walk_detail_verdict(listing, collector=owned)
    try:
        _response, parsed = await collector.fetch_detail_for_recheck(listing)
    except SourceHTTPError as exc:
        if exc.kind in {"blocked", "rate_limit", "robots", "timeout", "server_error"}:
            return "inconclusive"
        return "dead"
    except CollectorError:
        return "dead"
    except Exception:
        return "inconclusive"
    if not parsed.name and not parsed.version_claimed:
        return "dead"
    return "alive"


async def _scan_lenovo_walk_misses(
    session: AsyncSession,
    *,
    known_ids: set[str],
    seen_ids: set[str],
    excluded_ids: set[str],
    notify: bool,
    settings: Settings | None = None,
) -> dict[str, int]:
    """Walk-miss delisting for lenovo — flag-gated, evidence-confirmed.

    Runs only after a COMPLETED full walk (all categories paged to their
    reported count, no clamps, no page-cap). A catalog row absent from that
    walk is a delisting candidate; the counter (`walk_miss_count` in
    raw_metadata) must reach `lenovo_delist_miss_runs` consecutive complete
    walks AND the detail API must confirm the id is really gone before the
    row is deactivated with a STORE_DISAPPEARED event (notify baseline gate
    applies, mirroring the microsoft 404x2 semantics). A live detail page at
    any point resets the counter and stamps a 7-day alive exemption, so the
    ~300 rows that legitimately rotate between slots never accumulate misses;
    inconclusive verdicts hold the counter instead of counting weak evidence.

    lenovo_delist_dry_run=True (default) only logs the confirmed-dead
    candidates, so the counters can be observed for a few days before the
    flag is flipped off in .env.
    """
    settings = settings or get_settings()
    now = utcnow()
    threshold = max(2, settings.lenovo_delist_miss_runs)
    min_age = timedelta(days=max(1, settings.lenovo_delist_min_age_days))
    alive_exempt = timedelta(days=7)
    stats = {
        "missing": 0,
        "detail_checks": 0,
        "incremented": 0,
        "reset": 0,
        "confirmed_dead": 0,
        "delisted": 0,
        "notifications": 0,
    }
    missing = [sid for sid in known_ids if sid not in seen_ids and sid not in excluded_ids]
    stats["missing"] = len(missing)
    if not missing:
        return stats

    rows: list[StoreListing] = []
    for start in range(0, len(missing), 500):
        rows.extend(
            (
                await session.scalars(
                    select(StoreListing).where(
                        StoreListing.source == "lenovo",
                        StoreListing.store_item_id.in_(missing[start : start + 500]),
                    )
                )
            ).all()
        )

    candidates: list[StoreListing] = []
    for listing in rows:
        if not listing.is_active:
            # Already dormant: the walk re-sighting + detail-verified pass
            # resurrects it; counting further misses is noise.
            continue
        if listing.first_seen_at is None or ensure_utc(listing.first_seen_at) > now - min_age:
            # Young rows legitimately trail the walk tail (init-tail window).
            continue
        meta = dict(listing.raw_metadata or {})
        alive_stamp = meta.get("walk_miss_alive_at")
        if alive_stamp:
            try:
                if now - ensure_utc(datetime.fromisoformat(str(alive_stamp))) < alive_exempt:
                    continue
            except ValueError:
                pass
        count = int(meta.get("walk_miss_count") or 0)
        if count == 0:
            # First complete-walk absence: demand the detail API's verdict
            # before counting anything at all.
            verdict = await _lenovo_walk_detail_verdict(listing)
            stats["detail_checks"] += 1
            if verdict == "alive":
                meta["walk_miss_alive_at"] = ensure_utc(now).isoformat()
                listing.raw_metadata = meta
                stats["reset"] += 1
                continue
            if verdict == "inconclusive":
                continue
        meta["walk_miss_count"] = count + 1
        meta["walk_last_miss_at"] = ensure_utc(now).isoformat()
        listing.raw_metadata = meta
        stats["incremented"] += 1
        if count + 1 >= threshold:
            candidates.append(listing)

    if candidates:
        async with COLLECTOR_TYPES["lenovo"](settings=settings) as collector:
            for listing in candidates:
                verdict = await _lenovo_walk_detail_verdict(listing, collector=collector)
                stats["detail_checks"] += 1
                meta = dict(listing.raw_metadata or {})
                if verdict == "alive":
                    meta.pop("walk_miss_count", None)
                    meta.pop("walk_last_miss_at", None)
                    meta["walk_miss_alive_at"] = ensure_utc(now).isoformat()
                    listing.raw_metadata = meta
                    stats["reset"] += 1
                    continue
                if verdict == "inconclusive":
                    continue
                stats["confirmed_dead"] += 1
                if settings.lenovo_delist_dry_run:
                    logger.warning(
                        "lenovo delist dry-run candidate %s:%s (%s) misses>=%d verdict=dead",
                        listing.source,
                        listing.store_item_id,
                        listing.name,
                        threshold,
                    )
                    continue
                meta.pop("walk_miss_count", None)
                meta.pop("walk_last_miss_at", None)
                listing.raw_metadata = meta
                listing.is_active = False
                listing.pending_version_bump = None
                notification_count = 0
                if notify:
                    event = DiscoveryEvent(
                        listing_id=listing.id,
                        event_type=EventType.STORE_DISAPPEARED,
                        old_version=listing.version_claimed,
                        new_version=listing.version_claimed,
                        changed_fields=["is_active"],
                    )
                    session.add(event)
                    await session.flush()
                    notification_count = await enqueue_event_notifications(session, event, listing, settings)
                stats["delisted"] += 1
                stats["notifications"] += notification_count
                logger.info(
                    "lenovo walk-miss delisting %s:%s (%s) after %d missed walks",
                    listing.source,
                    listing.store_item_id,
                    listing.name,
                    threshold,
                )
    await session.flush()
    return stats


def _tencent_walk_candidate_url(sid: str) -> str | None:
    """候选详情 URL（与 maintenance.recover_dead_detail_urls 同一分片规则：
    pc.qq.com 按 sid % 20 分片，2026-09-26 全量核验 37,599/37,599）。"""
    return f"https://pc.qq.com/detail/{int(sid) % 20}/detail_{sid}.html" if sid.isdigit() else None


async def _tencent_walk_detail_verdict(
    listing: StoreListing, *, collector: Any | None = None
) -> str:
    """'alive' | 'dead' | 'inconclusive' for a tencent walk-miss candidate.

    Dead 只认确定性证据：HTTP 4xx，或 pc.qq.com 的 200+<title>404</title>
    158 字节壳页（与死链流同一判死口径）。活页说明只是列表轮转误报——
    这是主要误报源。challenge/限流/5xx/超时一律 inconclusive：一轮弱证据
    不定生死（与 tencent dead-detail 门同一纪律）。无详情链接且 sid 不可
    构造候选 URL → inconclusive。
    """
    url = listing.detail_url or _tencent_walk_candidate_url(listing.store_item_id)
    if not url:
        return "inconclusive"
    if collector is None:
        async with COLLECTOR_TYPES["tencent"](settings=get_settings()) as owned:
            return await _tencent_walk_detail_verdict(listing, collector=owned)
    try:
        response = await collector.fetch(url)
    except SourceHTTPError as exc:
        if exc.kind in {"blocked", "rate_limit", "robots", "timeout", "server_error"}:
            return "inconclusive"
        return "dead"
    except CollectorError:
        return "dead"
    except Exception:
        return "inconclusive"
    body = response.text or ""
    if response.status_code == 200 and "<title>404</title>" in body:
        return "dead"
    if response.status_code == 200:
        return "alive"
    if 400 <= response.status_code < 500:
        return "dead"
    return "inconclusive"


async def _scan_tencent_walk_misses(
    session: AsyncSession,
    *,
    known_ids: set[str],
    seen_ids: set[str],
    excluded_ids: set[str],
    notify: bool,
    settings: Settings | None = None,
) -> dict[str, int]:
    """Walk-miss delisting for tencent — 审计 D5，镜像 lenovo 骨架，flag-gated。

    仅在 COMPLETED 全量走查后被调用（walk_report.completed 证据门）。缺席
    计数 + detail 判活 + 7 天 alive 豁免 + 悬置不计数，全对齐 lenovo 语义；
    差异点：判死证据是 200+404 壳页；detail 探测有预算（每轮
    tencent_delist_probe_budget 条，超出顺延下轮）；死链行（URL 已被死链
    流置空）不进候选——它们仍在列表上，属于死链流的辖区。行重新在列表
    出现时 is_active 由 upsert 观察即置回，复活路径现成。
    tencent_delist_dry_run=True（默认）只记日志。
    """
    settings = settings or get_settings()
    now = utcnow()
    threshold = max(2, settings.tencent_delist_miss_runs)
    min_age = timedelta(days=max(1, settings.tencent_delist_min_age_days))
    alive_exempt = timedelta(days=7)
    budget = max(0, settings.tencent_delist_probe_budget)
    stats = {
        "missing": 0,
        "detail_checks": 0,
        "budget_exhausted": 0,
        "incremented": 0,
        "reset": 0,
        "confirmed_dead": 0,
        "delisted": 0,
        "notifications": 0,
    }
    missing = [sid for sid in known_ids if sid not in seen_ids and sid not in excluded_ids]
    stats["missing"] = len(missing)
    if not missing:
        return stats

    rows: list[StoreListing] = []
    for start in range(0, len(missing), 500):
        rows.extend(
            (
                await session.scalars(
                    select(StoreListing).where(
                        StoreListing.source == "tencent",
                        StoreListing.store_item_id.in_(missing[start : start + 500]),
                    )
                )
            ).all()
        )

    candidates: list[StoreListing] = []
    for listing in rows:
        if not listing.is_active:
            continue
        if listing.first_seen_at is None or ensure_utc(listing.first_seen_at) > now - min_age:
            continue
        meta = dict(listing.raw_metadata or {})
        if meta.get("tencent_dead_detail") and not listing.detail_url:
            # 死链流辖区：luban 不清死 id，这些行一般不会进缺席集合；真被
            # 列表移除的死链行交给恢复/排除流处理，此处跳过避免重复计数。
            continue
        if not (listing.detail_url or _tencent_walk_candidate_url(listing.store_item_id)):
            continue
        alive_stamp = meta.get("walk_miss_alive_at")
        if alive_stamp:
            try:
                if now - ensure_utc(datetime.fromisoformat(str(alive_stamp))) < alive_exempt:
                    continue
            except ValueError:
                pass
        count = int(meta.get("walk_miss_count") or 0)
        if count == 0:
            if stats["detail_checks"] >= budget:
                stats["budget_exhausted"] += 1
                continue
            verdict = await _tencent_walk_detail_verdict(listing)
            stats["detail_checks"] += 1
            if verdict == "alive":
                meta["walk_miss_alive_at"] = ensure_utc(now).isoformat()
                listing.raw_metadata = meta
                stats["reset"] += 1
                continue
            if verdict == "inconclusive":
                continue
        meta["walk_miss_count"] = count + 1
        meta["walk_last_miss_at"] = ensure_utc(now).isoformat()
        listing.raw_metadata = meta
        stats["incremented"] += 1
        if count + 1 >= threshold:
            candidates.append(listing)

    if candidates:
        async with COLLECTOR_TYPES["tencent"](settings=settings) as collector:
            for listing in candidates:
                verdict = await _tencent_walk_detail_verdict(listing, collector=collector)
                stats["detail_checks"] += 1
                meta = dict(listing.raw_metadata or {})
                if verdict == "alive":
                    meta.pop("walk_miss_count", None)
                    meta.pop("walk_last_miss_at", None)
                    meta["walk_miss_alive_at"] = ensure_utc(now).isoformat()
                    listing.raw_metadata = meta
                    stats["reset"] += 1
                    continue
                if verdict == "inconclusive":
                    continue
                stats["confirmed_dead"] += 1
                if settings.tencent_delist_dry_run:
                    logger.warning(
                        "tencent delist dry-run candidate %s:%s (%s) misses>=%d verdict=dead",
                        listing.source,
                        listing.store_item_id,
                        listing.name,
                        threshold,
                    )
                    continue
                meta.pop("walk_miss_count", None)
                meta.pop("walk_last_miss_at", None)
                listing.raw_metadata = meta
                listing.is_active = False
                listing.pending_version_bump = None
                notification_count = 0
                if notify:
                    event = DiscoveryEvent(
                        listing_id=listing.id,
                        event_type=EventType.STORE_DISAPPEARED,
                        old_version=listing.version_claimed,
                        new_version=listing.version_claimed,
                        changed_fields=["is_active"],
                    )
                    session.add(event)
                    await session.flush()
                    notification_count = await enqueue_event_notifications(session, event, listing, settings)
                stats["delisted"] += 1
                stats["notifications"] += notification_count
                logger.info(
                    "tencent walk-miss delisting %s:%s (%s) after %d missed walks",
                    listing.source,
                    listing.store_item_id,
                    listing.name,
                    threshold,
                )
    await session.flush()
    return stats


_QIHOO360_DELIST_BREAKER_MISSING_SHARE = 0.03

_QIHOO360_DELIST_BREAKER_MISSING_SHARE = 0.03  # >3% of active catalog absent in one snapshot
_QIHOO360_DELIST_BREAKER_MISSING_ABS = 50      # absolute floor: tiny catalogs never trip on churn
_QIHOO360_DELIST_BREAKER_DEAD_MIN = 20         # first-miss probes before a dead-rate verdict
_QIHOO360_DELIST_BREAKER_DEAD_RATE = 0.5       # >50% dead among them


async def _qihoo360_snapshot_detail_verdict(
    listing: StoreListing, url: str, *, collector: Any | None = None
) -> str:
    """'alive' | 'dead' | 'inconclusive' for a snapshot-miss delisting probe.

    Dead demands definitive evidence only: an HTTP client-error 4xx (baoku
    serves dead appids as 404 / 404.html) or the collector's own soft-404
    parse gate. Everything storm-shaped — 5xx, challenge/blocked, rate
    limit, timeout, oversized pages, a 200 shell without a name — is
    inconclusive: the 2026-09-08 baoku incident killed 92% of detail pages
    for about an hour while list pages stayed green, and a weekly scan must
    never read that as delisting evidence.
    """
    if collector is None:
        async with COLLECTOR_TYPES["qihoo360"](settings=get_settings()) as owned:
            return await _qihoo360_snapshot_detail_verdict(listing, url, collector=owned)
    try:
        response = await collector.fetch(url)
    except SourceHTTPError as exc:
        return "dead" if exc.kind == "client_error" else "inconclusive"
    except CollectorError:
        return "inconclusive"
    except Exception:
        return "inconclusive"
    final_url = str(response.url)
    if response.status_code == 404 or final_url.rstrip("/").endswith("/404.html"):
        return "dead"
    if response.status_code != 200:
        return "inconclusive"
    probe = CollectedItem(source="qihoo360", store_item_id=listing.store_item_id, name="")
    try:
        parsed = collector.parse_detail_page(response.text, final_url, probe)
    except CollectorError as exc:
        return "dead" if "soft-404" in str(exc) else "inconclusive"
    except Exception:
        return "inconclusive"
    return "alive" if parsed.name else "inconclusive"


async def _scan_qihoo360_snapshot_misses(
    session: AsyncSession,
    *,
    snapshot_sids: set[str],
    excluded_ids: set[str],
    slug_by_category: dict[str, str] | None = None,
    notify: bool,
    settings: Settings | None = None,
) -> dict[str, int]:
    """Snapshot-miss delisting for qihoo360 — flag-gated, evidence-confirmed.

    Runs from qihoo360_full_audit --compare after a COMPLETE capture (the
    per-category data-total gate lives there). The aggregate list crawl only
    sees ~19k rows, so the weekly Playwright snapshot is the ONLY valid walk
    evidence: a crawl-based scan would mass-flag the ~11k category-only rows.

    Semantics mirror the lenovo walk-miss scan: first absence demands a
    detail verdict before counting anything; alive resets the counter and
    stamps a 7-day exemption; inconclusive holds; rows absent from
    qihoo360_delist_miss_runs consecutive snapshots get a fresh final
    verdict and are deactivated with a STORE_DISAPPEARED event when it
    agrees (dry-run logs candidates instead — the default). Storm breakers
    refuse to write anything when the round looks like an incident: >3% of
    the active catalog (absolute floor 50 rows) missing from one snapshot,
    or >=20 first-miss probes with >50% dead (the 09-08 detail-channel
    signature). The probe budget
    bounds per-round detail fetches; deterministic sid order still drains
    the pool week over week because delistings leave it.
    """
    settings = settings or get_settings()
    now = utcnow()
    threshold = max(2, settings.qihoo360_delist_miss_runs)
    min_age = timedelta(days=max(1, settings.qihoo360_delist_min_age_days))
    alive_exempt = timedelta(days=7)
    stats = {
        "missing": 0,
        "no_url": 0,
        "probes": 0,
        "probe_skipped": 0,
        "incremented": 0,
        "reset": 0,
        "confirmed_dead": 0,
        "delisted": 0,
        "notifications": 0,
        "breaker_tripped": 0,
    }

    known_rows = (
        await session.scalars(select(StoreListing).where(StoreListing.source == "qihoo360"))
    ).all()
    active_known = [
        row for row in known_rows
        if row.is_active and row.store_item_id not in excluded_ids
    ]
    missing_rows = [row for row in active_known if row.store_item_id not in snapshot_sids]
    stats["missing"] = len(missing_rows)
    if not missing_rows:
        return stats
    # Breaker (a): mass absence is a capture/store incident, not churn. The
    # absolute floor keeps small catalogs from tripping on ordinary churn.
    if len(active_known) and len(missing_rows) > max(
        _QIHOO360_DELIST_BREAKER_MISSING_SHARE * len(active_known),
        float(_QIHOO360_DELIST_BREAKER_MISSING_ABS),
    ):
        logger.warning(
            "qihoo360 delist breaker: %d/%d active rows absent from snapshot (>%.0f%% and >%d) — nothing written",
            len(missing_rows),
            len(active_known),
            _QIHOO360_DELIST_BREAKER_MISSING_SHARE * 100,
            _QIHOO360_DELIST_BREAKER_MISSING_ABS,
        )
        stats["breaker_tripped"] = 1
        return stats

    def _probe_url(listing: StoreListing) -> str | None:
        if listing.detail_url:
            return listing.detail_url
        slug = (slug_by_category or {}).get(listing.category or "")
        return f"https://baoku.360.cn/{slug}/{listing.store_item_id}.html" if slug else None

    first_miss: list[StoreListing] = []
    counting: list[tuple[StoreListing, int]] = []
    for listing in missing_rows:
        if listing.first_seen_at is None or ensure_utc(listing.first_seen_at) > now - min_age:
            # Young rows legitimately trail the first-seen flood cap window.
            continue
        meta = dict(listing.raw_metadata or {})
        alive_stamp = meta.get("snap_miss_alive_at")
        if alive_stamp:
            try:
                if now - ensure_utc(datetime.fromisoformat(str(alive_stamp))) < alive_exempt:
                    continue
            except ValueError:
                pass
        count = int(meta.get("snap_miss_count") or 0)
        if count == 0:
            first_miss.append(listing)
        else:
            counting.append((listing, count))

    candidates = [(listing, count) for listing, count in counting if count + 1 >= threshold]

    # Phase 1 — probe without writing. Deterministic sid order under the
    # budget; threshold candidates get a fresh final verdict each round.
    budget = max(0, settings.qihoo360_delist_probe_budget)
    fm_plan: list[tuple[StoreListing, str]] = []
    skipped_first_miss = 0
    for listing in sorted(first_miss, key=lambda row: row.store_item_id):
        if len(fm_plan) >= budget:
            skipped_first_miss += 1
            continue
        url = _probe_url(listing)
        if url is None:
            stats["no_url"] += 1
            continue
        fm_plan.append((listing, url))
    cand_plan: list[tuple[StoreListing, str]] = []
    for listing, _count in sorted(candidates, key=lambda pair: pair[0].store_item_id):
        if len(cand_plan) >= budget:
            continue
        url = _probe_url(listing)
        if url is None:
            stats["no_url"] += 1
            continue
        cand_plan.append((listing, url))
    stats["probe_skipped"] = skipped_first_miss

    verdicts: dict[str, str] = {}
    if fm_plan or cand_plan:
        async with COLLECTOR_TYPES["qihoo360"](settings=settings) as collector:
            for listing, url in (*fm_plan, *cand_plan):
                verdicts[listing.store_item_id] = await _qihoo360_snapshot_detail_verdict(
                    listing, url, collector=collector
                )
                stats["probes"] += 1

    # Breaker (b): fresh absences dying en masse = 09-08-style detail storm.
    fm_dead = sum(1 for listing, _url in fm_plan if verdicts.get(listing.store_item_id) == "dead")
    if (
        len(fm_plan) >= _QIHOO360_DELIST_BREAKER_DEAD_MIN
        and fm_dead >= _QIHOO360_DELIST_BREAKER_DEAD_MIN
        and fm_dead / len(fm_plan) > _QIHOO360_DELIST_BREAKER_DEAD_RATE
    ):
        logger.warning(
            "qihoo360 delist breaker: %d/%d first-miss probes dead — detail-channel storm assumed, nothing written",
            fm_dead,
            len(fm_plan),
        )
        stats["breaker_tripped"] = 1
        return stats

    # Phase 2 — apply. Only reached on a quiet round.
    for listing in first_miss:
        verdict = verdicts.get(listing.store_item_id)
        if verdict is None:
            continue  # budget-skipped or no url: nothing counted this round
        meta = dict(listing.raw_metadata or {})
        if verdict == "alive":
            meta["snap_miss_alive_at"] = ensure_utc(now).isoformat()
            listing.raw_metadata = meta
            stats["reset"] += 1
        elif verdict == "dead":
            meta["snap_miss_count"] = 1
            meta["snap_last_miss_at"] = ensure_utc(now).isoformat()
            listing.raw_metadata = meta
            stats["incremented"] += 1
        # inconclusive: weak evidence counts nothing and exempts nothing

    for listing, count in counting:
        if listing.store_item_id not in verdicts:
            # Plain counting row below threshold: absence alone increments.
            meta = dict(listing.raw_metadata or {})
            meta["snap_miss_count"] = count + 1
            meta["snap_last_miss_at"] = ensure_utc(now).isoformat()
            listing.raw_metadata = meta
            stats["incremented"] += 1
            continue
        # Threshold candidate: the fresh final verdict decides.
        verdict = verdicts[listing.store_item_id]
        meta = dict(listing.raw_metadata or {})
        if verdict == "alive":
            meta.pop("snap_miss_count", None)
            meta.pop("snap_last_miss_at", None)
            meta["snap_miss_alive_at"] = ensure_utc(now).isoformat()
            listing.raw_metadata = meta
            stats["reset"] += 1
            continue
        if verdict == "inconclusive":
            continue
        stats["confirmed_dead"] += 1
        meta.pop("snap_miss_count", None)
        meta.pop("snap_last_miss_at", None)
        listing.raw_metadata = meta
        if settings.qihoo360_delist_dry_run:
            logger.warning(
                "qihoo360 delist dry-run candidate %s:%s (%s) misses>=%d verdict=dead",
                listing.source,
                listing.store_item_id,
                listing.name,
                threshold,
            )
            continue
        listing.is_active = False
        listing.pending_version_bump = None
        notification_count = 0
        if notify:
            event = DiscoveryEvent(
                listing_id=listing.id,
                event_type=EventType.STORE_DISAPPEARED,
                old_version=listing.version_claimed,
                new_version=listing.version_claimed,
                changed_fields=["is_active"],
            )
            session.add(event)
            await session.flush()
            notification_count = await enqueue_event_notifications(session, event, listing, settings)
        stats["delisted"] += 1
        stats["notifications"] += notification_count
        logger.info(
            "qihoo360 snapshot-miss delisting %s:%s (%s) after %d missed snapshots",
            listing.source,
            listing.store_item_id,
            listing.name,
            count + 1,
        )

    await session.flush()
    return stats


async def run_collector(source: str) -> CrawlRun:
    collector_type = COLLECTOR_TYPES.get(source)
    if not collector_type:
        raise ValueError(f"unknown source: {source}")

    lease_owner = make_lease_owner()
    traffic_policy: dict[str, Any] = {}
    async with SessionLocal() as session:
        state, permit = await prepare_source_run(session, source, settings=settings)
        now = utcnow()
        if not permit.allowed:
            run = CrawlRun(
                source=source,
                status=CrawlStatus.SKIPPED,
                finished_at=now,
                message=f"source health gate: {permit.reason}",
                metadata_json={
                    "health_status": state.health_status.value,
                    "retry_at": permit.retry_at.isoformat() if permit.retry_at else None,
                    "cooldown_until": state.cooldown_until.isoformat() if state.cooldown_until else None,
                },
            )
            session.add(run)
            await session.commit()
            await session.refresh(run)
            return run
        traffic_policy = permit.traffic_policy
        # SQLite may return naive datetimes; normalize before comparing with aware utcnow().
        lease_expires = ensure_utc(state.lease_expires_at)
        # 三态比较: 仅 owner 确认死亡（False）才接管租约；None（探测失败）
        # 保守阻塞——宁可多等一个自然过期周期，也不冒险与活 owner 双爬。
        blocked_by_lease = (
            lease_expires is not None
            and lease_expires > now
            and state.lease_owner != lease_owner
            and _lease_owner_alive(state.lease_owner) is not False
        )
        if blocked_by_lease:
            run = CrawlRun(
                source=source,
                status=CrawlStatus.SKIPPED,
                finished_at=now,
                message="该来源正在采集中（已有一轮采集在运行），稍后刷新即可看到结果",
                metadata_json={"lease_owner": state.lease_owner, "health_status": state.health_status.value},
            )
            session.add(run)
            await session.commit()
            await session.refresh(run)
            return run
        state.lease_owner = lease_owner
        state.lease_expires_at = now + timedelta(minutes=settings.collector_lease_minutes)
        baseline_ready = state.baseline_completed_at is not None
        run = CrawlRun(
            source=source,
            status=CrawlStatus.RUNNING,
            metadata_json={
                "baseline_ready_at_start": baseline_ready,
                "notification_count": 0,
                "lease_owner": lease_owner,
                "traffic_policy": traffic_policy,
                "health_status_at_start": state.health_status.value,
            },
        )
        session.add(run)
        await session.commit()
        await session.refresh(run)
        # Keep a plain id: once this session closes, the ORM instance detaches and
        # attribute access (even run.id) would raise DetachedInstanceError.
        run_id = run.id

    started = utcnow()
    try:
        # Catalog ids for this source let collectors focus incremental discovery
        # (e.g. sitemap backfill) on items that are genuinely new.
        async with SessionLocal() as session:
            snapshot_ids: set[str] = set()
            snapshot_missing_url_ids: set[str] = set()
            if source == "qihoo360":
                from app.collectors.qihoo360 import _latest_complete_snapshot

                snapshot_ids = set(_latest_complete_snapshot(debug_run_id=run_id))
                missing_url_rows = await session.execute(
                    select(StoreListing.store_item_id).where(
                        StoreListing.source == source,
                        StoreListing.is_active.is_(True),
                        or_(StoreListing.detail_url.is_(None), StoreListing.detail_url == ""),
                    )
                )
                snapshot_missing_url_ids = snapshot_ids & set(missing_url_rows.scalars().all())
            existing_rows = await session.execute(
                select(StoreListing.store_item_id).where(StoreListing.source == source)
            )
            known_ids = {row[0] for row in existing_rows}
            known_listing_ids = set(known_ids)
            # Permanently excluded items must be removed BEFORE LIMIT so they
            # cannot consume detail-poll slots or starve version verification.
            exclusion_rows = await session.execute(
                select(SourceExclusion.store_item_id).where(SourceExclusion.source == source)
            )
            excluded_ids = {row[0] for row in exclusion_rows}
            hot_names = _hot_name_variants(_load_hot_software())
            auto_hot_sids = _load_auto_hot_sids()
            update_counts = (
                select(DiscoveryEvent.listing_id, func.count().label("cnt"))
                .where(DiscoveryEvent.event_type == EventType.STORE_VERSION_CHANGED)
                .group_by(DiscoveryEvent.listing_id)
                .subquery()
            )
            poll_stmt = _detail_poll_query(
                source,
                update_counts,
                hot_names=hot_names,
                auto_hot_sids=auto_hot_sids,
                excluded_ids=excluded_ids,
                limit={
                    "tencent": settings.tencent_detail_poll_budget,
                    "qihoo360": settings.qihoo360_detail_poll_budget,
                    "lenovo": settings.lenovo_detail_poll_budget,
                    "microsoft": settings.microsoft_detail_poll_budget,
                    "yingyongbao": min(60, settings.yingyongbao_checks_per_run),
                }.get(source, 200),
                include_unlinked_ids=(snapshot_missing_url_ids if source == "qihoo360" else set()),
            )
            poll_rows = await session.execute(poll_stmt)
            # Ordered: the collector trims this batch to its own enrichment
            # budget and must drop the lowest-priority tail, not a random slice.
            poll_ids = [row[0] for row in poll_rows]
            if source == "qihoo360":
                from app.collectors.qihoo360 import _debug_write

                # region agent log
                _debug_write(
                    run_id,
                    "H2",
                    "app/services/collector_runner.py:run_collector",
                    "snapshot members excluded from the bounded detail-poll query",
                    {
                        "snapshot_ids": len(snapshot_ids),
                        "snapshot_ids_known_to_catalog": len(snapshot_ids & known_listing_ids),
                        "snapshot_ids_new_to_catalog": len(snapshot_ids - known_listing_ids),
                        "active_snapshot_members_without_detail_url": len(snapshot_missing_url_ids),
                        "snapshot_ids_permanently_excluded": len(snapshot_ids & excluded_ids),
                        "snapshot_ids_selected_for_detail_poll": len(snapshot_ids & set(poll_ids)),
                        "known_snapshot_members_not_selected": len((snapshot_ids & known_listing_ids) - set(poll_ids)),
                        "detail_poll_limit": settings.qihoo360_detail_poll_budget,
                    },
                )
                # endregion
                # region agent log
                _debug_write(
                    run_id,
                    "H2",
                    "app/services/collector_runner.py:run_collector",
                    "unlinked snapshot members admitted to post-fix detail rotation",
                    {
                        "eligible_unlinked_snapshot_members": len(snapshot_missing_url_ids - excluded_ids),
                        "selected_unlinked_snapshot_members": len(snapshot_missing_url_ids & set(poll_ids)),
                        "selected_unlinked_ids_without_detail_url": len(snapshot_missing_url_ids & set(poll_ids)),
                        "poll_budget": settings.qihoo360_detail_poll_budget,
                    },
                )
                # endregion
            # Excluded ids count as KNOWN to the collector: "new ids are never
            # budget-capped" would otherwise re-detail-fetch excluded placeholder
            # rows discovered on this run even though upsert drops them.
            known_ids |= excluded_ids
        # Streaming ingestion: pump items through a bounded queue so upserts
        # (and feed events) land continuously during the crawl instead of in
        # one end-of-round burst.
        queue: asyncio.Queue = asyncio.Queue(maxsize=384)
        ctx: dict[str, Any] = {"collector": None, "items": 0, "error": None}

        async def _produce() -> None:
            from app.services.crawl_priority import request_owner
            owner_token = request_owner.set(lease_owner)
            try:
                async with collector_type(settings=settings, traffic_policy=traffic_policy, known_ids=known_ids, poll_ids=poll_ids) as collector:
                    from app.collectors.base import BaseCollector
                    from app.services.crawl_priority import CrawlPriorityRechecks
                    if isinstance(collector, BaseCollector):
                        collector.request_checkpoint = CrawlPriorityRechecks(
                            collector, settings=settings, owner=lease_owner,
                            session_factory=SessionLocal, enqueue=queue.put,
                            auto_hot_sids=auto_hot_sids, hot_names=hot_names,
                        )
                    if source == "qihoo360":
                        collector._debug_run_id = run_id
                        collector._debug_unlinked_poll_ids = snapshot_missing_url_ids & set(poll_ids)
                    ctx["collector"] = collector
                    count = 0
                    stream = getattr(collector, "collect_iter", None)
                    if stream is not None:
                        # Streaming collectors yield items as pages/enrichments
                        # complete, so upserts land continuously.
                        async for item in collector.collect_iter():
                            await queue.put(item)
                            count += 1
                            ctx["items"] = count
                    else:
                        items = await collector.collect()
                        if not items:
                            raise CollectorError("business collector parsed no software records")
                        for item in items:
                            await queue.put(item)
                            count += 1
                            ctx["items"] = count
                    if count == 0:
                        raise CollectorError("business collector parsed no software records")
            except Exception as exc:  # surfaced by the consumer below
                ctx["error"] = exc
            finally:
                request_owner.reset(owner_token)
                await queue.put(None)

        producer_task = asyncio.create_task(_produce())
        total_seen = 0
        priority_checked = priority_failed = 0
        # Every id that streamed through the queue this run (excluded or not):
        # the lenovo walk-miss delisting scan diffs this against the pre-crawl
        # catalog, so its fidelity matters more than upsert success.
        seen_ids: set[str] = set()
        # Triggered-confirmation client: one-off detail fetches when a coarse
        # list version changes. Direct connection only (trust_env=False) and
        # serialized so bursts stay polite.
        confirm_client: httpx.AsyncClient | None = None
        if source == "tencent":
            from app.services.url_safety import PublicNetworkTransport
            confirm_client = httpx.AsyncClient(
                follow_redirects=True,
                transport=PublicNetworkTransport(allow_private_networks=settings.allow_private_source_urls),
                timeout=settings.request_timeout_seconds,
                trust_env=False,
                headers={
                    "User-Agent": settings.user_agent,
                    "From": settings.contact_email,
                    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
                },
            )
            # 审计 D22（2026-10-10 热修）：每轮 triggered-confirm 抓取预算——
            # 粗粒度列表版本与存量 build 不一致的条目可达数千/轮，confirm
            # 直连无节奏，不封顶会打挂源站。耗尽后 _confirm_detail_version
            # 返回 None，条目回退列表值（与前几天未启用该特性时行为一致）。
            confirm_client._confirm_budget = settings.tencent_confirm_detail_budget
        try:
            async with SessionLocal() as session:
                run = await session.get(CrawlRun, run_id)
                assert run is not None
                state = await _get_or_create_source_state(session, source)
                baseline_ready = state.baseline_completed_at is not None
                notification_count = 0
                skipped_excluded = 0
                while True:
                    item = await queue.get()
                    if item is None:
                        break
                    from app.services.crawl_priority import PriorityItem
                    priority_check = isinstance(item, PriorityItem)
                    if priority_check:
                        item = item.item
                    else:
                        total_seen += 1
                        seen_ids.add(item.store_item_id)
                    run.fetched_count = total_seen
                    if item.store_item_id in excluded_ids:
                        skipped_excluded += 1
                        item.evidence_body = item.list_evidence_body = None
                        continue
                    # Commit per item: long multi-thousand-row transactions collide with
                    # other workers' writes on SQLite, and one poisoned flush would
                    # otherwise discard the whole batch.
                    try:
                        outcome = await _upsert_item(
                            session, item, notify=baseline_ready,
                            confirm_client=confirm_client, collector=ctx.get("collector"),
                            crawl_run_id=run_id,
                        )
                        if priority_check:
                            await session.execute(update(WatchedItem).where(
                                WatchedItem.source == source,
                                WatchedItem.store_item_id == item.store_item_id,
                                WatchedItem.is_active.is_(True),
                            ).values(last_checked_at=utcnow()))
                        # 计数累加必须在 commit 之前：收尾阶段在全新 session 里
                        # 重读 run，commit 之后才做的 += 只存在于旧 session 的
                        # 身份映射里、永远不会被 flush——最后一个 item 的
                        # new/changed 计数因此每次都丢失。
                        notification_count += outcome.notification_count
                        if outcome.status == "new":
                            run.new_count += 1
                        elif outcome.status == "changed":
                            run.changed_count += 1
                        await session.commit()
                        if priority_check:
                            priority_checked += 1
                    except Exception:
                        if priority_check:
                            priority_failed += 1
                        logger.exception("failed to process %s:%s", item.source, item.store_item_id)
                        # rollback() 无条件过期所有实例（expire_on_commit=False 只保护
                        # commit），必须重取 run 再动计数——否则 += 触发隐式刷新抛
                        # MissingGreenlet，一条坏数据就把整轮采集带崩。
                        await session.rollback()
                        run = await session.get(CrawlRun, run_id)
                        assert run is not None
                        run.error_count += 1
                        await session.commit()
                    finally:
                        # Drop raw bodies after persistence; candidate maps outlive ingestion.
                        item.evidence_body = item.list_evidence_body = None
            # Preserve legacy semantics: an empty crawl or a producer failure
            # must surface as a failed run even though some rows may have
            # already been streamed into the catalog.
            produced_error = ctx.get("error")
            if produced_error is not None:
                raise produced_error
            if total_seen == 0:
                raise CollectorError("business collector parsed no software records")
        finally:
            await _reap_producer(producer_task, queue)
            if confirm_client is not None:
                await confirm_client.aclose()
        async with SessionLocal() as session:
            run = await session.get(CrawlRun, run_id)
            assert run is not None
            state = await _get_or_create_source_state(session, source)
            if skipped_excluded:
                logger.info("collector %s skipped %d excluded items", source, skipped_excluded)

            completed_at = utcnow()
            # List-walk completeness: a truncated catalog walk (patient retries
            # exhausted mid-walk) must not masquerade as full coverage. The
            # collected items still land — hence PARTIAL rather than FAILED —
            # but status, message and metadata say so, and a partial first crawl
            # does not close the notification baseline.
            walk_report = getattr(ctx.get("collector"), "walk_report", None)
            walk_incomplete = bool(walk_report and not walk_report.get("completed", True))
            # 审计 D4（2026-10-09）：item 级错误 ≠ 整轮失败。状态只反映列表
            # 通道覆盖度——少量 item 错误（≤ max(10, 1%)）照常 SUCCEEDED（数量
            # 写进 message/metadata 供观测），超阈值或走查截断才 PARTIAL。
            # 源健康记账与调度退避同步解耦（见下方分支与 scheduler 侧）。
            item_error_cap = max(10, int(total_seen * 0.01))
            item_errors_excessive = run.error_count > item_error_cap
            # 审计 D3：stop-file 停机/孤儿回收可能已把本行置为非 RUNNING 终态
            # （租约被收），finalize 不得覆写状态与时间戳——旧代码会把 drain
            # 写的 FAILED 改回 SUCCEEDED，污染运行历史并误导排障。
            finalize_owned = run.status == CrawlStatus.RUNNING
            if finalize_owned:
                if item_errors_excessive:
                    run.status = CrawlStatus.PARTIAL
                    successful = False
                elif walk_incomplete:
                    run.status = CrawlStatus.PARTIAL
                    successful = False
                else:
                    run.status = CrawlStatus.SUCCEEDED
                    successful = True
                run.finished_at = completed_at
            else:
                successful = False
            state.last_run_id = run.id
            if walk_incomplete:
                # 走查截断：连续两轮才升级熔断（保留原证据门）；本轮 item
                # 错误超阈值时立即记账失败（D4：超阈 item 错误即源侧异常）。
                previous = await session.scalar(
                    select(CrawlRun)
                    .where(CrawlRun.source == source, CrawlRun.id != run.id)
                    .order_by(CrawlRun.started_at.desc())
                    .limit(1)
                )
                previous_incomplete = previous is not None and previous.status == CrawlStatus.PARTIAL
                if item_errors_excessive or previous_incomplete:
                    await record_source_failure(
                        session,
                        state,
                        CollectorError(
                            "catalog walk incomplete"
                            + (" twice in a row (list channel failing)" if previous_incomplete else "")
                            + (f" with {run.error_count} item errors (cap {item_error_cap})" if item_errors_excessive else "")
                        ),
                        probe_type=SourceProbeType.COLLECTION,
                        latency_ms=(completed_at - started).total_seconds() * 1000,
                        settings=settings,
                        metadata={"crawl_run_id": run.id, "walk_incomplete": True, "fetched_count": total_seen},
                    )
                else:
                    state.last_success_at = completed_at
                    await record_source_success(
                        session,
                        state,
                        probe_type=SourceProbeType.COLLECTION,
                        http_status=200,
                        latency_ms=(completed_at - started).total_seconds() * 1000,
                        parsed_records=total_seen,
                        parser_available=True,
                        settings=settings,
                        metadata={"crawl_run_id": run.id, "item_errors": run.error_count, "walk_incomplete": True},
                    )
            elif item_errors_excessive:
                # 审计 D4/D10：item 错误超阈值才记源健康失败；少量错误走
                # 下方 success 分支（metadata 带 item_errors），不再污染熔断。
                await record_source_failure(
                    session,
                    state,
                    CollectorError(
                        f"collector completed with {run.error_count} item processing errors "
                        f"(cap {item_error_cap})"
                    ),
                    probe_type=SourceProbeType.COLLECTION,
                    latency_ms=(completed_at - started).total_seconds() * 1000,
                    settings=settings,
                    metadata={"crawl_run_id": run.id, "fetched_count": total_seen},
                )
            elif not walk_incomplete:
                # Enrichment-channel health (microsoft): the run itself is a
                # full success, but an entirely failing displaycatalog channel
                # leaves every stored version silently aging while the breaker
                # sees nothing (enrich_failed used to be written and never
                # read). One degraded run is noise — a transient 429 must not
                # flap the breaker — two CONSECUTIVE degraded runs are a failing
                # channel and escalate to a health failure, same discipline as
                # the PARTIAL escalation below. run.status, the baseline
                # decision and notifications are deliberately untouched.
                enrich_degraded = bool(walk_report and walk_report.get("enrich_failed"))
                previous_walk = None
                if enrich_degraded:
                    previous = await session.scalar(
                        select(CrawlRun)
                        .where(CrawlRun.source == source, CrawlRun.id != run.id)
                        .order_by(CrawlRun.started_at.desc())
                        .limit(1)
                    )
                    # The previous run's walk report is what THIS run compares
                    # against; it is stored at wrap-up below (list_walk key).
                    previous_walk = (
                        (previous.metadata_json or {}).get("list_walk")
                        if previous is not None
                        else None
                    )
                if enrich_degraded and _enrichment_escalation(previous_walk, walk_report):
                    await record_source_failure(
                        session,
                        state,
                        CollectorError("displaycatalog enrichment failing two runs in a row"),
                        probe_type=SourceProbeType.COLLECTION,
                        latency_ms=(completed_at - started).total_seconds() * 1000,
                        settings=settings,
                        metadata={
                            "crawl_run_id": run.id,
                            "enrich_failed_reason": walk_report.get("enrich_failed_reason"),
                            "fetched_count": total_seen,
                        },
                    )
                else:
                    state.last_success_at = completed_at
                    await record_source_success(
                        session,
                        state,
                        probe_type=SourceProbeType.COLLECTION,
                        http_status=200,
                        latency_ms=(completed_at - started).total_seconds() * 1000,
                        parsed_records=total_seen,
                        parser_available=True,
                        settings=settings,
                        metadata={
                            "crawl_run_id": run.id,
                            "item_errors": run.error_count,
                            "enrich_failed": enrich_degraded,
                        },
                    )

            baseline_created = False
            # Only a complete walk may close the baseline: notifications stay
            # off until every catalog entry has been seen once, so a truncated
            # first crawl cannot suppress first-seen events for the missed tail.
            # 审计 D4：baseline 语义是"目录覆盖完整"，与个别 item 错误无关——
            # 走查完整即可闭合（含 item 错误超阈值的 PARTIAL 轮）。被 drain
            # 收走的僵尸 finalize 不得闭合（D3）。
            if finalize_owned and not walk_incomplete and state.baseline_completed_at is None and total_seen > 0:
                state.baseline_completed_at = completed_at
                baseline_created = True

            # Walk-miss delisting (lenovo + tencent, complete walks only): the
            # scans are evidence-gated (detail verdict + miss counter) and log
            # dry-run candidates by default; see _scan_lenovo_walk_misses /
            # _scan_tencent_walk_misses (审计 D5：腾讯补齐同款下架检测)。
            delist_stats: dict[str, int] | None = None
            if source == "lenovo" and walk_report is not None and walk_report.get("completed"):
                delist_stats = await _scan_lenovo_walk_misses(
                    session,
                    known_ids=known_ids,
                    seen_ids=seen_ids,
                    excluded_ids=excluded_ids,
                    notify=baseline_ready,
                )
                notification_count += delist_stats.get("notifications", 0)
            elif source == "tencent" and walk_report is not None and walk_report.get("completed"):
                delist_stats = await _scan_tencent_walk_misses(
                    session,
                    known_ids=known_ids,
                    seen_ids=seen_ids,
                    excluded_ids=excluded_ids,
                    notify=baseline_ready,
                )
                notification_count += delist_stats.get("notifications", 0)

            metadata = dict(run.metadata_json or {})
            if walk_report is not None:
                metadata["list_walk"] = walk_report
            metadata["notification_count"] = notification_count
            metadata["priority_rechecks"] = {"checked": priority_checked, "failed": priority_failed}
            if delist_stats is not None:
                metadata["delist_scan"] = delist_stats
            metadata["excluded_count"] = skipped_excluded
            metadata["baseline_created"] = baseline_created
            metadata["health_status_at_end"] = state.health_status.value
            metadata["health_score"] = state.health_score
            run.metadata_json = metadata
            if not finalize_owned:
                run.message = "run terminal state was set during shutdown/drain; finalize did not overwrite"
            elif item_errors_excessive and not walk_incomplete:
                run.message = (
                    f"completed with {run.error_count} item processing errors "
                    f"(over cap {item_error_cap}); source health failure recorded"
                )
            elif not successful and not walk_incomplete:
                run.message = "completed with item errors; source health degraded"
            elif baseline_created:
                run.message = "baseline created; notifications begin on the next successful crawl"
            elif walk_incomplete and walk_report is not None:
                gaps = walk_report.get("gaps") or []
                run.message = (
                    f"list walk truncated near offset {walk_report.get('interrupted_at_offset')}"
                    f"/{walk_report.get('total')} ({len(gaps)} gap page(s), patient retries exhausted); "
                    "collected items were processed but the tail was not compared this run"
                )
            elif successful and walk_report is not None and walk_report.get("enrich_failed"):
                # Still a SUCCEEDED run (completion never binds to enrichment
                # health) — the suffix just makes the degraded channel visible
                # in the run list instead of burying it in walk metadata.
                run.message = (
                    f"completed; queued {notification_count} notifications; "
                    f"enrichment degraded ({walk_report.get('enrich_failed_reason')})"
                )
            elif successful:
                run.message = f"completed; queued {notification_count} notifications"
            if state.lease_owner == lease_owner:
                state.lease_owner = None
                state.lease_expires_at = None
            await session.commit()
            await session.refresh(run)
            return run
    except Exception as exc:
        logger.exception("collector %s failed", source)
        async with SessionLocal() as session:
            run = await session.get(CrawlRun, run_id)
            assert run is not None
            run.status = CrawlStatus.FAILED
            run.error_count += 1
            run.finished_at = utcnow()
            run.message = str(exc)[:2000]
            state = await _get_or_create_source_state(session, source)
            state.last_run_id = run.id
            await record_source_failure(
                session,
                state,
                exc,
                probe_type=SourceProbeType.COLLECTION,
                latency_ms=(utcnow() - started).total_seconds() * 1000,
                settings=settings,
                metadata={"crawl_run_id": run.id},
            )
            if state.lease_owner == lease_owner:
                state.lease_owner = None
                state.lease_expires_at = None
            metadata = dict(run.metadata_json or {})
            metadata["health_status_at_end"] = state.health_status.value
            metadata["cooldown_until"] = state.cooldown_until.isoformat() if state.cooldown_until else None
            run.metadata_json = metadata
            await session.commit()
            await session.refresh(run)
            return run


async def _is_known_oscillation(
    session: AsyncSession, listing_id: str, a: str | None, b: str | None
) -> bool:
    """True when the version change is a store format reshuffle, not a real
    update. Two independent evidence paths:

    1. Exact reverse pair: (new, old) already appears in this listing's event
       history — the store bounces between two display forms (13.4.6.0 <->
       13.7, 4.34.0.8979 <-> 4.34, 2019-04-02 <-> 2019.3).
    2. Shorthand-form evidence: the shorter of (a, b) has previously appeared
       in history as a prefix of a longer form (11.178 vs 11.178.5334.0) —
       catches the first bounce back to the full form even when the earlier
       downgrade never produced an event (e.g. baseline-period backfills).

    A first-time bump (1.0 -> 1.0.1 with no longer form ever seen) has neither
    evidence path and still counts as a real update.
    """
    if not a or not b:
        return False
    na, nb = _version_norm(a), _version_norm(b)
    if not na or not nb or na == nb:
        return False
    rows = await session.execute(
        select(DiscoveryEvent.old_version, DiscoveryEvent.new_version).where(
            DiscoveryEvent.listing_id == listing_id,
        )
    )
    pairs: list[tuple[str, str]] = []
    for old, new in rows:
        no, nn = _version_norm(old), _version_norm(new)
        pairs.append((no, nn))
        if nn == nb and no == na:
            return True

    # Shorthand-form evidence via release components. Only zero-padded extra
    # segments prove a display-form reshuffle (11.178 vs 11.178.0.0); a
    # longer historical form with real build segments (11.178.5334.0) is the
    # same software at finer precision, so a future coarse bump (11.178 ->
    # 11.179) must still count as a genuine update.
    try:
        ra, rb = Version(na).release, Version(nb).release
    except InvalidVersion:
        return False
    short, long = (ra, rb) if len(ra) <= len(rb) else (rb, ra)
    if len(short) >= len(long):
        return False
    seen: set[tuple[int, ...]] = set()
    for no, nn in pairs:
        for value in (no, nn):
            if not value:
                continue
            try:
                seen.add(Version(value).release)
            except InvalidVersion:
                continue
    return any(
        len(v) > len(short)
        and v[: len(short)] == short
        and all(part == 0 for part in v[len(short):])
        for v in seen
    )


def _version_norm(value: str | None) -> str:
    return (clean_version(value) or "").casefold()


def _load_hot_software() -> set[str]:
    """Hot-list names from data/hot_software.txt (user-editable, one per line)."""
    path = Path(__file__).resolve().parent.parent.parent / "data" / "hot_software.txt"
    try:
        names = {
            line.strip()
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        }
    except OSError:
        return set()
    return names


def _load_auto_hot_sids() -> set[str]:
    """Auto hot-list sids persisted by the tencent collector (luban top-N,
    refreshed every run)."""
    path = Path(__file__).resolve().parent.parent.parent / "data" / "hot_luban_top.txt"
    try:
        return {line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()}
    except OSError:
        return set()


def _hot_name_variants(names: set[str]) -> set[str]:
    """Manual hot names plus their decorated spellings (【 prefix).

    Catalog rows written before the parse-side cleanup still carry a leading
    【; matching both spellings keeps manual hot-list priority effective
    while the old rows heal through the detail-poll rotation.
    """
    variants: set[str] = set()
    for name in names:
        stripped = strip_display_brackets(name) or name
        variants.add(stripped)
        variants.add(f"【{stripped}")
    return variants


def _version_segments(value: str | None) -> int:
    if not value:
        return 0
    try:
        return len(Version(value).release)
    except InvalidVersion:
        return value.count(".") + 1


_DATEISH_RE = re.compile(r"\d{4}[-.]\d{1,2}(?:[-.]\d{1,2})?|\d{8}")


def _dateish_ym(value: str | None) -> tuple[int, int] | None:
    """(year, month) for date-shaped spellings: 2012-02-14, 2012.01, 20150302."""
    text = (value or "").strip()
    if not _DATEISH_RE.fullmatch(text):
        return None
    # Split on the separators: digit-slicing breaks on non-zero-padded fields
    # ("2015-3-2" concatenates to "201532", reading month 32 and poisoning
    # the forward/backward ordering). Compact 8-digit spellings keep the
    # fixed-width slices.
    parts = re.split(r"[-.]", text)
    if len(parts) == 1:  # compact 20150302
        parts = [text[:4], text[4:6]]
    try:
        year, month = int(parts[0]), int(parts[1])
    except (ValueError, IndexError):
        return None
    if not 1 <= month <= 12:
        return None
    return year, month


def _dateish_style(value: str | None) -> str:
    text = (value or "").strip()
    if "-" in text:
        return "dash"
    if "." in text:
        return "dot"
    return "compact"


def _date_format_flip(old: str | None, new: str | None) -> bool:
    """True when the pair describes the same update DATE in different renderings.

    A slice of the catalog (legacy utilities, 电脑算命专家-style entries)
    carries no semantic version at all — the store shows its update DATE in
    the version slot, and list vs detail pages render it in different forms
    (2012-02-14 vs 2012.01). Slot switches between a real number and a date
    (2.0 -> 2014.11, 1987-08-01 -> 1.0) belong to the same family: together
    the flips were 48% of all version-change events ever emitted.

    Cross-format date pairs (dash <-> dot <-> compact) are re-renderings of
    the stored date, never releases — always downgraded. Compact 8-digit
    pairs are legacy incident territory (20090729 -> 20120214) and stay
    downgraded in both directions. A dashed/dotted same-format FORWARD month
    change (2012.01 -> 2012.03) is a real date-versioned release and is
    announced; same-format backwards moves stay downgraded.
    """
    old_ym = _dateish_ym(old)
    new_ym = _dateish_ym(new)
    if old_ym is None or new_ym is None:
        return old_ym is not None or new_ym is not None
    style = _dateish_style(old)
    if style != _dateish_style(new) or style == "compact":
        return True
    return new_ym <= old_ym


def _prose_version_flip(old: str | None, new: str | None) -> bool:
    """True when either spelling carries CJK prose.

    Legacy rows captured marketing copy in the version slot ("15继承了这一
    传统", "2026年最新官方正式"). Swapping prose for a real number — or the
    reverse — is catalog hygiene, never an update announcement.
    """
    return has_cjk(old) or has_cjk(new)


async def _recent_same_entity_announcement(
    session: AsyncSession,
    listing: StoreListing,
    new_version: str | None,
    *,
    hours: int | None = None,
) -> bool:
    """True when a sibling catalog row of the SAME software already announced
    this exact release within the window.

    Stores list one product under several sids (promo + category slots), so a
    single real update can otherwise hit the feed once per duplicate row.
    Requires the same software entity and the identical new version — variant
    products that merely share a normalized name keep their own events.
    """
    if listing.software_id is None or not new_version:
        return False
    # 审计 V1（2026-10-10）：窗口 24h→96h（可配置）——多 sid 产品的轮询
    # 到位时间差可达数天（实测 WorkBuddy 5.3.8→5.6.2 隔 4 天被第二 sid
    # 重复播报），24h 拦不住。
    if hours is None:
        hours = getattr(settings, "version_entity_dedupe_hours", 96)
    cutoff = utcnow() - timedelta(hours=max(1, int(hours)))
    existing_id = await session.scalar(
        select(DiscoveryEvent.id)
        .join(StoreListing, StoreListing.id == DiscoveryEvent.listing_id)
        .where(
            DiscoveryEvent.event_type == EventType.STORE_VERSION_CHANGED,
            StoreListing.software_id == listing.software_id,
            StoreListing.id != listing.id,
            DiscoveryEvent.created_at >= cutoff,
            DiscoveryEvent.new_version == new_version,
        )
        .limit(1)
    )
    return existing_id is not None


def _same_release(a: str | None, b: str | None) -> bool:
    """Comparator equality: 22.51 and 22.51.0.0 are the same release."""
    try:
        return ComparableVersion(clean_version(a) or "") == ComparableVersion(clean_version(b) or "")
    except Exception:
        return (a or "").strip() == (b or "").strip()


def _versions_same_or_coarse(a: str | None, b: str | None) -> bool:
    """True when versions are equal or one is a prefix-form of the other.

    Tencent's list API commonly reports 5.6 while the detail page reports
    5.6.2.100. A shared leading release tuple is compatible evidence; an
    unrelated newer/older detail version is a conflict.
    """
    if _same_release(a, b):
        return True
    try:
        ar = Version(clean_version(a) or "").release
        br = Version(clean_version(b) or "").release
    except (InvalidVersion, TypeError, ValueError):
        return False
    shorter, longer = (ar, br) if len(ar) <= len(br) else (br, ar)
    return bool(shorter and longer[: len(shorter)] == shorter)


def _is_upgrade(candidate: str | None, current: str | None) -> bool:
    if not candidate or not current:
        return False
    return _upgrade_ok(candidate, current) or version_is_newer(candidate, current)


async def _collapse_superseded_chain(
    session: AsyncSession,
    listing: StoreListing,
    old_version: str | None,
    *,
    days: int = 14,
) -> str:
    """Retract intermediate coarse announcements completed by this event.

    Two-phase announcements (list-page coarse 22.41 -> 22.51, then detail
    confirmation 22.51.0.0 -> 22.52.0.0) used to leave BOTH events in the
    feed, the first one looking stale forever. When the new event's old side
    is the same release a recent event announced as new, that recent event
    is an intermediate state: delete it and adopt its starting point, so the
    feed shows one consolidated 22.41 -> 22.52.0.0 transition.
    """
    merged_old = old_version
    cutoff = utcnow() - timedelta(days=days)
    for _ in range(5):  # bounded: chains longer than 5 hops are pathological
        prev_events = (
            (
                await session.execute(
                    select(DiscoveryEvent)
                    .where(
                        DiscoveryEvent.listing_id == listing.id,
                        DiscoveryEvent.event_type == EventType.STORE_VERSION_CHANGED,
                        DiscoveryEvent.created_at >= cutoff,
                        DiscoveryEvent.new_version.is_not(None),
                        # Operator snapshots are immutable dated observations.
                        DiscoveryEvent.manual_import_id.is_(None),
                    )
                    .order_by(DiscoveryEvent.created_at.desc())
                )
            )
            .scalars()
            .all()
        )
        target = next(
            (ev for ev in prev_events if _same_release(ev.new_version, merged_old)),
            None,
        )
        if target is None:
            break
        merged_old = target.old_version or merged_old
        # Detach deliverable references first: notified events keep an outbox
        # row keyed on event_id, and FK-enforcing backends (PostgreSQL) would
        # otherwise reject the deletion outright.
        await session.execute(
            update(NotificationOutbox)
            .where(NotificationOutbox.event_id == target.id)
            .values(event_id=None),
        )
        await session.delete(target)
        await session.flush()
    return merged_old


def _precision_reduced(old: str | None, new: str | None) -> bool:
    """True when the new spelling carries fewer dotted segments than the old.

    Toy catalog entries (mini-games, year-styled templates) flap between
    display forms like 1.0 -> 2 or 1.0 -> 2003; announcing that as a version
    update erodes trust. Precision loss downgrades the event to a metadata
    change — EXCEPT when the shorter spelling is a genuinely higher release
    under the same major (7.0.6.771 -> 7.1): that is a real in-major upgrade
    the store simply spells with fewer segments, and swallowing it would
    hide the update. Cross-major precision loss (1.0 -> 2, 1.8 -> 3) stays
    blocked; the toy flaps all crossed the major boundary.
    """
    if not old or not new:
        return False
    try:
        old_rel = Version(old).release
        new_rel = Version(new).release
    except InvalidVersion:
        return _version_segments(new) < _version_segments(old)
    if len(new_rel) >= len(old_rel):
        return False
    if old_rel[0] == new_rel[0] and version_is_newer(new, old):
        return False
    return True


def _first_build_reveal(item: CollectedItem, listing: StoreListing) -> bool:
    """True on the first build-grade observation of a listing.

    A listing whose version came from the list API (or a bapi backfill) has
    detail_verified_at IS NULL. The first detail-page check may show a
    substantial different build than the stored coarse value (1.8 -> 1.9.0.1).
    That is adoption, not an update: adopt silently, announce on the next
    build-to-build comparison.

    A listing holding a version-bump candidate is never a first reveal: its
    rotation stamp was reset on purpose so the candidate gets confirmed fast,
    and adopting the candidate silently here would consume the bump without
    ever announcing it.
    """
    return bool(
        item.raw_metadata.get("detail_verified")
        and listing.detail_verified_at is None
        and not (listing.source == "yingyongbao" and (
            (listing.raw_metadata or {}).get("manual_version_baseline")
            or (listing.raw_metadata or {}).get("manual_daily_version_baseline")
            or ((listing.raw_metadata or {}).get("manual_daily_check", {}).get("status") in {"updated", "unchanged", "baseline"}
                and versions_equal((listing.raw_metadata or {}).get("manual_daily_check", {}).get("version"), listing.version_claimed))
        ))
        and not listing.pending_version_bump
        and bool(listing.version_claimed)
    )


# Shared WeChat mini-game shell runtime versions in Tencent's c16 category.
# These are the mini-game container's build numbers (e.g. 1.8.85.127,
# 2.8.88.127), not the individual game's release: a store-side runtime
# backfill flipped ~2k shells from "2.8" to "2.8.88.127" in one day, which
# strict mode confirmed as real upgrades. See
# settings.events_suppress_tencent_minigame_versions.
_TENCENT_MINIGAME_RUNTIME_VERSIONS = frozenset({
    "1.8.85.127",
    "2.8.88.127",
    "2.8",
})


def _is_tencent_minigame_runtime_version(version: str | None) -> bool:
    return clean_version(version) in _TENCENT_MINIGAME_RUNTIME_VERSIONS


def _precision_extended(old: str | None, new: str | None) -> bool:
    """True when new is the SAME release spelled with more dotted segments.

    Mirror of versions._truncation_equivalent: the first extra segment must
    be ZERO (zero padding, 4.34 -> 4.34.0.8979) for the longer spelling to
    count as the same release — adopting it is precision housekeeping on an
    unchanged release, never an update announcement. A non-zero first
    extension segment is a REAL patch of the abbreviated release:
    1.8 -> 1.8.85.127 (WeChat mini-game runtime) used to be swallowed here
    and stayed silent forever; since v11 it returns False, so the bump falls
    through to changed_fields -> version_changed and takes the bump-window
    second-sighting confirmation like any other update. Real build bumps
    keep the segment count (7.0.0.764 -> 7.0.6.771) and still announce
    normally.
    """
    if not old or not new or old == new:
        return False
    try:
        old_rel = Version(old).release
        new_rel = Version(new).release
    except InvalidVersion:
        return False
    return (
        bool(old_rel)
        and bool(new_rel)
        and len(new_rel) > len(old_rel)
        and new_rel[: len(old_rel)] == old_rel
        # 首个扩展段非零（6.5 -> 6.5.1）是真实 patch，不是显示形式的补零；
        # 必须落回 changed_fields -> version_changed 走 bump 窗口二次确认。
        and new_rel[len(old_rel)] == 0
    )


def _upgrade_ok(candidate: str | None, current: str | None) -> bool:
    """Precision extension (11.178 -> 11.178.5334.0) or strictly newer."""
    if not candidate or not current or candidate == current:
        return False
    try:
        cand_rel = Version(candidate).release
        curr_rel = Version(current).release
    except InvalidVersion:
        return False
    if len(cand_rel) > len(curr_rel) and cand_rel[: len(curr_rel)] == curr_rel:
        return True
    return version_is_newer(candidate, current)


async def _confirm_detail_version(
    client: httpx.AsyncClient | None,
    collector: object | None,
    listing: StoreListing,
    *,
    include_response: bool = False,
) -> str | tuple[str | None, httpx.Response | None] | None:
    """Fetch the store detail page immediately and return its version.

    Triggered when the coarse list version changed (or a coarse value tried to
    overwrite a full build): the update event should show the full build
    (6.5.5.22 -> 7.2.0.100) rather than the coarse form. Returns None on any
    failure so the caller falls back to the list value.
    """
    if client is None or collector is None or not listing.detail_url:
        return (None, None) if include_response else None
    parser = getattr(collector, "parse_detail_page", None)
    if parser is None:
        return (None, None) if include_response else None
    # 审计 D22：每轮预算门（耗尽即回退列表值）。属性来自 run_collector
    # 创建 confirm_client 时挂载；缺失（None）视为无限制（兼容旧测试）。
    budget = getattr(client, "_confirm_budget", None)
    if budget is not None:
        if budget <= 0:
            return (None, None) if include_response else None
        client._confirm_budget = budget - 1
    parsed = urlparse(listing.detail_url)
    hostname = (parsed.hostname or "").lower()
    if parsed.scheme not in {"http", "https"} or not (hostname == "qq.com" or hostname.endswith(".qq.com")):
        return (None, None) if include_response else None
    try:
        response = await client.get(listing.detail_url)
        if response.status_code != 200 or len(response.content) < 500:
            return (None, response) if include_response else None
        base = CollectedItem(
            source=listing.source,
            store_item_id=listing.store_item_id,
            name=listing.name,
            version_claimed=listing.version_claimed,
        )
        confirmed = clean_version(parser(response.text, str(response.url), base).version_claimed) or None
        return (confirmed, response) if include_response else confirmed
    except Exception:
        return (None, None) if include_response else None


async def _first_seen_duplicate_of(
    session: AsyncSession,
    listing: StoreListing,
) -> str | None:
    """审计 D2（2026-10-09）：跨 sid 同产品去重。

    源头把同一产品以多个 sid 分发（王者荣耀助手 30015/62025/62026、墨墨
    62057/62072 等），旧逻辑按 (source, store_item_id) 逐条播报——实测
    40 条 STORE_FIRST_SEEN 中 10 条是同名重复。判定：同 source、同
    normalized_name、窗口（默认 180 天）内已有 STORE_FIRST_SEEN 事件、
    且不是本行自己 → 返回该事件所属 listing id，调用方静默归档
    （meta["first_seen_duplicate_of"]）不再建事件。

    normalized_name 为空的行不去重（身份证据不足时宁可多播不可漏播）；
    窗口避免"同版本隔年 re-release"被永久吞掉。0 关闭去重。
    """
    window_days = getattr(settings, "first_seen_dedupe_window_days", 0)
    if window_days <= 0:
        return None
    normalized = (listing.normalized_name or "").strip()
    if not normalized:
        return None
    cutoff = utcnow() - timedelta(days=int(window_days))
    row = (
        await session.execute(
            select(DiscoveryEvent.listing_id)
            .join(StoreListing, StoreListing.id == DiscoveryEvent.listing_id)
            .where(
                StoreListing.source == listing.source,
                StoreListing.normalized_name == normalized,
                StoreListing.id != listing.id,
                DiscoveryEvent.event_type == EventType.STORE_FIRST_SEEN,
                DiscoveryEvent.created_at >= cutoff,
            )
            .limit(1)
        )
    ).first()
    return row[0] if row else None


async def _first_seen_announce_allowed(session: AsyncSession, source: str, *, first_seen_at: datetime | None = None) -> bool:
    """Flood cap: True when the rolling-window budget for STORE_FIRST_SEEN
    announcements still has room **for this source**. A source switching id
    schemes (every sid unknown at once) would otherwise mint thousands of
    "new software" events and notifications in a single crawl; suppressed
    rows take the hold path in _deferred_first_seen and announce once the
    burst subsides. The budget was global before v11: one source's burst
    starved every other source's first-seen announcements for the whole
    window, so the counter now joins StoreListing and filters by source.

    check-then-act atomicity: the SELECT ... FOR UPDATE on this source's
    SourceState row takes a row lock held until the caller's per-item
    commit, so on PostgreSQL the next contender re-counts only after the
    winner's event insert has committed (no double spend under the cap).
    SQLite ignores FOR UPDATE (the dialect drops the clause) and its
    single-writer model serializes runs anyway, so dev-database behavior
    is unchanged. A missing state row locks nothing and degrades to the
    plain count — callers always run after ensure_source_state, so this is
    a defensive fallback only.
    """
    cap = settings.first_seen_announce_window_cap
    if cap <= 0:
        return True
    await session.execute(
        select(SourceState.source).where(SourceState.source == source).with_for_update()
    )
    window = timedelta(minutes=max(1, settings.first_seen_announce_window_minutes))
    count = await session.scalar(
        select(func.count())
        .select_from(DiscoveryEvent)
        .join(StoreListing, StoreListing.id == DiscoveryEvent.listing_id)
        .where(
            StoreListing.source == source,
            DiscoveryEvent.event_type == EventType.STORE_FIRST_SEEN,
            DiscoveryEvent.created_at >= utcnow() - window,
        )
    )
    # Historical backfill cannot spend the entire source budget before a
    # genuinely recent listing arrives. Small test/operator caps keep their
    # exact semantics; with the normal cap reserve 10% for the last 24h.
    reserve = cap // 10 if first_seen_at and ensure_utc(first_seen_at) < utcnow() - timedelta(hours=24) else 0
    return (count or 0) < cap - reserve


async def _deferred_first_seen(
    session: AsyncSession,
    listing: StoreListing,
    snapshot: EvidenceSnapshot | None,
) -> tuple[bool, int]:
    """Announce STORE_FIRST_SEEN exactly once for a row that was first observed
    on a coarse list page (soft-404 gate: created silently, no detail proof)
    and has since become detail-verified.

    The announce-on-create path ran at row creation and can never run again,
    so the deferral promised by the creation gate ("the detail recheck lane
    grants detail_verified and announces on the next pass") has to be honored
    on the pass that observes the verified detail. Before this existed the
    announcement was lost forever: qihoo360's coarse-only catalog grew to 19k
    rows with zero STORE_FIRST_SEEN ever emitted (321 rows added 8/29, 319
    already detail-verified).

    Returns (created, notification_count): created is True when the event was
    newly emitted (callers surface status "new"); 0 notifications means no
    channels matched, which must still count as a created event.
    """
    if listing.source == "yingyongbao":
        return False, 0
    meta = dict(listing.raw_metadata or {})
    if meta.get("first_seen_announced"):
        return False, 0
    baseline = await session.scalar(
        select(SourceState.baseline_completed_at).where(SourceState.source == listing.source)
    )
    # Initialization-tail anchor: compare first_seen_at against the baseline
    # that stood when the row entered the catalog (pinned at creation), NOT
    # the current one. An operator baseline reset moves
    # baseline_completed_at forward; anchoring at creation keeps genuinely
    # new rows announceable across a reset, while rows born inside the
    # original walk (anchor None = pre-baseline init) stay suppressed.
    anchor = meta.get("first_seen_baseline")
    effective = baseline
    if anchor:
        try:
            effective = datetime.fromisoformat(str(anchor))
        except ValueError:
            effective = baseline
    # Deferred rows (first_seen_window_deferred) were born inside the init
    # tail, so their first_seen-vs-anchor comparison stays true forever; the
    # resume trigger is WALL-CLOCK closure of the window, checked before the
    # birth comparison would re-flag them.
    if meta.get("first_seen_window_deferred"):
        if effective is None or utcnow() <= ensure_utc(effective) + FIRST_SEEN_INIT_TAIL_WINDOW:
            return False, 0
    elif (
        effective is None
        or listing.first_seen_at is None
        or ensure_utc(listing.first_seen_at) <= ensure_utc(effective) + FIRST_SEEN_INIT_TAIL_WINDOW
    ):
        # Known product: first seen inside (or within the 48h window after) the
        # catalog walk that introduced it - the bulk import can span several
        # hours past the recorded baseline (list pages for the tail of the walk
        # land later), so rows first seen <= anchor + 48h are initialization
        # tail, NOT newly-discovered software. Mark it so the deferred path
        # never re-considers it. Without a baseline (and without a pinned
        # creation anchor) no row can be established as new.
        # 审计 D6（2026-10-09）：去掉 effective is not None 前提——baseline
        # 尚未闭合（effective is None）时同样打 deferred 而非永久 announced，
        # 断采/重置窗口内出生的真实新软件在闭合后可补播（墙钟门 + 去重 +
        # 洪泛帽仍然全部生效；flag 在 FIRST_SEEN_CONTROL_KEYS 里，变更 pass
        # 不会丢失）。
        if settings.first_seen_window_deferred and listing.first_seen_at is not None:
            listing.raw_metadata = {**meta, "first_seen_window_deferred": True}
        else:
            listing.raw_metadata = {**meta, "first_seen_announced": True}
        return False, 0
    already_announced = await session.scalar(
        select(DiscoveryEvent.id)
        .where(
            DiscoveryEvent.listing_id == listing.id,
            DiscoveryEvent.event_type == EventType.STORE_FIRST_SEEN,
        )
        .limit(1)
    )
    if already_announced:
        meta["first_seen_announced"] = True
        meta.pop("first_seen_hold", None)
        meta.pop("first_seen_window_deferred", None)
        listing.raw_metadata = meta
        return False, 0
    # 审计 D2：同产品多 sid 只播一次（命中即静默归档，不再重试）。
    duplicate_of = await _first_seen_duplicate_of(session, listing)
    if duplicate_of:
        meta["first_seen_announced"] = True
        meta["first_seen_duplicate_of"] = duplicate_of
        meta.pop("first_seen_hold", None)
        meta.pop("first_seen_window_deferred", None)
        listing.raw_metadata = meta
        logger.info(
            "first-seen duplicate suppressed %s:%s (canonical listing %s)",
            listing.source, listing.store_item_id, duplicate_of,
        )
        return False, 0
    if not await _first_seen_announce_allowed(session, listing.source, first_seen_at=listing.first_seen_at):
        # Burst in flight: stay on hold (no announce flag) so a later pass
        # retries. v11: hold rows re-offer ONLY on a detail-verified pass —
        # the detail-poll rotation guarantees one arrives — because a plain
        # list-page observation is exactly the weak evidence the soft-404
        # gate refused to announce on in the first place.
        listing.raw_metadata = {**meta, "first_seen_hold": True}
        logger.warning(
            "first-seen announcement flood-capped, holding %s:%s",
            listing.source, listing.store_item_id,
        )
        return False, 0
    meta["first_seen_announced"] = True
    meta.pop("first_seen_hold", None)
    meta.pop("first_seen_window_deferred", None)
    listing.raw_metadata = meta
    first_seen = DiscoveryEvent(
        listing_id=listing.id,
        event_type=EventType.STORE_FIRST_SEEN,
        old_version=None,
        new_version=listing.version_claimed,
        changed_fields=list(TRACKED_FIELDS),
        evidence_snapshot_id=snapshot.id if snapshot else None,
    )
    session.add(first_seen)
    return True, await enqueue_event_notifications(session, first_seen, listing, settings)


async def _persistence_first_seen(
    session: AsyncSession,
    listing: StoreListing,
    snapshot: EvidenceSnapshot | None,
) -> tuple[bool, int]:
    """tencent list-persistence first-seen evidence (P3, 2026-09-26 audit).

    A row born without detail proof (pc.qq.com answers soft-404 shells, and
    the dead-link flow nulls its link after two rounds) used to sit
    unannounced forever — real products (扣子, 豆包工作) among them. A row
    that is STILL on Tencent's own luban list `hours` after first_seen has
    survived the stray-id filter by construction: the walk itself is the
    evidence, so announce on list data. Everything expensive gates behind
    flag/timestamp checks with zero queries; rows that pass reach
    _deferred_first_seen, which re-validates the announce flag, the
    init-tail anchor, the existing-event check and the flood cap before
    creating anything. Junk that slips through is removable via
    SourceExclusion (excluded ids count as known and never re-enter).
    """
    hours = settings.tencent_first_seen_list_persistence_hours
    if listing.source != "tencent" or hours <= 0:
        return False, 0
    meta = listing.raw_metadata or {}
    if meta.get("first_seen_announced"):
        return False, 0
    # 审计 D16（2026-10-09）：window_deferred 行不再在此被拒——它是
    # _deferred_first_seen 的墙钟门的输入，而腾讯死链行永远等不到
    # detail-verified pass（详情页两轮软 404 后 URL 被置空），持久化
    # 通道是它们唯一的补播路径。放行后仍由 _deferred_first_seen 的
    # first_seen_window_deferred 分支按墙钟判定是否到点。
    if listing.first_seen_at is None:
        return False, 0
    if utcnow() - ensure_utc(listing.first_seen_at) < timedelta(hours=hours):
        return False, 0
    # 审计 D1（2026-10-09）：luban 列表永不下架死 id（实测 1,118 条死链
    # 至今全部仍在列表上），"列表存续"对死 id 无鉴别力——旧逻辑因此让
    # 25% 的新软件播报在播报当时已是死链。默认静默建档（置 announced
    # 阻止重试，不占 feed）；tencent_announce_dead_first_seen=True 时
    # 仍播报（事件 changed_fields 附 detail_url_state 供前端标注）。
    dead_confirmed = bool(meta.get("tencent_dead_detail")) and not listing.detail_url
    if dead_confirmed and not settings.tencent_announce_dead_first_seen:
        meta["first_seen_announced"] = True
        meta.pop("first_seen_hold", None)
        meta["first_seen_dead_silenced_at"] = utcnow().isoformat()
        listing.raw_metadata = meta
        return False, 0
    # Init-tail rows (born inside the baseline walk) stay silent: their
    # creation-time anchor classifies them as catalog bulk, not new
    # software — re-offering the 1,104-row backlog would be a flood, not a
    # feature. The check mirrors _deferred_first_seen's birth comparison so
    # the delegation below can only ever reach the announce path.
    anchor = meta.get("first_seen_baseline")
    if anchor:
        try:
            effective = datetime.fromisoformat(str(anchor))
        except ValueError:
            effective = None
        if (
            effective is not None
            and ensure_utc(listing.first_seen_at) <= ensure_utc(effective) + FIRST_SEEN_INIT_TAIL_WINDOW
        ):
            return False, 0
    return await _deferred_first_seen(session, listing, snapshot)


def _restore_rotation_stamp_after_bump_clear(listing: StoreListing, now: datetime, verified: bool) -> None:
    """Un-pin the rotation head when a held bump is consumed without re-arming.

    Arming a candidate pins the row at the head of the detail rotation
    (DETAIL_RECHECK_ASAP) so the next poll confirms it fast. When the candidate
    is instead cancelled/expired/rolled back and this pass carried no detail
    proof, the pin outlives its purpose: the row keeps winning poll slots long
    after the bump is gone. A verified pass already stamped `now` further up,
    and the re-arm path re-pins deliberately — both are no-ops here.
    """
    if verified or ensure_utc(listing.detail_verified_at) != DETAIL_RECHECK_ASAP:
        return
    listing.detail_verified_at = now


async def _store_observation_snapshot(
    session: AsyncSession,
    *,
    item: CollectedItem,
    body: bytes,
    url: str | None,
    status: int | None,
    content_type: str | None,
    headers: dict[str, str],
    listing: StoreListing,
) -> EvidenceSnapshot:
    normalized_content_type = (content_type or "").lower()
    suffix = ".txt" if normalized_content_type.startswith("text/plain") else ".json" if "json" in normalized_content_type else ".html"
    stored = store_snapshot(item.source, body, suffix=suffix)
    snapshot = await session.scalar(select(EvidenceSnapshot).where(EvidenceSnapshot.sha256 == stored.sha256))
    if snapshot is None:
        snapshot = EvidenceSnapshot(
            listing_id=listing.id,
            source=item.source,
            url=url or item.detail_url or "unknown://",
            fetched_at=utcnow(),
            http_status=status,
            content_type=content_type,
            etag=headers.get("etag"),
            last_modified=headers.get("last-modified"),
            sha256=stored.sha256,
            storage_path=stored.path,
            response_headers={
                key: value
                for key, value in headers.items()
                if key.lower() in {"etag", "last-modified", "content-type", "date", "cache-control"}
            },
        )
        session.add(snapshot)
        await session.flush()
    elif snapshot.listing_id is None:
        snapshot.listing_id = listing.id
    return snapshot


async def _version_observation_snapshot(
    session: AsyncSession,
    *,
    item: CollectedItem,
    listing: StoreListing,
    primary_snapshot: EvidenceSnapshot | None,
) -> EvidenceSnapshot | None:
    if item.source != "tencent":
        return primary_snapshot
    if item.list_evidence_body is None:
        if not item.raw_metadata.get("tencent_detail_observed"):
            return primary_snapshot
        return None
    if item.evidence_body and item.evidence_body == item.list_evidence_body:
        return primary_snapshot
    return await _store_observation_snapshot(
        session,
        item=item,
        body=item.list_evidence_body,
        url=item.list_evidence_url,
        status=item.list_evidence_status,
        content_type=item.list_evidence_content_type,
        headers=item.list_evidence_headers,
        listing=listing,
    )


async def _record_version_observation(
    session: AsyncSession,
    *,
    item: CollectedItem,
    listing: StoreListing,
    observed_version: str | None,
    channel: str,
    snapshot: EvidenceSnapshot | None,
    crawl_run_id: str | None = None,
    http_status: int | None = None,
    parser_available: bool | None = None,
    candidate: VersionChangeCandidate | None = None,
    metadata: dict[str, Any] | None = None,
) -> TencentVersionObservation:
    """Persist an auditable list/detail version observation.

    This is deliberately additive: the legacy listing/event columns remain the
    compatibility surface while strict Tencent mode gets a complete evidence
    trail and can distinguish list/detail conflicts.
    """
    observation: TencentVersionObservation = TencentVersionObservation(
        source=item.source,
        listing_id=listing.id,
        software_id=listing.software_id,
        crawl_run_id=crawl_run_id,
        channel=channel,
        observed_version=clean_version(observed_version),
        observed_at=utcnow(),
        http_status=http_status,
        evidence_snapshot_id=snapshot.id if snapshot else None,
        parser_available=parser_available,
        metadata_json=metadata or {},
    )
    session.add(observation)
    await session.flush()
    if candidate is not None:
        observation.candidate_id = candidate.id
    return observation


async def _resolve_tencent_candidate_on_rollback(
    session: AsyncSession,
    listing: StoreListing,
    item: CollectedItem,
    *,
    crawl_run_id: str | None,
    snapshot: EvidenceSnapshot | None,
    skip_candidate_id: str | None = None,
) -> None:
    """Close a pending Tencent candidate when a detail pass returns to old.

    审计 D20/S6：skip_candidate_id 用于跳过本 pass 刚记录的候选——同一
    pass 的同一次 detail 证据不应在 record 之后又经 resolver 二次写入
    observation 并翻转其状态（噪声 + resolved_at 反复刷新）。"""
    if not item.raw_metadata.get("tencent_detail_observed"):
        return
    detail_version = clean_version(item.raw_metadata.get("tencent_detail_version"))
    list_version = clean_version(item.raw_metadata.get("tencent_list_version"))
    if not detail_version or not _same_release(detail_version, listing.version_claimed):
        return
    candidates = (
        await session.scalars(
            select(VersionChangeCandidate)
            .where(
                VersionChangeCandidate.listing_id == listing.id,
                VersionChangeCandidate.status.in_(["pending", "conflict"]),
            )
        )
    ).all()
    for candidate in candidates:
        if candidate.candidate_version == detail_version:
            continue
        if skip_candidate_id and candidate.id == skip_candidate_id:
            continue
        candidate.status = "rolled_back" if not _is_upgrade(list_version, detail_version) else "conflict"
        candidate.resolved_at = utcnow()
        candidate.resolution_reason = (
            "detail_returned_to_trusted_version"
            if candidate.status == "rolled_back"
            else "list_detail_conflict_persists"
        )
        observation = await _record_version_observation(
            session,
            item=item,
            listing=listing,
            observed_version=detail_version,
            channel="detail",
            snapshot=snapshot,
            crawl_run_id=crawl_run_id,
            http_status=item.evidence_status,
            parser_available=True,
            candidate=candidate,
            metadata={"resolution_reason": candidate.resolution_reason},
        )
        candidate.last_observation_id = observation.id


async def _record_tencent_candidate(
    session: AsyncSession,
    *,
    item: CollectedItem,
    listing: StoreListing,
    old_version: str | None,
    candidate_version: str,
    list_version: str | None,
    list_observed: bool,
    list_snapshot: EvidenceSnapshot | None,
    detail_snapshot: EvidenceSnapshot | None,
    crawl_run_id: str | None = None,
) -> tuple[VersionChangeCandidate, bool]:
    """Record one Tencent candidate and return (candidate, confirmed_now).

    A candidate is confirmed only after a detail-backed observation from a
    different crawl run. Explicit detail disagreement marks it conflict and
    leaves StoreListing.version_claimed untouched.
    """
    now = utcnow()
    candidate = await session.scalar(
        select(VersionChangeCandidate)
        .where(
            VersionChangeCandidate.source == item.source,
            VersionChangeCandidate.listing_id == listing.id,
            VersionChangeCandidate.candidate_version == candidate_version,
            VersionChangeCandidate.status.in_(["pending", "conflict"]),
        )
        .order_by(VersionChangeCandidate.first_observed_at.desc())
        .limit(1)
    )
    if candidate is not None and now - ensure_utc(candidate.first_observed_at) > VERSION_BUMP_WINDOW:
        candidate.status = "expired"
        candidate.resolution_reason = "confirmation_window_expired"
        candidate.resolved_at = now
        candidate = None
    if candidate is None:
        candidate = VersionChangeCandidate(
            source=item.source,
            listing_id=listing.id,
            software_id=listing.software_id,
            old_version=old_version,
            candidate_version=candidate_version,
            status="pending",
            first_observed_at=now,
            last_observed_at=now,
            first_crawl_run_id=crawl_run_id,
        )
        session.add(candidate)
        await session.flush()
    candidate.last_observed_at = now
    candidate.last_crawl_run_id = crawl_run_id
    candidate.observation_count = int(candidate.observation_count or 0) + 1
    if list_observed:
        list_observation = await _record_version_observation(
            session,
            item=item,
            listing=listing,
            observed_version=list_version,
            channel="list",
            snapshot=list_snapshot,
            crawl_run_id=crawl_run_id,
            http_status=item.list_evidence_status,
            parser_available=True,
            candidate=candidate,
            metadata={"candidate_version": candidate_version},
        )
        candidate.first_observation_id = candidate.first_observation_id or list_observation.id
        candidate.last_observation_id = list_observation.id

    detail_version = clean_version(item.raw_metadata.get("tencent_detail_version"))
    list_version = clean_version(list_version)
    list_is_upgrade = _is_upgrade(list_version, old_version)
    detail_is_upgrade = _is_upgrade(detail_version, old_version)
    detail_available = bool(item.raw_metadata.get("tencent_detail_observed"))
    channels_conflict = bool(
        detail_available
        and list_is_upgrade
        and list_version
        and detail_version
        and not _versions_same_or_coarse(list_version, detail_version)
    )
    if channels_conflict or (detail_available and list_is_upgrade and not detail_is_upgrade):
        if not list_is_upgrade and detail_version and _same_release(detail_version, old_version):
            candidate.status = "rolled_back"
            candidate.resolution_reason = "detail_returned_to_trusted_version"
        else:
            candidate.status = "conflict"
            candidate.resolution_reason = "detail_version_disagrees_with_list_candidate"
        candidate.conflict_count = int(candidate.conflict_count or 0) + 1
        candidate.resolved_at = now
        candidate.pending_since = candidate.pending_since or now
        candidate.matching_detail_count = 0
        candidate.first_matching_detail_run_id = None
        candidate.last_matching_detail_run_id = None
        if detail_available:
            candidate.detail_observation_count = int(candidate.detail_observation_count or 0) + 1
            detail_observation = await _record_version_observation(
                session,
                item=item,
                listing=listing,
                observed_version=detail_version,
                channel="detail",
                snapshot=detail_snapshot,
                crawl_run_id=crawl_run_id,
                http_status=item.evidence_status,
                parser_available=bool(detail_version),
                candidate=candidate,
                metadata={"candidate_version": candidate_version, "conflict": True},
            )
            candidate.last_observation_id = detail_observation.id
        return candidate, False

    if detail_available and detail_version:
        candidate.detail_observation_count = int(candidate.detail_observation_count or 0) + 1
        detail_observation = await _record_version_observation(
            session,
            item=item,
            listing=listing,
            observed_version=detail_version,
            channel="detail",
            snapshot=detail_snapshot,
            crawl_run_id=crawl_run_id,
            http_status=item.evidence_status,
            parser_available=True,
            candidate=candidate,
            metadata={"candidate_version": candidate_version},
        )
        candidate.last_observation_id = detail_observation.id
        if not _versions_same_or_coarse(detail_version, candidate_version):
            candidate.status = "conflict"
            candidate.conflict_count = int(candidate.conflict_count or 0) + 1
            candidate.resolution_reason = "detail_version_disagrees_with_list_candidate"
            candidate.resolved_at = now
            candidate.pending_since = candidate.pending_since or now
            candidate.matching_detail_count = 0
            candidate.first_matching_detail_run_id = None
            candidate.last_matching_detail_run_id = None
            return candidate, False
        candidate.status = "pending"
        candidate.pending_since = candidate.pending_since or now
        if candidate.last_matching_detail_run_id != crawl_run_id:
            candidate.matching_detail_count = int(candidate.matching_detail_count or 0) + 1
            if candidate.matching_detail_count == 1:
                candidate.first_matching_detail_run_id = crawl_run_id
            candidate.last_matching_detail_run_id = crawl_run_id
        if (
            candidate.matching_detail_count >= 2
            and candidate.first_matching_detail_run_id
            and candidate.last_matching_detail_run_id
            and candidate.first_matching_detail_run_id != candidate.last_matching_detail_run_id
        ):
            candidate.status = "confirmed"
            candidate.confirmed_at = now
            candidate.resolved_at = now
            candidate.resolution_reason = "detail_confirmed_across_crawl_runs"
            candidate.confirmation_observation_id = detail_observation.id
            # A software may have several Tencent listings. Keep this listing's
            # observations, but emit only one software-level release event for
            # an entity and target version.
            sibling_candidate = await session.scalar(
                select(VersionChangeCandidate.id)
                .where(
                    VersionChangeCandidate.source == item.source,
                    VersionChangeCandidate.software_id == listing.software_id,
                    VersionChangeCandidate.candidate_version == candidate_version,
                    VersionChangeCandidate.status == "confirmed",
                    VersionChangeCandidate.id != candidate.id,
                )
                .limit(1)
            )
            # 审计 D20：sibling 去重事件加 90 天窗——同版本隔年 re-release
            # 不再被永久去重（无时间界的存在性检查会吞掉合法的重新上架/升级）。
            sibling_event = await session.scalar(
                select(DiscoveryEvent.id)
                .join(StoreListing, StoreListing.id == DiscoveryEvent.listing_id)
                .where(
                    DiscoveryEvent.event_type == EventType.STORE_VERSION_CHANGED,
                    StoreListing.source == item.source,
                    StoreListing.software_id == listing.software_id,
                    StoreListing.id != listing.id,
                    DiscoveryEvent.new_version == candidate_version,
                    DiscoveryEvent.created_at >= now - timedelta(days=90),
                )
                .limit(1)
            )
            if listing.software_id and (sibling_candidate or sibling_event):
                candidate.status = "deduplicated"
                candidate.resolution_reason = "same_software_release_already_confirmed"
                return candidate, False
            return candidate, True
    elif list_is_upgrade:
        candidate.status = "pending"
        candidate.pending_since = candidate.pending_since or now
        candidate.resolution_reason = "awaiting_detail_confirmation"
    return candidate, False
async def _upsert_item(
    session: AsyncSession,
    item: CollectedItem,
    notify: bool,
    *,
    confirm_client: httpx.AsyncClient | None = None,
    collector: object | None = None,
    crawl_run_id: str | None = None,
) -> UpsertOutcome:
    # Final write barrier also drops observations fetched before a pause.
    if item.source == "yingyongbao" and settings.yingyongbao_manual_import_only:
        return UpsertOutcome("unchanged")
    now = utcnow()
    payload = _item_payload(item)
    # Display-bracket hygiene: adopt the clean list-API spelling before
    # fingerprinting so the stored fingerprint reflects it and stays stable
    # once a decorated row has healed.
    sanitized_name = strip_display_brackets(payload["name"])
    if sanitized_name:
        payload["name"] = sanitized_name
        payload["normalized_name"] = normalize_name(sanitized_name)
    if payload["version_claimed"]:
        payload["version_claimed"] = payload["version_claimed"].strip()
    listing_query = select(StoreListing).where(
        StoreListing.source == item.source,
        StoreListing.store_item_id == item.store_item_id,
    )
    if item.source == 'yingyongbao':
        # A long-lived collector session may still hold an identity loaded
        # before an operator import. Refresh under the row lock before using
        # versions or metadata, and retain the lock until the per-item commit.
        listing_query = listing_query.with_for_update().execution_options(populate_existing=True)
    listing = await session.scalar(listing_query)
    fingerprint = stable_fingerprint(_fingerprint_view(payload, listing))

    snapshot: EvidenceSnapshot | None = None
    if item.evidence_body is not None:
        content_type = (item.evidence_content_type or "").lower()
        suffix = ".txt" if content_type.startswith("text/plain") else ".json" if "json" in content_type else ".html"
        stored = store_snapshot(
            item.source,
            item.evidence_body,
            suffix=suffix,
        )
        snapshot = await session.scalar(select(EvidenceSnapshot).where(EvidenceSnapshot.sha256 == stored.sha256))
        if snapshot is None:
            snapshot = EvidenceSnapshot(
                source=item.source,
                url=item.evidence_url or item.detail_url or "unknown://",
                fetched_at=now,
                http_status=item.evidence_status,
                content_type=item.evidence_content_type,
                etag=item.evidence_headers.get("etag"),
                last_modified=item.evidence_headers.get("last-modified"),
                sha256=stored.sha256,
                storage_path=stored.path,
                response_headers={
                    key: value
                    for key, value in item.evidence_headers.items()
                    if key.lower() in {"etag", "last-modified", "content-type", "date", "cache-control"}
                },
            )
            session.add(snapshot)
            await session.flush()

    if listing is None:
        software = await resolve_or_create_software(
            session,
            # A blanked (not-observed) payload carries no name. The workbook
            # walk never blanks unknown ids, so this edge should not occur —
            # guard it anyway: canonical_name is NOT NULL.
            name=payload["name"] or item.store_item_id,
            publisher=payload["publisher_claimed"],
        )
        baseline = await session.scalar(
            select(SourceState.baseline_completed_at).where(SourceState.source == item.source)
        )
        listing = StoreListing(
            **payload,
            software_id=software.id,
            content_fingerprint=fingerprint,
            first_seen_at=now,
            last_seen_at=now,
            is_active=True,
        )
        # Pin the baseline standing at creation time: the init-tail guards
        # (here and in _deferred_first_seen) compare against THIS value, so a
        # later operator baseline reset cannot retroactively reclassify a
        # genuinely new row as initialization tail.
        listing.raw_metadata = {
            **listing.raw_metadata,
            "first_seen_baseline": ensure_utc(baseline).isoformat() if baseline else None,
        }
        if (
            baseline is not None
            and settings.first_seen_window_deferred
            and ensure_utc(now) <= ensure_utc(baseline) + FIRST_SEEN_INIT_TAIL_WINDOW
        ):
            # Opt-in (first_seen_window_deferred): a row born inside the
            # init-tail window is flagged re-considerable at birth. Coarse
            # soft-404 creations never reach the detail-verified init-tail
            # guard below, so without this the flag would only land on the
            # first post-closure verified pass, delaying the announcement by
            # one poll rotation.
            listing.raw_metadata["first_seen_window_deferred"] = True
        if item.raw_metadata.get("detail_verified"):
            listing.detail_verified_at = now
        if item.raw_metadata.get(BACKOFF_MARKER) or item.raw_metadata.get("detail_verified"):
            # A brand-new id whose fallback already hit the 403 wall starts
            # backed off immediately instead of re-entering the next rotation.
            _apply_detail_backoff(listing, item)
        session.add(listing)
        await session.flush()
        if item.raw_metadata.get("detail_verified") and item.source == "tencent":
            list_snapshot = await _version_observation_snapshot(
                session, item=item, listing=listing, primary_snapshot=snapshot
            )
            detail_snapshot = snapshot if item.raw_metadata.get("tencent_detail_observed") else None
            detail_version = clean_version(item.raw_metadata.get("tencent_detail_version"))
            seed_version = clean_version(item.raw_metadata.get("tencent_list_version"))
            if seed_version:
                await _record_version_observation(
                    session,
                    item=item,
                    listing=listing,
                    observed_version=seed_version,
                    channel="list",
                    snapshot=list_snapshot,
                    crawl_run_id=crawl_run_id,
                    http_status=item.list_evidence_status,
                    parser_available=True,
                    metadata={"baseline_seed": True},
                )
            if detail_version:
                await _record_version_observation(
                    session,
                    item=item,
                    listing=listing,
                    observed_version=detail_version,
                    channel="detail",
                    snapshot=detail_snapshot,
                    crawl_run_id=crawl_run_id,
                    http_status=item.evidence_status,
                    parser_available=True,
                    metadata={"baseline_seed": True},
                )
            # Baseline rows seed trusted inventory only; they do not announce
            # historical release changes or become candidate notifications.
        if item.source == "yingyongbao":
            listing.raw_metadata = {**listing.raw_metadata, "first_seen_announced": True}
            await session.flush()
            return UpsertOutcome("new")
        if not notify:
            # 审计 D6（2026-10-09）：baseline 未闭合期间的建行同样要打 hold——
            # 旧代码在这里裸 return，行不在追补机制的考虑人口里，闭合后永远
            # 静默（09-10~09-13 断采窗口的真实新软件即此损失）。锚点已在
            # 上方按创建时基线钉好；hold 行由 D18 的 notify 门保证只在
            # baseline 闭合后播报。verified 行同样打 hold：它们要在 notify
            # 开启后的下一 pass 正常播报，追补函数按锚点/去重/洪泛帽独立判定。
            listing.raw_metadata = {**listing.raw_metadata, "first_seen_hold": True}
            await session.flush()
            return UpsertOutcome("new")
        # Soft-404 guard: a listing observed only on a coarse list page carries
        # no detail-page proof. Stray/backfilled IDs (e.g. tencent list API
        # handing out never-published side IDs) would otherwise flood the
        # "new software" feed with entries whose detail pages 404. Require a
        # verified detail fetch before announcing STORE_FIRST_SEEN; the detail
        # recheck lane grants `detail_verified` and announces on the next pass.
        if not item.raw_metadata.get("detail_verified"):
            listing.is_active = True
            listing.detail_verified_at = None
            # Stamp the row as a first-seen CANDIDATE instead of leaving it
            # flag-less limbo: hold rows are the only population the
            # list-persistence re-offer (tencent) and the detail-verified
            # re-offer (_deferred_first_seen) ever consider, so the extra
            # announce bookkeeping never touches the healthy catalog.
            listing.raw_metadata = {**listing.raw_metadata, "first_seen_hold": True}
            await session.flush()
            return UpsertOutcome("new")
        # Initialization-tail guard (mirrors _deferred_first_seen): a row first
        # observed within 48h of the source baseline is bulk-init content, NOT a
        # newly-discovered product — even when it enters the catalog already
        # detail-verified (a first walk/catalog import can legitimately surface
        # store-backed ids nobody saw before). Without this an import or a fresh
        # walk before the window closes floods the feed with first-seen events.
        if (
            baseline is not None
            and ensure_utc(listing.first_seen_at) is not None
            and ensure_utc(listing.first_seen_at) <= ensure_utc(baseline) + FIRST_SEEN_INIT_TAIL_WINDOW
        ):
            if settings.first_seen_window_deferred:
                # Opt-in: mark re-considerable instead of silent-forever; the
                # first detail-verified pass after the wall clock passes the
                # window completes the announcement via _deferred_first_seen.
                listing.raw_metadata = {**listing.raw_metadata, "first_seen_window_deferred": True}
            else:
                listing.raw_metadata = {**listing.raw_metadata, "first_seen_announced": True}
            await session.flush()
            return UpsertOutcome("new")
        # 审计 D2：创建路径同样跨 sid 去重——同产品多 sid 并发进入目录时
        # 只让第一个（detail-verified 的）播报，后续静默归档。
        duplicate_of = await _first_seen_duplicate_of(session, listing)
        if duplicate_of:
            listing.raw_metadata = {
                **listing.raw_metadata,
                "first_seen_announced": True,
                "first_seen_duplicate_of": duplicate_of,
            }
            logger.info(
                "first-seen duplicate suppressed %s:%s (canonical listing %s)",
                listing.source, listing.store_item_id, duplicate_of,
            )
            await session.flush()
            return UpsertOutcome("new")
        if not await _first_seen_announce_allowed(session, item.source, first_seen_at=listing.first_seen_at):
            # Flood cap (id-scheme change, mass known-id mismatch): create the
            # row silently and mark it on hold; _deferred_first_seen retries
            # the announcement once the window budget frees up (with detail
            # evidence only, see the re-offer conditions below).
            listing.raw_metadata = {**listing.raw_metadata, "first_seen_hold": True}
            logger.warning(
                "first-seen announcement flood-capped, holding new row %s:%s",
                listing.source, listing.store_item_id,
            )
            await session.flush()
            return UpsertOutcome("new")
        event = DiscoveryEvent(
            listing_id=listing.id,
            event_type=EventType.STORE_FIRST_SEEN,
            old_version=None,
            new_version=listing.version_claimed,
            changed_fields=list(TRACKED_FIELDS),
            evidence_snapshot_id=snapshot.id if snapshot else None,
        )
        session.add(event)
        await session.flush()
        notification_count = await enqueue_event_notifications(session, event, listing, settings)
        return UpsertOutcome("new", notification_count)

    if snapshot and snapshot.listing_id is None:
        snapshot.listing_id = listing.id

    listing.last_seen_at = now
    # Capture the PREVIOUS run's stamps before the merge below overwrites
    # them with the fresh ones: microsoft's 404×2 delisting and qihoo360's
    # dead-link two-round confirmation both key on the stored side.
    previous_msstore_404 = (listing.raw_metadata or {}).get("msstore_404")
    previous_qihoo360_dead_link = (listing.raw_metadata or {}).get("qihoo360_dead_link")
    previous_tencent_dead_detail = (listing.raw_metadata or {}).get("tencent_dead_detail")
    # Control stamps (detail_error / msstore_404 / detail_verified) are
    # fingerprint-excluded; persist them BEFORE the fast path so a blanked
    # pass that changes nothing still records the stamp the delisting
    # confirmation needs (and no longer drops a fresh detail_error on an
    # otherwise-unchanged row). The later full merge is idempotent.
    incoming_meta = item.raw_metadata or {}
    if incoming_meta:
        current = listing.raw_metadata or {}
        corrected_controls = {
            key: value for key, value in current.items()
            if key in {'manual_huajun_mappings', 'mapping_revision', 'manual_mapping_status',
                       'manual_daily_check', 'manual_daily_version_baseline', 'manual_version_baseline', 'manual_discovery', 'manual_discovery_baseline', 'first_seen_announced'}
        } if listing.source == 'yingyongbao' else {}
        listing.raw_metadata = {**current, **incoming_meta, **corrected_controls}
    # Verified delisting (microsoft flow): the canonical detail page answered
    # 404 in TWO consecutive runs (previous_msstore_404 from the stored
    # raw_metadata, fresh stamp on the item). One 404 is never enough — CDNs
    # hiccup. Deactivate + record 疑似下架; a later detail-verified
    # enrichment resurrects via the dormant guard below.
    if (
        item.raw_metadata.get("msstore_404")
        and previous_msstore_404
        and listing.is_active
    ):
        # 行内状态变化无条件（下架事实与通知解耦）；事件 + 通知整体受 notify
        # 基线门约束，与 version_changed 路径语义对齐：baseline 未闭合（首轮
        # 建目录 / PARTIAL 截断 / reset 后）期间绝不外发，否则首次爬取就在
        # 404×2 上对一批从未通知过其存活的目录行广播"疑似下架"。
        listing.is_active = False
        listing.pending_version_bump = None
        notification_count = 0
        if notify:
            delist_event = DiscoveryEvent(
                listing_id=listing.id,
                event_type=EventType.STORE_DISAPPEARED,
                old_version=listing.version_claimed,
                new_version=listing.version_claimed,
                changed_fields=["is_active"],
            )
            session.add(delist_event)
            await session.flush()
            notification_count = await enqueue_event_notifications(session, delist_event, listing, settings)
        logger.info(
            "verified 404 delisting %s:%s (%s)", listing.source, listing.store_item_id, listing.name
        )
        return UpsertOutcome("changed", notification_count)
    # Dead link (qihoo360 flow): 软 404 需连续两轮才置空（对齐 microsoft
    # 404×2 口径），单轮只落戳，页面改版/精简的误杀从永久冻结变为自愈。
    # 连续两轮确认后才 null detail_url：poll 查询随即将该行排除，后续爬取
    # 不再在死 id 上反复烧预算（死链接永远不会 verify，否则每轮都霸占
    # nulls-first 轮转的头部）。行本身保留；页面真恢复时由
    # recover_dead_detail_links 还原链接，新鲜验证也会在快路径清掉旧戳。
    if (
        item.raw_metadata.get("qihoo360_dead_link")
        and previous_qihoo360_dead_link
        and listing.detail_url
    ):
        listing.detail_url = None
    # Dead detail (tencent flow): pc.qq.com answers dead ids with an HTTP 200
    # shell (<title>404</title>), so those rows never verify and — sitting at
    # the nulls-first head of the strict-FIFO detail rotation — were re-fetched
    # EVERY run forever (1,104 rows measured 2026-09-26, ~46% of the per-run
    # detail budget burned on the same 158-byte error pages). 软 404 需连续两轮
    # 才置空（对齐 qihoo360 口径），单轮只落戳；行本身保留，页面恢复由
    # recover_dead_detail_links 重探还原，新鲜验证也会在快路径清掉旧戳。
    if (
        item.raw_metadata.get("tencent_dead_detail")
        and previous_tencent_dead_detail
        and listing.detail_url
    ):
        listing.detail_url = None
    # Soft-404 guard for ghost rows: a listing previously deactivated via a
    # verified 404 must not resurrect on list-page evidence alone. It stays
    # dormant until a real detail fetch (detail_verified) confirms the page is
    # live again, at which point the normal upsert path below reactivates it.
    if not listing.is_active and not item.raw_metadata.get("detail_verified"):
        await session.flush()
        return UpsertOutcome("unchanged")
    listing.is_active = True
    if listing.content_fingerprint == fingerprint:
        verified = bool(item.raw_metadata.get("detail_verified"))
        candidate_recorded = None  # 审计 D20/S6：本 pass 是否刚记录过候选
        if item.source == "tencent" and str(getattr(settings, "tencent_version_decision_mode", "legacy")).casefold() in {"shadow", "strict"}:
            list_version = clean_version(item.raw_metadata.get("tencent_list_version"))
            if _is_upgrade(list_version, listing.version_claimed) and item.raw_metadata.get("tencent_detail_observed"):
                list_snapshot = await _version_observation_snapshot(
                    session, item=item, listing=listing, primary_snapshot=snapshot
                )
                candidate_recorded, _ = await _record_tencent_candidate(
                    session,
                    item=item,
                    listing=listing,
                    old_version=listing.version_claimed,
                    candidate_version=list_version,
                    list_version=list_version,
                    list_observed=bool(item.list_evidence_body),
                    list_snapshot=list_snapshot,
                    detail_snapshot=snapshot,
                    crawl_run_id=crawl_run_id,
                )
            await _resolve_tencent_candidate_on_rollback(
                session, listing, item, crawl_run_id=crawl_run_id, snapshot=snapshot,
                # 审计 D20/S6：本 pass 刚记录的候选不再经 resolver 二次写观测。
                skip_candidate_id=getattr(candidate_recorded, "id", None),
            )
        if verified:
            listing.detail_verified_at = now
            # A fresh live detail fetch proves a previously cleared store page
            # is back. Heal the link here instead of leaving it for the daily
            # recovery sweep: otherwise every successful verification of a
            # cleared row still leaves detail_url=None in the API.
            if not listing.detail_url and item.detail_url:
                listing.detail_url = item.detail_url
            # 新鲜验证即证明旧戳过期：健康的验证轮必须抹掉历史 404/死链戳
            # （microsoft/qihoo360/tencent）以及上一轮的 detail_error，否则
            # 非连续的 404 会被误读为连续两轮并触发错误下架，UI 也会一直
            # 挂着过期的“详情页异常”。JSON 列原地 pop 不会被标记 dirty，
            # 必须整体重赋值才会落库。
            stale_dead_stamps = {
                key
                for key in ("msstore_404", "qihoo360_dead_link", "tencent_dead_detail", "detail_error")
                if listing.raw_metadata and key in listing.raw_metadata
            }
            if stale_dead_stamps:
                listing.raw_metadata = {
                    key: value
                    for key, value in listing.raw_metadata.items()
                    if key not in stale_dead_stamps
                }
        if item.raw_metadata.get(BACKOFF_MARKER) or verified:
            # 403 this run on an otherwise-unchanged row escalates even on
            # the fast path; a verified pass clears stale backoff state
            # (no-op when the row never had any).
            _apply_detail_backoff(listing, item)
        # v11: hold rows wait for a detail-verified pass to complete the
        # deferred announcement — a coarse list-page pass heals nothing here
        # (only the `verified` healing above stays on this fast path).
        # 审计 D18：baseline 未闭合（notify=False）期间不推进播报状态——
        # hold/deferred 标记保持原样，闭合后的下一 pass 会重新走到这里。
        # 追补函数的标记副作用（announced/去重/死链静默）也一并跳过。
        if verified and notify:
            announced, announced_notifications = await _deferred_first_seen(session, listing, snapshot)
            if announced:
                await session.flush()
                return UpsertOutcome("new", announced_notifications)
        elif not verified and notify:
            # tencent list-persistence: a held row still on the luban list
            # past the persistence window announces on list evidence (see
            # _persistence_first_seen for the zero-query gate).
            announced, announced_notifications = await _persistence_first_seen(session, listing, snapshot)
            if announced:
                await session.flush()
                return UpsertOutcome("new", announced_notifications)
        # Anti-flap housekeeping: the listing returned to the pre-bump build
        # during the confirmation window -> the rollback completed, drop the
        # held candidate (already invisible on the value/fingerprint level).
        #
        # The test must read the OBSERVED version, not the stored one: while a
        # bump is held the stored value IS the pre-bump build by construction,
        # so testing it would cancel the candidate on any repeat observation —
        # including a coarse list payload that says nothing about the build.
        bump_here = listing.pending_version_bump or {}
        observed_version = payload["version_claimed"]
        # 审计 D19：粗粒度列表版本（7.1）与锚定全量构建（7.1.0.123）视为同一
        # 回滚证据，裸 == 会漏消费候选并使其反复 arm→drop→re-arm。
        # 审计 D19：回滚消费用精确 release 等值（_same_release）——粗粒度前缀
        # （7.1 vs 7.1.0.123）不携带 build 信息，不构成回滚证据（见
        # test_coarse_list_observations_do_not_cancel_held_bump）。
        if bump_here and observed_version and _same_release(observed_version, bump_here.get("old")):
            listing.pending_version_bump = None
            _restore_rotation_stamp_after_bump_clear(listing, now, verified)
        await session.flush()
        return UpsertOutcome("unchanged")

    # Triggered confirmation: when the coarse list version changed (or a coarse
    # value tried to overwrite a full build), fetch the detail page right now
    # and use the full build for the event, instead of emitting a lossy
    # 6.5.5.22 -> 7.2 or waiting up to the full poll rotation (~30h).
    payload_version = payload["version_claimed"]
    old_version = listing.version_claimed
    if (
        payload_version
        and old_version
        and payload_version != old_version
        and _version_segments(payload_version) <= 2
        and confirm_client is not None
        and collector is not None
    ):
        # Preserve the list response before replacing the primary evidence with
        # the triggered detail response.
        if item.list_evidence_body is None and item.evidence_body is not None:
            item.list_evidence_body = item.evidence_body
            item.list_evidence_status = item.evidence_status
            item.list_evidence_content_type = item.evidence_content_type
            item.list_evidence_headers = dict(item.evidence_headers)
            item.list_evidence_url = item.evidence_url
        confirmed_result = await _confirm_detail_version(
            confirm_client,
            collector,
            listing,
            include_response=True,
        )
        confirmed, confirmed_response = confirmed_result if isinstance(confirmed_result, tuple) else (confirmed_result, None)
        if confirmed_response is not None:
            item.raw_metadata["tencent_detail_observed"] = True
            item.raw_metadata["tencent_detail_version"] = confirmed
            item.evidence_body = confirmed_response.content
            item.evidence_status = confirmed_response.status_code
            item.evidence_content_type = confirmed_response.headers.get("content-type")
            item.evidence_headers = dict(confirmed_response.headers)
            item.evidence_url = str(confirmed_response.url)
            if confirmed_response.status_code == 200 and confirmed:
                item.raw_metadata["detail_verified"] = True
            # The original item snapshot is list evidence; save the newly
            # fetched detail response separately before any event is created.
            if confirmed_response.status_code == 200 and confirmed:
                snapshot = await _store_observation_snapshot(
                    session,
                    item=item,
                    body=confirmed_response.content,
                    url=str(confirmed_response.url),
                    status=confirmed_response.status_code,
                    content_type=confirmed_response.headers.get("content-type"),
                    headers=dict(confirmed_response.headers),
                    listing=listing,
                )
        # Only adopt the confirmed build when it actually upgrades the stored
        # value; a stale detail page must never downgrade the catalog.
        if confirmed and confirmed != payload_version and _upgrade_ok(confirmed, old_version):
            payload["version_claimed"] = confirmed
            fingerprint = stable_fingerprint(_fingerprint_view(payload, listing))
            logger.info(
                "confirmed detail version %s:%s %s -> %s",
                listing.source, listing.store_item_id, payload_version, confirmed,
            )

    # Tencent strict/shadow observation layer. Candidate values remain separate
    # from the trusted listing version until independent detail confirmation.
    strict_candidate_id: str | None = None
    strict_confirmed = False
    decision_mode = str(getattr(settings, "tencent_version_decision_mode", "legacy")).casefold()
    if item.source == "tencent" and decision_mode in {"shadow", "strict"} and old_version:
        list_version = clean_version(item.raw_metadata.get("tencent_list_version"))
        detail_version = clean_version(item.raw_metadata.get("tencent_detail_version"))
        detail_observed = bool(item.raw_metadata.get("tencent_detail_observed"))
        list_upgrade = _is_upgrade(list_version, old_version)
        detail_upgrade = _is_upgrade(detail_version, old_version)
        candidate_version = detail_version if detail_upgrade else list_version if list_upgrade else None
        if candidate_version:
            list_snapshot = await _version_observation_snapshot(
                session, item=item, listing=listing, primary_snapshot=snapshot
            )
            detail_snapshot = snapshot if detail_observed else None
            candidate, strict_confirmed = await _record_tencent_candidate(
                session,
                item=item,
                listing=listing,
                old_version=old_version,
                candidate_version=candidate_version,
                list_version=list_version,
                list_observed=bool(list_version and item.list_evidence_body is not None),
                list_snapshot=list_snapshot,
                detail_snapshot=detail_snapshot,
                crawl_run_id=crawl_run_id,
            )
            strict_candidate_id = candidate.id
            item.raw_metadata["tencent_candidate_id"] = candidate.id
            item.raw_metadata["tencent_candidate_status"] = candidate.status
            if decision_mode == "strict":
                if strict_confirmed:
                    item.raw_metadata["tencent_strict_confirmed"] = True
                    payload["version_claimed"] = candidate_version
                    fingerprint = stable_fingerprint(_fingerprint_view(payload, listing))
                elif candidate.status == "deduplicated":
                    # Same software release already confirmed via a sibling
                    # listing: the CATALOG data must still adopt the new build
                    # (dedup suppresses the duplicate EVENT, never the data),
                    # otherwise this row would fight the incoming payload and
                    # re-arm a candidate every round forever.
                    payload["version_claimed"] = candidate_version
                    fingerprint = stable_fingerprint(_fingerprint_view(payload, listing))
                else:
                    # A pending or conflicting observation cannot mutate the
                    # trusted catalog version or trigger legacy notifications.
                    payload["version_claimed"] = old_version
                    fingerprint = stable_fingerprint(_fingerprint_view(payload, listing))

    # First verification marker: the collector just proved this row against
    # the source's detail layer for the first time (detail_verified_at was
    # NULL). Diffs against workbook/list-page seed data are adoption, not
    # change — the same philosophy as _first_build_reveal for versions.
    first_verification = bool(item.raw_metadata.get("detail_verified")) and listing.detail_verified_at is None
    changed_fields: list[str] = []
    for field in TRACKED_FIELDS:
        new_value = payload[field]
        # None means "not observed this run" (e.g. baoku list pages carry no
        # version); never clobber an existing value with missing data.
        if new_value is None and getattr(listing, field) is not None:
            continue
        if field == "name":
            stored_name = getattr(listing, field)
            if (
                stored_name
                and strip_display_brackets(stored_name) == strip_display_brackets(new_value)
            ):
                # Decoration-only difference (leading 【 from detail titles):
                # heal the stored spelling silently — no change, no event.
                if stored_name != new_value:
                    listing.name = new_value
                continue
        # Description coarse-guard (same evidence hierarchy as the version
        # guards below): a pass WITHOUT detail proof must never overwrite a
        # detail-verified description. The list API's short blurb (luban `fe`
        # vs the detail page's full prose) used to flip the field on every
        # alternating pass — ~1.2k STORE_METADATA_CHANGED/day on tencent,
        # 99.6% of its metadata events, capped only by the 48h anti-flap.
        # The prose refreshes on the row's next detail poll; a genuine detail
        # pass (detail_verified) still flows through normally.
        if (
            field == "description"
            and not item.raw_metadata.get("detail_verified")
            and listing.detail_verified_at is not None
        ):
            continue
        # Version precision guard: the store list page may report a shorthand
        # form (12.4) of a full build we already have (12.4.12.4000, e.g. from
        # detail-page backfill). Never shrink precision — only allow upgrades.
        if field == "version_claimed" and new_value and getattr(listing, field):
            try:
                old_release = Version(getattr(listing, field)).release
                new_release = Version(new_value).release
            except InvalidVersion:
                old_release = new_release = ()
            if _truncation_equivalent(old_release, new_release) and len(new_release) <= len(old_release):
                continue
            # Shorthand drop: the list API only reports a coarse form (11.178)
            # of a full build we already hold (11.178.5334.0). Truncating the
            # stored version to the incoming prefix would make every future
            # real upgrade compare against the coarse value and — combined
            # with oscillation evidence — suppress version-update events
            # forever. Keep the higher-precision value.
            if len(new_release) < len(old_release) and old_release[: len(new_release)] == new_release:
                continue
            # Precision reveal (inverse of the shorthand drop): the detail page
            # spells out the zero-padded full build of the very release the
            # list API abbreviated (4.34 -> 4.34.0.8979). Adopting the fuller
            # spelling is housekeeping on an unchanged release — heal silently
            # instead of announcing a fake update. A non-zero first extension
            # segment (6.5 -> 6.5.1) is a real patch: _precision_extended
            # returns False and the change flows through the normal
            # version_changed / bump-window path below.
            if _precision_extended(getattr(listing, field), new_value):
                setattr(listing, field, new_value)
                continue
            # Coarse-over-full guard: a 1-2 segment value (6.5, 7.2) must never
            # overwrite a full build (6.5.5.22) even when it is a different
            # prefix — the detail poll will confirm the real build shortly and
            # the update event then shows 6.5.5.22 -> 7.2.0.100 instead of a
            # lossy 6.5.5.22 -> 7.2.
            if len(new_release) <= 2 < len(old_release):
                continue
            # First build reveal: the stored version came from the list API or a
            # backfill, never from a detail page (detail_verified_at IS NULL).
            # First observation of the true build is adoption (any prefix can
            # change: 1.8 -> 1.9.0.1), not an announcement — silence the heal
            # so a 3000-item watch rollout cannot flood the feed.
            if _first_build_reveal(item, listing) and new_value != getattr(listing, field):
                setattr(listing, field, new_value)
                continue
        if field == "detail_url":
            stored_url = getattr(listing, field)
            # A URL cleared as verified dead (maintenance nulls store links
            # that resolve to a 404 shell) must not resurrect on the very next
            # collection cycle: the list page derives the URL blindly from the
            # sid, so a None -> URL flip would emit a STORE_METADATA_CHANGED
            # event per crawl (~10k/day on baoku legacy sids) and keep the UI
            # link clickable while the page is still dead. Restoration is
            # recover_dead_detail_links' job once the page genuinely returns.
            if not stored_url and new_value:
                if item.raw_metadata.get("detail_verified"):
                    # A fresh detail fetch that actually rendered the product
                    # page is the proof recovery used to wait for: restore the
                    # link silently (no STORE_METADATA_CHANGED event) so the
                    # API stops returning detail_url=None for live pages.
                    listing.detail_url = new_value
                continue
        if getattr(listing, field) != new_value:
            changed_fields.append(field)
            setattr(listing, field, new_value)
    # Icon CDN URLs are unstable across crawls; refresh silently so the
    # catalog stays current without emitting events.
    if payload.get("icon_url"):
        listing.icon_url = payload["icon_url"]
    # Detail poll rotation marker: a successful detail-page fetch this run
    # (new-item enrichment or known-id poll) resets the rotation clock.
    if item.raw_metadata.get("detail_verified"):
        listing.detail_verified_at = now
    # A blanked (not-observed) payload carries no name — keep the stored one.
    listing.normalized_name = payload["normalized_name"] or listing.normalized_name
    # Collector payloads replace raw_metadata wholesale; carry the runner-owned
    # first-seen control keys forward so the announce idempotency flag, hold
    # state and creation-time baseline anchor survive every changed pass.
    preserved = {
        key: (listing.raw_metadata or {})[key]
        for key in FIRST_SEEN_CONTROL_KEYS
        if key in (listing.raw_metadata or {})
    }
    # Active backoff survives the wholesale replacement unless this run just
    # verified the detail (block lifted / id resolved); escalation for a 403
    # run happens right after and reads the preserved count.
    if not item.raw_metadata.get("detail_verified"):
        for key in BACKOFF_KEYS:
            if key in (listing.raw_metadata or {}):
                preserved[key] = listing.raw_metadata[key]
        # 审计 D17（2026-10-09）：死链/404 戳同样必须跨 pass 存续——否则
        # 死链行某轮未被 detail 轮询（预算裁剪）且列表 payload 有任意差异
        # 时，上方捕获的 previous 戳变 None，"连续两轮"反复重新计数，死链
        # 置空与 404×2 下架被无限推迟，死 id 持续占用轮转预算。verified
        # pass 维持旧逻辑：新鲜验证即证明旧戳过期（preserved 不带 + payload
        # 无戳 → 整体替换后自然清空，与快路径 :3169 一带等效）。
        for key in ("tencent_dead_detail", "qihoo360_dead_link", "msstore_404", "detail_error"):
            if key in (listing.raw_metadata or {}):
                preserved[key] = listing.raw_metadata[key]
    # 合并顺序：payload 优先于 preserved——本轮带新鲜戳（如刚发生的软 404）
    # 时以新鲜戳为准，preserved 只负责补齐本轮缺失的存量键。
    listing.raw_metadata = {**preserved, **payload["raw_metadata"]}
    if listing.source == 'yingyongbao':
        # A detail request may have started before the operator's correction.
        # Its copied metadata cannot restore the previous identity baseline.
        listing.raw_metadata = {**listing.raw_metadata, **{
            key: value for key, value in preserved.items() if key in {
                'manual_huajun_mappings', 'mapping_revision', 'manual_mapping_status',
                'manual_daily_check', 'manual_daily_version_baseline', 'manual_version_baseline', 'manual_discovery', 'manual_discovery_baseline', 'first_seen_announced',
            }}}
    if item.raw_metadata.get(BACKOFF_MARKER) or item.raw_metadata.get("detail_verified"):
        _apply_detail_backoff(listing, item)
    listing.content_fingerprint = fingerprint
    # v11: only a detail-verified pass may complete a held first-seen
    # announcement (the hold flag alone no longer re-offers the row). Hold
    # rows are re-observed with detail proof by the poll rotation, so the
    # announcement never depends on pure list-page evidence.
    # 审计 D18：与快路径同口径——baseline 未闭合期间不推进播报状态。
    if item.raw_metadata.get("detail_verified") and notify:
        announced, announced_notifications = await _deferred_first_seen(session, listing, snapshot)
        if announced:
            await session.flush()
            return UpsertOutcome("new", announced_notifications)
    elif not item.raw_metadata.get("detail_verified") and notify:
        # Same re-offer on the changed path: a held row whose list payload
        # changed still counts as persisting on the list.
        announced, announced_notifications = await _persistence_first_seen(session, listing, snapshot)
        if announced:
            await session.flush()
            return UpsertOutcome("new", announced_notifications)
    if not changed_fields:
        return UpsertOutcome("unchanged")

    # A version string change is only a real "update" when the new value is
    # actually newer. Downgrades and format reshuffles (e.g. 4.34.0.8979 ->
    # 4.34) must surface as metadata change, not as a new version. A listing
    # that had no version at all is not "updated" either - its first observed
    # version is part of first-seen/metadata, not a version bump.
    version_changed = (
        old_version is not None
        and "version_claimed" in changed_fields
        and old_version != listing.version_claimed
        and version_is_newer(listing.version_claimed, old_version)
        # Precision guard: 1.0 -> 2 on a toy entry is the store flapping
        # between display forms, not an update worth announcing.
        and not _precision_reduced(old_version, listing.version_claimed)
        # Date-shaped "versions" (2012-02-14 vs 2012.01) are display formats
        # of the update date, not releases.
        and not _date_format_flip(old_version, listing.version_claimed)
        # Prose in either slot is legacy parser damage healing over, not a
        # release.
        and not _prose_version_flip(old_version, listing.version_claimed)
        and not await _is_known_oscillation(
            session, listing.id, old_version, listing.version_claimed
        )
    )
    # Detail-proof flag for the bump block below: consumption paths restore
    # the rotation pin only when this pass carried no verification of its own.
    verified_pass = bool(item.raw_metadata.get("detail_verified"))
    # ------------------------------------------------------------------
    # Version-bump confirmation window (anti-flap).
    #
    # A single observation of a higher version may be a store-side
    # publish-then-rollback (Tencent published 微信输入法 2.1.1.9 overnight
    # and reverted to 2.1.1.8 hours later; a fake "2.1.1.8 -> 2.1.1.9" event
    # hit the feed). The candidate is held in `pending_version_bump` and
    # announced only on a SECOND sighting; a rollback inside the window is
    # consumed silently so the feed stays truthful.
    #
    # The window is time-bounded: a candidate that is never re-sighted within
    # VERSION_BUMP_WINDOW (far beyond any realistic poll cadence) expires so
    # stale shelf state cannot suppress a later genuine re-observation
    # indefinitely.
    # ------------------------------------------------------------------
    # In strict Tencent mode the shadow candidate owns confirmation and the
    # legacy pending-bump mechanism must not count coarse list repetitions as
    # release evidence.
    strict_tencent_mode = item.source == "tencent" and decision_mode == "strict"
    bump = {} if strict_tencent_mode else (listing.pending_version_bump or {})
    if bump:
        try:
            # ensure_utc: legacy/naive timestamps must not silently disable
            # expiry (aware now - naive stamp raises TypeError).
            bump_age = now - ensure_utc(datetime.fromisoformat(str(bump.get("first_seen_at"))))
        except (TypeError, ValueError):
            bump_age = None
        if bump_age is not None and bump_age > VERSION_BUMP_WINDOW:
            listing.pending_version_bump = None
            bump = {}
            _restore_rotation_stamp_after_bump_clear(listing, now, verified_pass)
    if strict_tencent_mode and not strict_confirmed:
        strict_deduplicated = (
            (item.raw_metadata or {}).get("tencent_candidate_status") == "deduplicated"
        )
        if strict_deduplicated:
            # Same-software release already confirmed via a sibling listing:
            # the adopted version data above is correct and stays; only the
            # duplicate EVENT is suppressed further below.
            pass
        else:
            # Strict mode records observations but sends nothing until the
            # candidate is confirmed by detail on two different full-crawl
            # runs.
            if version_changed:
                listing.version_claimed = old_version
                listing.content_fingerprint = stable_fingerprint(
                    _fingerprint_view({**payload, "version_claimed": old_version}, listing)
                )
                listing.pending_version_bump = None
            await session.flush()
            return UpsertOutcome("changed" if changed_fields else "unchanged")
    if version_changed and _versions_same_or_coarse(bump.get("candidate"), listing.version_claimed):
        # Second sighting of the same candidate: announced now, with the
        # original pre-bump build as the event's `old_version`.
        listing.pending_version_bump = None
        old_version = bump.get("old") or old_version
    elif bump and payload["version_claimed"] and _same_release(payload["version_claimed"], bump.get("old")):
        # Publish-then-rollback inside the window (or a clean return to the
        # pre-bump value on any lane): consume silently. Keyed on the OBSERVED
        # version — a run that did not observe a version at all (baoku list
        # pages carry none) leaves the stored value untouched and must not be
        # mistaken for a rollback.
        listing.pending_version_bump = None
        _restore_rotation_stamp_after_bump_clear(listing, now, verified_pass)
        await session.flush()
        return UpsertOutcome("changed")
    elif bump and payload["version_claimed"]:
        # Superseded candidate (rolled to a third value): drop stale state;
        # a newer candidate is re-armed below if this run holds an upgrade.
        # A run that observed no version at all keeps the candidate on the
        # shelf instead of discarding evidence it never looked at.
        listing.pending_version_bump = None
        _restore_rotation_stamp_after_bump_clear(listing, now, verified_pass)
    if version_changed and bump.get("candidate") != listing.version_claimed and not strict_tencent_mode:
        # First sighting: hold on the shelf until the next poll confirms.
        # Roll the stored version/fingerprint BACK to the trusted build so a
        # mid-window rollback looks like "no change" (clean) and a genuine
        # second sighting flows through the change path again (confirm).
        listing.pending_version_bump = {
            "candidate": listing.version_claimed,
            "old": old_version,
            "first_seen_at": now.isoformat(),
        }
        if old_version is not None:
            listing.version_claimed = old_version
            # Same merged view as the normal upsert path, so a mid-window
            # rollback still matches this fingerprint on the fast path and
            # cancels the candidate silently.
            fingerprint = stable_fingerprint(_fingerprint_view({**payload, "version_claimed": old_version}, listing))
            listing.content_fingerprint = fingerprint
            # The held bump must see its next confirmation round as soon as the
            # detail recheck lane gets a chance (same trick the announced-event
            # path uses for rapid successive builds).
            listing.detail_verified_at = DETAIL_RECHECK_ASAP
        await session.flush()
        return UpsertOutcome("changed")
    if strict_tencent_mode and (
        strict_confirmed
        or (item.raw_metadata or {}).get("tencent_candidate_status") == "deduplicated"
    ):
        # The strict candidate supplies the first and second detail proof (or a
        # sibling listing already announced this entity release); do not arm
        # the legacy two-sighting bump a second time.
        listing.pending_version_bump = None
    if not notify:
        await session.flush()
        return UpsertOutcome("changed")
    if item.source == "yingyongbao" and not version_changed:
        # Curated inventory: first version and metadata changes stay silent.
        await session.flush()
        return UpsertOutcome("changed")
    # Cross-listing dedup: WorkBuddy-style multi-sid rows would otherwise
    # announce the same release once per catalog copy.
    if await _recent_same_entity_announcement(session, listing, listing.version_claimed):
        await session.flush()
        return UpsertOutcome("changed")
    # Metadata anti-flap: list-page and detail-page sources supply different
    # spellings of the same field (luban coarse version vs build version, list
    # vs detail descriptions) and toggle between them every round. A field that
    # already produced a STORE_METADATA_CHANGED within the window would
    # otherwise flood the "信息变化" feed with alternating A/B rows. Suppress
    # the repeat (the column is still updated silently below).
    if not version_changed and changed_fields:
        recent = await session.execute(
            select(DiscoveryEvent.changed_fields)
            .where(
                DiscoveryEvent.listing_id == listing.id,
                DiscoveryEvent.event_type == EventType.STORE_METADATA_CHANGED,
                DiscoveryEvent.created_at >= now - timedelta(hours=48),
            )
        )
        seen_fields: set[str] = set()
        for fields_row in recent.scalars():
            seen_fields.update(fields_row or [])
        if any(field in seen_fields for field in changed_fields):
            await session.flush()
            return UpsertOutcome("changed")
    # First-time version loading: list pages (baoku/luban) carry no version, so
    # the first detail fetch that adopts a build (old is None) is inventory
    # fill, not a metadata change. Announcing it floods the "信息变化" feed — a
    # whole catalog backfill would otherwise emit one row per product.
    if old_version is None and changed_fields == ["version_claimed"]:
        await session.flush()
        return UpsertOutcome("changed")
    # First verification of a seeded row: publisher/description/icon-grade
    # diffs against the seed data are adoption (the microsoft source healed
    # ~2.4k rows this way on its first enrichment pass). Update silently —
    # later, genuinely-new diffs still announce as usual.
    if first_verification and not version_changed:
        await session.flush()
        return UpsertOutcome("changed")
    # Entity-level release dedup: a sibling listing of the same software
    # already announced this exact release (deterministic, candidate-keyed —
    # not the time-boxed _recent_same_entity_announcement). The version data
    # above was still adopted; only the duplicate event is suppressed.
    if (
        strict_tencent_mode
        and version_changed
        and (item.raw_metadata or {}).get("tencent_candidate_status") == "deduplicated"
    ):
        await session.flush()
        return UpsertOutcome("changed")
    # 审计 D8（2026-10-09）：纯描述字段变化不进动态流——09-28 源头批量改写
    # 文案一天产生 7,336 条事件，灌满动态窗口。列数据照常更新（指纹/列值），
    # 只是不发事件。config events_suppress_description_only 控制。
    if (
        getattr(settings, "events_suppress_description_only", False)
        and not version_changed
        and changed_fields == ["description"]
    ):
        await session.flush()
        return UpsertOutcome("changed")
    # 审计 N-1（2026-10-10，360 专项）：仅 detail_url 变化的事件静默化——
    # 310 个无链接行被走查逐步补齐链接时产生 375 条事件刷屏（占元数据事件
    # 77%）。列值照常更新，只是不发事件。与 description-only 抑制对称。
    if (
        getattr(settings, "events_suppress_detailurl_only", False)
        and not version_changed
        and changed_fields == ["detail_url"]
    ):
        await session.flush()
        return UpsertOutcome("changed")
    # Tencent WeChat mini-game runtime shells: the shared runtime version is
    # adopted silently, never announced as a product release. Scoped to c16
    # and only when at least one side is one of the known runtime strings, so
    # real game releases in c16 (e.g. 1.0.4395.123) still announce normally.
    if (
        getattr(settings, "events_suppress_tencent_minigame_versions", True)
        and item.source == "tencent"
        and listing.category == "16"
        and version_changed
        and (
            _is_tencent_minigame_runtime_version(listing.version_claimed)
            or _is_tencent_minigame_runtime_version(old_version)
        )
    ):
        await session.flush()
        return UpsertOutcome("changed")
    # 审计 N-2（2026-10-10，三源共有缺口）：版本事件无洪泛帽——上游批量更新
    # （数百条/日）会刷屏。达到每源单日上限后静默（列值照常更新），次日自动
    # 恢复。0 = 关闭（当前三源峰值 ≤23/天远未触发，机制就绪防患）。
    if version_changed and settings.version_events_daily_cap_per_source > 0:
        todays = await session.scalar(
            select(func.count()).select_from(DiscoveryEvent)
            .join(StoreListing, StoreListing.id == DiscoveryEvent.listing_id)
            .where(
                StoreListing.source == item.source,
                DiscoveryEvent.event_type == EventType.STORE_VERSION_CHANGED,
                DiscoveryEvent.created_at >= utcnow().replace(hour=0, minute=0, second=0, microsecond=0),
            )
        ) or 0
        if todays >= settings.version_events_daily_cap_per_source:
            await session.flush()
            return UpsertOutcome("changed")
    # Consolidation mutates existing events, so only perform it after all
    # suppression gates accepted a real version event. Otherwise a capped
    # update (or a metadata-only pass) could retract already-announced history
    # and even free the daily budget before checking the cap.
    if version_changed:
        old_version = await _collapse_superseded_chain(session, listing, old_version)
    event = DiscoveryEvent(
        listing_id=listing.id,
        event_type=EventType.STORE_VERSION_CHANGED if version_changed else EventType.STORE_METADATA_CHANGED,
        old_version=old_version,
        new_version=listing.version_claimed,
        changed_fields=changed_fields,
        evidence_snapshot_id=snapshot.id if snapshot else None,
        version_candidate_id=(strict_candidate_id if strict_tencent_mode and version_changed else None),
        created_at=utcnow(),
    )
    session.add(event)
    await session.flush()
    if version_changed:
        # Fast re-check: an app that just shipped is likely to ship again
        # shortly. Reset the rotation stamp so the next poll rounds re-verify
        # it soon and catch rapid successive builds instead of waiting out the
        # full rotation.
        listing.detail_verified_at = DETAIL_RECHECK_ASAP
    notification_count = await enqueue_event_notifications(session, event, listing, settings)
    return UpsertOutcome("changed", notification_count)
