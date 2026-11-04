"""Read-only discovery coverage; network health is not a catalog freshness SLA."""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models import CrawlRun, CrawlStatus, DiscoveryEvent, EventType, SourceState, StoreListing, SourceRequestBudget, YingyongbaoImport
from app.timeutil import ensure_utc, utcnow
from app.source_registry import ACTIVE_SOURCE_KEYS, SOURCE_REGISTRY


async def discovery_status(session: AsyncSession, settings: Settings) -> dict:
    now = utcnow()
    counts = {
        source: (int(count), latest)
        for source, count, latest in (await session.execute(
            select(StoreListing.source, func.count(), func.max(DiscoveryEvent.created_at))
            .join(DiscoveryEvent, DiscoveryEvent.listing_id == StoreListing.id)
            .where(StoreListing.source.in_(ACTIVE_SOURCE_KEYS), StoreListing.is_active.is_(True),
                   DiscoveryEvent.event_type == EventType.STORE_FIRST_SEEN,
                   DiscoveryEvent.created_at >= now - timedelta(hours=24))
            .group_by(StoreListing.source)
        )).all()
    }
    held = {source: (int(count), oldest) for source, count, oldest in (await session.execute(
        select(StoreListing.source, func.count(), func.min(StoreListing.first_seen_at)).where(
            StoreListing.source.in_(ACTIVE_SOURCE_KEYS), StoreListing.is_active.is_(True),
            StoreListing.raw_metadata["first_seen_hold"].as_boolean().is_(True),
            StoreListing.raw_metadata["first_seen_announced"].as_boolean().is_not(True),
        ).group_by(StoreListing.source)
    )).all()}
    sources = []
    for key in ACTIVE_SOURCE_KEYS:
        definition = SOURCE_REGISTRY[key]
        enabled = getattr(settings, definition.enabled_setting)
        interval = max(1, getattr(settings, definition.interval_setting))
        state = await session.get(SourceState, key)
        # A partial walk can refresh SourceState.last_success_at. Only a
        # successful run with explicit complete-list evidence proves coverage.
        complete = await session.scalar(
            select(CrawlRun).where(
                CrawlRun.source == key, CrawlRun.status == CrawlStatus.SUCCEEDED,
                CrawlRun.finished_at.is_not(None),
                CrawlRun.metadata_json["list_walk"]["completed"].as_boolean().is_(True),
            ).order_by(CrawlRun.finished_at.desc()).limit(1)
        )
        latest = await session.scalar(select(CrawlRun).where(CrawlRun.source == key)
                                      .order_by(CrawlRun.started_at.desc()).limit(1))
        health = state.health_status.value if state else "unknown"
        started = ensure_utc(complete.started_at) if complete else None
        finished = ensure_utc(complete.finished_at) if complete else None
        duration = max(0.0, (finished - started).total_seconds() / 60) if complete else None
        age = max(0.0, (now - started).total_seconds() / 60) if started else None
        # An operational warning budget, not publication-to-detection latency.
        budget = interval + (duration or 0) + 15
        if not enabled or health in {"disabled", "maintenance"}:
            status = "paused"
        elif not state or not state.baseline_completed_at:
            status = "baseline"
        elif health in {"blocked", "cooldown"}:
            status = "blocked"
        elif age is None:
            status = "unknown"
        elif age > budget:
            status = "stale"
        elif health in {"degraded", "half_open", "unknown"} or (latest and latest.status in {CrawlStatus.FAILED, CrawlStatus.PARTIAL}):
            status = "degraded"
        else:
            status = "fresh"
        count, last_new = counts.get(key, (0, None))
        sources.append({
            "source": key, "status": status, "health_status": health,
            "interval_minutes": interval, "last_complete_started_at": started,
            "last_complete_at": finished,
            "walk_duration_minutes": round(duration, 1) if duration is not None else None,
            "coverage_age_minutes": round(age, 1) if age is not None else None,
            "warning_budget_minutes": round(budget, 1),
            "latest_run_status": latest.status.value if latest else None,
            "new_24h": count, "last_new_24h_at": last_new,
            "pending_first_seen": held.get(key, (0, None))[0],
            "oldest_pending_first_seen_at": held.get(key, (0, None))[1],
        })
    curated = next((row for row in sources if row["source"] == "yingyongbao"), None)
    if curated is not None:
        total, versions = (await session.execute(select(func.count(StoreListing.id), func.count(StoreListing.version_claimed)).where(StoreListing.source == "yingyongbao", StoreListing.is_active.is_(True)))).one()
        budget_row = await session.get(SourceRequestBudget, "yingyongbao")
        last_import=await session.scalar(select(YingyongbaoImport).where(YingyongbaoImport.kind=='discoveries')
            .order_by(YingyongbaoImport.sequence_at.desc()).limit(1))
        curated.update(monitor_mode="version_only", inventory_count=total, version_baseline_count=versions,
                       manual_discoveries=True,
                       last_discovery_import_at=ensure_utc(last_import.imported_at) if last_import else None,
                       last_discovery_checked_at=ensure_utc(last_import.checked_at) if last_import else None,
                       request_budget={"used_today": budget_row.used if budget_row and budget_row.day_key == now.date().isoformat() else 0,
                                       "daily_limit": settings.yingyongbao_daily_request_limit,
                                       "next_request_at": budget_row.next_request_at if budget_row else None,
                                       "cooldown_until": budget_row.cooldown_until if budget_row else None})
    return {"as_of": now, "new_24h": sum(row["new_24h"] for row in sources),
            "fresh_sources": sum(row["status"] == "fresh" for row in sources),
            "sources": sources}
