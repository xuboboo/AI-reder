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

from packaging.version import InvalidVersion, Version
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.collectors import COLLECTOR_TYPES
from app.collectors.base import CollectedItem, CollectorError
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
    WatchedItem,
)
from app.algorithms.versions import (
    ComparableVersion,
    _truncation_equivalent,
    clean_version,
    version_is_newer,
)
from app.services.entity_resolution import resolve_or_create_software
from app.services.normalization import clean_text, has_cjk, normalize_name, stable_fingerprint, strip_display_brackets
from app.services.notifications import enqueue_event_notifications
from app.services.snapshots import store_snapshot
from app.services.runtime_monitoring import ensure_utc
from app.services.source_health import (
    ensure_source_state,
    prepare_source_run,
    record_source_failure,
    record_source_success,
)
from urllib.parse import urlparse

import httpx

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

# Deferred STORE_FIRST_SEEN only applies to listings that entered the catalog
# AFTER the source's baseline walk completed (source_states.baseline_completed_at).
# The catalog was (re)built en masse from coarse list pages (tencent ~37.6k
# rows, most with detail_verified_at IS NULL): every one of those rows has a
# recent first_seen_at, so a pure time window cannot separate "catalog
# backfill" from "genuinely new product" — the first verification sweep would
# otherwise re-discover tens of thousands of already-known products.
# baseline_completed_at marks the end of the initial full walk, and rows seen
# inside that walk are by definition not news.
DEFERRED_FIRST_SEEN_AFTER_BASELINE = True

# Keys in StoreListing.raw_metadata owned by the runner, not by the collectors.
# Every crawl ships a fresh raw_metadata dict, so the upsert merge (see
# _upsert_item) must carry these over or the first-seen bookkeeping (announce
# idempotency flag, hold state, creation-time baseline anchor) is silently
# lost and re-derived on every rotation.
FIRST_SEEN_CONTROL_KEYS = ("first_seen_announced", "first_seen_hold", "first_seen_baseline")

# raw_metadata keys tracking the per-id detail-fallback backoff (microsoft):
# apps.microsoft.com bot protection answers 403 for every fallback fetch once
# tripped, so a failed id must leave the poll rotation until its window
# lapses. The collector stamps msstore_blocked_403 on a 403; _upsert_item
# escalates/clears the keys below; the rotation filters active ones via
# _backoff_rotation_filter().
BACKOFF_KEYS = ("detail_backoff_until", "detail_backoff_count")
BACKOFF_MARKER = "msstore_blocked_403"


def _poll_rotation_ordering(source: str, update_counts):
    """Known-id detail poll rotation ordering (after the hot-list match keys).

    Legacy: frequently-updating apps first, then short-version-string apps,
    then longest-unverified. Those priority classes let the same head apps
    re-win slots every round — measured 8,835 distinct verifications out of
    ~19k daily detail slots, starving 52% of the catalog >72h.

    tencent_poll_strict_fifo: pure longest-unverified rotation. Same request
    volume and pacing, roughly double the distinct coverage per day; the
    hot recheck and watch lanes stay the fast paths for priority apps.
    """
    if source == "tencent" and settings.tencent_poll_strict_fifo:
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


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        # os.kill(pid, 0) terminates processes on Windows; probe via OpenProcess instead.
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        ctypes.windll.kernel32.CloseHandle(handle)
        return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _pid_start_epoch(pid: int) -> float:
    """Process creation time as unix epoch; 0.0 when the process is gone or
    the platform cannot report it. Used to detect Windows PID reuse, which
    makes a plain OpenProcess liveness probe report dead collectors as alive."""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return 0.0
        try:
            creation = wintypes.FILETIME()
            exit_ = wintypes.FILETIME()
            kernel = wintypes.FILETIME()
            user = wintypes.FILETIME()
            if not kernel32.GetProcessTimes(
                handle, ctypes.byref(creation), ctypes.byref(exit_), ctypes.byref(kernel), ctypes.byref(user)
            ):
                return 0.0
            filetime_100ns = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
            return filetime_100ns / 10_000_000.0 - 11644473600.0
        finally:
            kernel32.CloseHandle(handle)
    try:
        # POSIX: /proc starttime (clock ticks) plus kernel boot time.
        with open(f"/proc/{pid}/stat", encoding="ascii") as f:
            start_ticks = float(f.read().rsplit(")", 1)[1].split()[19])
        with open("/proc/stat", encoding="ascii") as f:
            btime = float(next(line for line in f if line.startswith("btime")).split()[1])
        hz = float(os.sysconf("SC_CLK_TCK"))
        return btime + start_ticks / hz
    except Exception:
        return 0.0


def make_lease_owner() -> str:
    """Lease owner identity. The process creation epoch makes a lease
    self-verifying: if Windows reuses the PID for an unrelated process, the
    epoch mismatch reveals the original owner is gone."""
    return f"{socket.gethostname()}:{os.getpid()}:{_pid_start_epoch(os.getpid()):.3f}:{uuid.uuid4().hex[:8]}"


def _lease_owner_alive(lease_owner: str | None) -> bool:
    """Lease owners look like 'hostname:pid:token' (v1) or
    'hostname:pid:start_epoch:token' (v2). A lease whose owner process on
    this host is dead must not block collection until its natural expiry."""
    if not lease_owner:
        return False
    parts = lease_owner.split(":")
    if len(parts) < 2:
        return True
    host, pid_text = parts[0], parts[1]
    if host != socket.gethostname():
        return True  # remote owner: only the expiry can decide
    try:
        pid = int(pid_text)
    except ValueError:
        return True
    if len(parts) >= 4:
        # v2: verify the process is the *same* process that took the lease.
        try:
            expected = float(parts[2])
        except ValueError:
            return True
        actual = _pid_start_epoch(pid)
        if actual <= 0:
            return False  # process gone (or start time unreadable): treat as dead
        return abs(actual - expected) < 2.0
    # v1 (legacy): PID liveness only; PID reuse may extend the block until expiry.
    return _pid_alive(pid)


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
            if state.health_status.value in {"disabled", "maintenance", "blocked", "cooldown"}:
                stats["skipped"] = -4
                return stats
            cooldown_until = ensure_utc(state.cooldown_until)
            if cooldown_until is not None and cooldown_until > now:
                stats["skipped"] = -5
                return stats
            lease_expires = ensure_utc(state.lease_expires_at)
            # Skip only when the lease is live AND its owner still exists: a
            # dead owner's stale lease (crash / restart mid-crawl) must not
            # blind the fast lane until the 150-minute expiry lapses - the
            # same liveness rule run_collector applies before taking a lease.
            if (
                state.lease_owner is not None
                and lease_expires is not None
                and lease_expires > now
                and _lease_owner_alive(state.lease_owner)
            ):
                stats["skipped"] = -6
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
    watched_items instead of the auto hot list, and the run is gate-aware:
    never fires while the full collector holds the source lease, never fires
    during cooldown/disabled/blocked protection, and excludes hot ids plus
    permanently excluded ids.
    """
    settings = settings or get_settings()
    stats: dict[str, int] = {"checked": 0, "changed": 0, "failed": 0, "skipped": 0}
    # Supported lanes: tencent/qihoo360 detail pages and microsoft batched
    # detail pages all flow through collector.fetch_detail_for_recheck with a
    # parse_detail_page implementation (microsoft's hits apps.microsoft.com —
    # operator-curated watch lists are small, so the page volume stays polite).
    if source not in COLLECTOR_TYPES or source not in {"tencent", "qihoo360", "microsoft"}:
        stats["skipped"] = -3
        return stats
    if not getattr(settings, f"{source}_enabled", True):
        stats["skipped"] = -1
        return stats

    collector = COLLECTOR_TYPES[source](settings=settings)
    traffic_policy: dict[str, Any] = {}
    try:
        async with SessionLocal() as session:
            state = await _get_or_create_source_state(session, source)
            now = utcnow()
            # Gate 1: source protection (cooldown, blocked, disabled). The
            # watch pass must never hammer a source the health system cooled.
            if state.health_status.value in {"disabled", "maintenance", "blocked", "cooldown"}:
                stats["skipped"] = -4
                return stats
            cooldown_until = ensure_utc(state.cooldown_until)
            if cooldown_until is not None and cooldown_until > now:
                stats["skipped"] = -5
                return stats
            # Gate 2: lease — a full collector run owns the source right now.
            # A dead owner's stale lease (crash/restart mid-crawl) must not
            # blind this lane until the 150-minute expiry lapses, so apply the
            # same owner-liveness rule run_collector uses before taking over.
            lease_expires = ensure_utc(state.lease_expires_at)
            if (
                state.lease_owner is not None
                and lease_expires is not None
                and lease_expires > now
                and _lease_owner_alive(state.lease_owner)
            ):
                stats["skipped"] = -6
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

            if source == "tencent":
                hot_ids = _load_auto_hot_sids()
            elif source == "qihoo360":
                # Coverage gap fix: the hot 300 rot*ates hourly and some entries
                # stay in the pool but are never actually checked that hour, so
                # naive watch-dedup left them unchecked by both lanes. Only
                # stand aside for hot candidates verified within the last
                # ~1.5h — everything else falls to the watch lane.
                hot_all = set(await _hot_candidates(session, "qihoo360", max(10, settings.tencent_hot_auto_top)))
                if hot_all:
                    hot_rows = (
                        await session.execute(
                            select(StoreListing.store_item_id)
                            .where(
                                StoreListing.source == "qihoo360",
                                StoreListing.store_item_id.in_(hot_all),
                                StoreListing.detail_verified_at.is_not(None),
                                StoreListing.detail_verified_at > utcnow() - timedelta(minutes=90),
                            )
                        )
                    ).scalars().all()
                    hot_ids = set(hot_rows)
                else:
                    hot_ids = set()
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
                    .join(WatchedItem, WatchedItem.listing_id == StoreListing.id)
                    .where(
                        WatchedItem.source == source,
                        WatchedItem.is_active.is_(True),
                        StoreListing.is_active.is_(True),
                        StoreListing.detail_url.is_not(None),
                        StoreListing.detail_url != "",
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
                    _resp, parsed = await collector.fetch_detail_for_recheck(listing)
                    if not parsed.version_claimed:
                        stats["skipped"] += 1
                        continue
                    item.version_claimed = parsed.version_claimed
                    item.raw_metadata["detail_verified"] = True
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
        blocked_by_lease = (
            lease_expires is not None
            and lease_expires > now
            and state.lease_owner != lease_owner
            and _lease_owner_alive(state.lease_owner)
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
            existing_rows = await session.execute(
                select(StoreListing.store_item_id).where(StoreListing.source == source)
            )
            known_ids = {row[0] for row in existing_rows}
            # Detail-poll rotation: pick the listings whose detail page was
            # verified longest ago (NULL = never), so the full catalog is
            # re-checked against store detail pages over a rolling window.
            # Priority: hot-list software (data/hot_software.txt, user
            # maintainable) first, then frequently-updating software, then
            # coarse-version rows (upgradable by the detail page), then
            # oldest-verified.
            hot_names = _hot_name_variants(_load_hot_software())
            auto_hot_sids = _load_auto_hot_sids()
            update_counts = (
                select(DiscoveryEvent.listing_id, func.count().label("cnt"))
                .where(DiscoveryEvent.event_type == EventType.STORE_VERSION_CHANGED)
                .group_by(DiscoveryEvent.listing_id)
                .subquery()
            )
            poll_stmt = (
                select(StoreListing.store_item_id)
                .where(
                    StoreListing.source == source,
                    StoreListing.detail_url.is_not(None),
                    StoreListing.detail_url != "",
                    # Microsoft 403-backoff: doomed ids skip this rotation
                    # entirely so they burn no budget and no 403 requests.
                    _backoff_rotation_filter(),
                )
                .outerjoin(update_counts, update_counts.c.listing_id == StoreListing.id)
            )
            hot_match = StoreListing.name.in_(hot_names) if hot_names else None
            auto_hot_match = StoreListing.store_item_id.in_(auto_hot_sids) if auto_hot_sids else None
            if auto_hot_match is not None:
                poll_stmt = poll_stmt.order_by(auto_hot_match.desc())
            if hot_match is not None:
                poll_stmt = poll_stmt.order_by(hot_match.desc())
            poll_stmt = poll_stmt.order_by(
                *_poll_rotation_ordering(source, update_counts)
            ).limit(
                {
                    "tencent": settings.tencent_detail_poll_budget,
                    "qihoo360": settings.qihoo360_detail_poll_budget,
                    "lenovo": settings.lenovo_detail_poll_budget,
                    "microsoft": settings.microsoft_detail_poll_budget,
                }.get(source, 200)
            )
            poll_rows = await session.execute(poll_stmt)
            # Ordered: the collector trims this batch to its own enrichment
            # budget and must drop the lowest-priority tail, not a random slice.
            poll_ids = [row[0] for row in poll_rows]
            # Permanently excluded items are dropped before upsert so they can
            # never re-enter the catalog after deletion (e.g. verified-delisted
            # software removed in bulk).
            exclusion_rows = await session.execute(
                select(SourceExclusion.store_item_id).where(SourceExclusion.source == source)
            )
            excluded_ids = {row[0] for row in exclusion_rows}
            # Excluded ids count as KNOWN to the collector: "new ids are never
            # budget-capped" would otherwise re-detail-fetch thousands of
            # excluded placeholder rows every round (qihoo360 walks ~9.7k of
            # them — ~5h of enrichment per crawl) just to drop them at upsert.
            known_ids |= excluded_ids
        # Streaming ingestion: pump items through a bounded queue so upserts
        # (and feed events) land continuously during the crawl instead of in
        # one end-of-round burst.
        queue: asyncio.Queue = asyncio.Queue(maxsize=384)
        ctx: dict[str, Any] = {"collector": None, "items": 0, "error": None}

        async def _produce() -> None:
            try:
                async with collector_type(traffic_policy=traffic_policy, known_ids=known_ids, poll_ids=poll_ids) as collector:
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
                await queue.put(None)

        producer_task = asyncio.create_task(_produce())
        total_seen = 0
        # Triggered-confirmation client: one-off detail fetches when a coarse
        # list version changes. Direct connection only (trust_env=False) and
        # serialized so bursts stay polite.
        confirm_client: httpx.AsyncClient | None = None
        if source == "tencent":
            confirm_client = httpx.AsyncClient(
                follow_redirects=True,
                timeout=settings.request_timeout_seconds,
                trust_env=False,
                headers={
                    "User-Agent": settings.user_agent,
                    "From": settings.contact_email,
                    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
                },
            )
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
                    total_seen += 1
                    run.fetched_count = total_seen
                    if item.store_item_id in excluded_ids:
                        skipped_excluded += 1
                        continue
                    # Commit per item: long multi-thousand-row transactions collide with
                    # other workers' writes on SQLite, and one poisoned flush would
                    # otherwise discard the whole batch.
                    try:
                        outcome = await _upsert_item(
                            session, item, notify=baseline_ready,
                            confirm_client=confirm_client, collector=ctx.get("collector"),
                        )
                        await session.commit()
                        notification_count += outcome.notification_count
                        if outcome.status == "new":
                            run.new_count += 1
                        elif outcome.status == "changed":
                            run.changed_count += 1
                    except Exception:
                        logger.exception("failed to process %s:%s", item.source, item.store_item_id)
                        await session.rollback()
                        run.error_count += 1
            # Preserve legacy semantics: an empty crawl or a producer failure
            # must surface as a failed run even though some rows may have
            # already been streamed into the catalog.
            produced_error = ctx.get("error")
            if produced_error is not None:
                raise produced_error
            if total_seen == 0:
                raise CollectorError("business collector parsed no software records")
        finally:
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
            successful = run.error_count == 0
            if run.error_count:
                run.status = CrawlStatus.FAILED
            elif walk_incomplete:
                run.status = CrawlStatus.PARTIAL
            else:
                run.status = CrawlStatus.SUCCEEDED
            run.finished_at = completed_at
            state.last_run_id = run.id
            if successful and not walk_incomplete:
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
                    metadata={"crawl_run_id": run.id, "item_errors": run.error_count},
                )
            elif successful and walk_incomplete:
                # The list channel itself failed mid-walk (patient retries
                # exhausted) even though the collected items still landed.
                # Recording a plain success here blinds the circuit breaker:
                # a persistently failing source would stay PARTIAL with a
                # perfect health score and full-speed paging forever. Escalate
                # only on CONSECUTIVE incomplete walks — one truncated walk is
                # noise, two in a row is a failing channel the breaker must see.
                previous = await session.scalar(
                    select(CrawlRun)
                    .where(CrawlRun.source == source, CrawlRun.id != run.id)
                    .order_by(CrawlRun.started_at.desc())
                    .limit(1)
                )
                previous_incomplete = previous is not None and previous.status == CrawlStatus.PARTIAL
                if previous_incomplete:
                    await record_source_failure(
                        session,
                        state,
                        CollectorError("catalog walk incomplete twice in a row (list channel failing)"),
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
            else:
                await record_source_failure(
                    session,
                    state,
                    CollectorError(f"collector completed with {run.error_count} item processing errors"),
                    probe_type=SourceProbeType.COLLECTION,
                    latency_ms=(completed_at - started).total_seconds() * 1000,
                    settings=settings,
                    metadata={"crawl_run_id": run.id, "fetched_count": total_seen},
                )

            baseline_created = False
            # Only a complete walk may close the baseline: notifications stay
            # off until every catalog entry has been seen once, so a truncated
            # first crawl cannot suppress first-seen events for the missed tail.
            if successful and not walk_incomplete and state.baseline_completed_at is None and total_seen > 0:
                state.baseline_completed_at = completed_at
                baseline_created = True

            metadata = dict(run.metadata_json or {})
            if walk_report is not None:
                metadata["list_walk"] = walk_report
            metadata["notification_count"] = notification_count
            metadata["excluded_count"] = skipped_excluded
            metadata["baseline_created"] = baseline_created
            metadata["health_status_at_end"] = state.health_status.value
            metadata["health_score"] = state.health_score
            run.metadata_json = metadata
            if not successful:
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


def _is_dateish(value: str | None) -> bool:
    """True for date-shaped spellings: 2012-02-14, 2012.01, 20150302."""
    return bool(_DATEISH_RE.fullmatch((value or "").strip()))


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
    hours: int = 24,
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
    cutoff = utcnow() - timedelta(hours=hours)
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
        and not listing.pending_version_bump
        and bool(listing.version_claimed)
    )


def _precision_extended(old: str | None, new: str | None) -> bool:
    """True when new is the SAME release spelled with more dotted segments.

    Detail pages reveal full builds of releases the list API abbreviates:
    1.8 -> 1.8.85.127 (WeChat mini-game runtime). Adopting the longer
    spelling is precision housekeeping on an unchanged release, never an
    update announcement. Real build bumps keep the segment count
    (7.0.0.764 -> 7.0.6.771) and still announce normally.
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
) -> str | None:
    """Fetch the store detail page immediately and return its version.

    Triggered when the coarse list version changed (or a coarse value tried to
    overwrite a full build): the update event should show the full build
    (6.5.5.22 -> 7.2.0.100) rather than the coarse form. Returns None on any
    failure so the caller falls back to the list value.
    """
    if client is None or collector is None or not listing.detail_url:
        return None
    parser = getattr(collector, "parse_detail_page", None)
    if parser is None:
        return None
    parsed = urlparse(listing.detail_url)
    hostname = (parsed.hostname or "").lower()
    if parsed.scheme not in {"http", "https"} or not (hostname == "qq.com" or hostname.endswith(".qq.com")):
        return None
    try:
        response = await client.get(listing.detail_url)
        if response.status_code != 200 or len(response.content) < 500:
            return None
        base = CollectedItem(
            source=listing.source,
            store_item_id=listing.store_item_id,
            name=listing.name,
            version_claimed=listing.version_claimed,
        )
        confirmed = parser(response.text, str(response.url), base).version_claimed
        return clean_version(confirmed) or None
    except Exception:
        return None


async def _first_seen_announce_allowed(session: AsyncSession) -> bool:
    """Flood cap: True when the rolling-window budget for STORE_FIRST_SEEN
    announcements still has room. A source switching id schemes (every sid
    unknown at once) would otherwise mint thousands of "new software" events
    and notifications in a single crawl; suppressed rows take the hold path
    in _deferred_first_seen and announce once the burst subsides."""
    cap = settings.first_seen_announce_window_cap
    if cap <= 0:
        return True
    window = timedelta(minutes=max(1, settings.first_seen_announce_window_minutes))
    count = await session.scalar(
        select(func.count())
        .select_from(DiscoveryEvent)
        .where(
            DiscoveryEvent.event_type == EventType.STORE_FIRST_SEEN,
            DiscoveryEvent.created_at >= utcnow() - window,
        )
    )
    return (count or 0) < cap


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
    if (
        baseline is None
        or listing.first_seen_at is None
        or ensure_utc(listing.first_seen_at) <= ensure_utc(effective) + timedelta(hours=48)
    ):
        # Known product: first seen inside (or within the 48h window after) the
        # catalog walk that introduced it - the bulk import can span several
        # hours past the recorded baseline (list pages for the tail of the walk
        # land later), so rows first seen <= anchor + 48h are initialization
        # tail, NOT newly-discovered software. Mark it so the deferred path
        # never re-considers it. Without a baseline no row can be established
        # as new.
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
        listing.raw_metadata = meta
        return False, 0
    if not await _first_seen_announce_allowed(session):
        # Burst in flight: stay on hold (no announce flag) so any later pass
        # retries. Hold rows are re-offered even without fresh detail proof,
        # see the _upsert_item call-site conditions.
        listing.raw_metadata = {**meta, "first_seen_hold": True}
        logger.warning(
            "first-seen announcement flood-capped, holding %s:%s",
            listing.source, listing.store_item_id,
        )
        return False, 0
    meta["first_seen_announced"] = True
    meta.pop("first_seen_hold", None)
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


async def _upsert_item(
    session: AsyncSession,
    item: CollectedItem,
    notify: bool,
    *,
    confirm_client: httpx.AsyncClient | None = None,
    collector: object | None = None,
) -> UpsertOutcome:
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
    listing = await session.scalar(
        select(StoreListing).where(
            StoreListing.source == item.source,
            StoreListing.store_item_id == item.store_item_id,
        )
    )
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
        if item.raw_metadata.get("detail_verified"):
            listing.detail_verified_at = now
        if item.raw_metadata.get(BACKOFF_MARKER) or item.raw_metadata.get("detail_verified"):
            # A brand-new id whose fallback already hit the 403 wall starts
            # backed off immediately instead of re-entering the next rotation.
            _apply_detail_backoff(listing, item)
        session.add(listing)
        await session.flush()
        if snapshot:
            snapshot.listing_id = listing.id
        if not notify:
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
            and ensure_utc(listing.first_seen_at) <= ensure_utc(baseline) + timedelta(hours=48)
        ):
            listing.raw_metadata = {**listing.raw_metadata, "first_seen_announced": True}
            await session.flush()
            return UpsertOutcome("new")
        if not await _first_seen_announce_allowed(session):
            # Flood cap (id-scheme change, mass known-id mismatch): create the
            # row silently and mark it on hold; _deferred_first_seen retries
            # the announcement once the window budget frees up.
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
    # Capture the PREVIOUS run's delisting stamp before the merge below
    # overwrites it with the fresh one.
    previous_msstore_404 = (listing.raw_metadata or {}).get("msstore_404")
    # Control stamps (detail_error / msstore_404 / detail_verified) are
    # fingerprint-excluded; persist them BEFORE the fast path so a blanked
    # pass that changes nothing still records the stamp the delisting
    # confirmation needs (and no longer drops a fresh detail_error on an
    # otherwise-unchanged row). The later full merge is idempotent.
    incoming_meta = item.raw_metadata or {}
    if incoming_meta:
        listing.raw_metadata = {**(listing.raw_metadata or {}), **incoming_meta}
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
        listing.is_active = False
        listing.pending_version_bump = None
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
    # Verified dead link (qihoo360 flow): the soft-404 shell is content-level
    # proof the baoku page is gone. Null detail_url immediately (same as the
    # maintenance link-verify), so the poll query excludes the row and future
    # crawls stop re-burning their budget on it — dead ids never verify, so
    # they would otherwise top the nulls-first rotation every round. The row
    # itself stays; recover_dead_detail_links restores the link if the page
    # genuinely returns.
    if item.raw_metadata.get("qihoo360_dead_link") and listing.detail_url:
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
        if verified:
            listing.detail_verified_at = now
        if item.raw_metadata.get(BACKOFF_MARKER) or verified:
            # 403 this run on an otherwise-unchanged row escalates even on
            # the fast path; a verified pass clears stale backoff state
            # (no-op when the row never had any).
            _apply_detail_backoff(listing, item)
        if verified or (listing.raw_metadata or {}).get("first_seen_hold"):
            announced, announced_notifications = await _deferred_first_seen(session, listing, snapshot)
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
        if bump_here and observed_version and observed_version == bump_here.get("old"):
            listing.pending_version_bump = None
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
        confirmed = await _confirm_detail_version(confirm_client, collector, listing)
        # Only adopt the confirmed build when it actually upgrades the stored
        # value; a stale detail page must never downgrade the catalog.
        if confirmed and confirmed != payload_version and _upgrade_ok(confirmed, old_version):
            payload["version_claimed"] = confirmed
            fingerprint = stable_fingerprint(_fingerprint_view(payload, listing))
            logger.info(
                "confirmed detail version %s:%s %s -> %s",
                listing.source, listing.store_item_id, payload_version, confirmed,
            )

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
            # spells out the full build of the very release the list API
            # abbreviated (1.8 -> 1.8.85.127, WeChat mini-game runtime).
            # Adopting the fuller spelling is housekeeping on an unchanged
            # release — heal silently instead of announcing a fake update.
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
    listing.raw_metadata = {**payload["raw_metadata"], **preserved}
    if item.raw_metadata.get(BACKOFF_MARKER) or item.raw_metadata.get("detail_verified"):
        _apply_detail_backoff(listing, item)
    listing.content_fingerprint = fingerprint
    if item.raw_metadata.get("detail_verified") or preserved.get("first_seen_hold"):
        announced, announced_notifications = await _deferred_first_seen(session, listing, snapshot)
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
    bump = listing.pending_version_bump or {}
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
    if version_changed and bump.get("candidate") == listing.version_claimed:
        # Second sighting of the same candidate: announced now, with the
        # original pre-bump build as the event's `old_version`.
        listing.pending_version_bump = None
        old_version = bump.get("old") or old_version
    elif bump and payload["version_claimed"] and payload["version_claimed"] == bump.get("old"):
        # Publish-then-rollback inside the window (or a clean return to the
        # pre-bump value on any lane): consume silently. Keyed on the OBSERVED
        # version — a run that did not observe a version at all (baoku list
        # pages carry none) leaves the stored value untouched and must not be
        # mistaken for a rollback.
        listing.pending_version_bump = None
        await session.flush()
        return UpsertOutcome("changed")
    elif bump and payload["version_claimed"]:
        # Superseded candidate (rolled to a third value): drop stale state;
        # a newer candidate is re-armed below if this run holds an upgrade.
        # A run that observed no version at all keeps the candidate on the
        # shelf instead of discarding evidence it never looked at.
        listing.pending_version_bump = None
    if version_changed and bump.get("candidate") != listing.version_claimed:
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
    if not notify:
        await session.flush()
        return UpsertOutcome("changed")
    # Cross-listing dedup: WorkBuddy-style multi-sid rows would otherwise
    # announce the same release once per catalog copy.
    if await _recent_same_entity_announcement(session, listing, listing.version_claimed):
        await session.flush()
        return UpsertOutcome("changed")
    # Chain consolidation: retract the intermediate coarse announcement that
    # this confirmed build completes (22.41 -> 22.51 followed by
    # 22.51.0.0 -> 22.52.0.0 becomes one 22.41 -> 22.52.0.0 event).
    old_version = await _collapse_superseded_chain(session, listing, old_version)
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
    event = DiscoveryEvent(
        listing_id=listing.id,
        event_type=EventType.STORE_VERSION_CHANGED if version_changed else EventType.STORE_METADATA_CHANGED,
        old_version=old_version,
        new_version=listing.version_claimed,
        changed_fields=changed_fields,
        evidence_snapshot_id=snapshot.id if snapshot else None,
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
