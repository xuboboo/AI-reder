from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from sqlalchemy import select

from app.config import get_settings
from app.db import SessionLocal, init_db
from app.models import SourceHealthStatus, SourceState, SourceRequestBudget
from app.services.heartbeat import heartbeat_context
from app.timeutil import ensure_utc, utcnow
from app.services.source_health import ensure_source_state, run_source_probe
from app.source_registry import ACTIVE_SOURCE_KEYS

logger = logging.getLogger(__name__)


def _source_enabled(settings, source: str) -> bool:
    return bool(getattr(settings, f"{source}_enabled", True))


async def _ensure_states() -> None:
    settings = get_settings()
    async with SessionLocal() as session:
        for source in ACTIVE_SOURCE_KEYS:
            await ensure_source_state(session, source, settings)
        await session.commit()


async def _due_sources() -> list[str]:
    settings = get_settings()
    now = utcnow()
    async with SessionLocal() as session:
        rows = list((await session.scalars(select(SourceState).order_by(SourceState.next_probe_at))).all())
        curated_budget = await session.get(SourceRequestBudget, "yingyongbao")
    due: list[str] = []
    for row in rows:
        # Curated checks already observe availability; avoid repeatedly
        # fetching one fixed application in a separate automatic probe lane.
        if row.source == "yingyongbao":
            # No duplicate healthy probes, but recovery must still be able to
            # replenish a half-open permit after a failed/cancelled check.
            if row.health_status not in {SourceHealthStatus.DEGRADED, SourceHealthStatus.COOLDOWN, SourceHealthStatus.HALF_OPEN, SourceHealthStatus.BLOCKED}:
                continue
            if curated_budget and curated_budget.cooldown_until and ensure_utc(curated_budget.cooldown_until) > now:
                continue
        if row.source not in ACTIVE_SOURCE_KEYS:
            continue
        if not _source_enabled(settings, row.source):
            continue
        if row.health_status in {SourceHealthStatus.DISABLED, SourceHealthStatus.MAINTENANCE}:
            continue
        next_probe = ensure_utc(row.next_probe_at)
        if next_probe is None or next_probe <= now:
            due.append(row.source)
    return due[: settings.source_health_probe_batch_size]


async def source_health_loop() -> None:
    settings = get_settings()
    await init_db()
    await _ensure_states()
    semaphore = asyncio.Semaphore(max(1, settings.source_health_probe_concurrency))

    async def probe(source: str) -> None:
        # A single failed probe (e.g. transient "database is locked" while
        # committing the lease) must never take down the whole worker.
        async with semaphore:
            try:
                result = await run_source_probe(source)
            except Exception:
                logger.exception("source probe failed source=%s", source)
                return
            logger.info(
                "source probe source=%s success=%s state=%s status=%s records=%s error=%s",
                source,
                result.success,
                result.state,
                result.http_status,
                result.parsed_records,
                result.error,
            )

    logger.info("source health worker started")
    async with heartbeat_context("source-health-worker", lane="availability"):
        while True:
            try:
                if settings.source_health_enabled:
                    sources = await _due_sources()
                    if sources:
                        await asyncio.gather(*(probe(source) for source in sources))
            except Exception:
                logger.exception("source health iteration failed")
            await asyncio.sleep(max(5, settings.source_health_worker_poll_seconds))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(source_health_loop())
