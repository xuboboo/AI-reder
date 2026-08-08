"""Full catalog collection: run all collectors to completion."""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone

from sqlalchemy import func, select

from app.config import get_settings
from app.db import SessionLocal, init_db
from app.models import SourceState, StoreListing
from app.services.collector_runner import run_collector
from app.services.source_health import ensure_source_state, force_half_open

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("full_collect")


async def summary(label: str) -> None:
    async with SessionLocal() as s:
        total = await s.scalar(select(func.count()).select_from(StoreListing))
        by = (await s.execute(select(StoreListing.source, func.count()).group_by(StoreListing.source))).all()
        logger.info("%s → total=%d %s", label, total, dict((getattr(a, "value", a), b) for a, b in by))


async def collect_all() -> None:
    settings = get_settings()
    await init_db()
    logger.info("Config: tencent pages=%s conc=%s delay=%s", settings.tencent_max_list_pages, settings.tencent_detail_concurrency, settings.tencent_request_delay_seconds)
    logger.info("Config: 360 pages=%s conc=%s delay=%s", settings.qihoo360_max_list_pages, settings.qihoo360_detail_concurrency, settings.qihoo360_request_delay_seconds)
    logger.info("Config: msstore_enabled=%s interval=%s queries=%d", settings.msstore_enabled, settings.msstore_interval_minutes, len(settings.msstore_queries))

    await summary("start")

    # Force sources healthy
    async with SessionLocal() as s:
        for src in ("tencent", "qihoo360", "msstore"):
            st = await ensure_source_state(s, src, settings)
            sv = getattr(st.health_status, "value", str(st.health_status))
            logger.info("%s state=%s score=%s", src, sv, st.health_score)

    # Run tencent: slowest, largest
    logger.info("=== Tencent (36k+ items) ===")
    try:
        t1 = datetime.now(timezone.utc)
        r = await run_collector("tencent")
        elapsed = (datetime.now(timezone.utc) - t1).total_seconds()
        logger.info("tencent done: status=%s fetched=%d new=%d changed=%d elapsed=%.0fs msg=%s",
            getattr(r.status, "value", r.status), r.fetched_count, r.new_count, r.changed_count, elapsed,
            (r.message or "")[:200])
    except Exception as exc:
        logger.error("tencent failed: %s", exc)
    await summary("after tencent")

    # Run qihoo360
    logger.info("=== 360 (10k+ items) ===")
    try:
        t1 = datetime.now(timezone.utc)
        r = await run_collector("qihoo360")
        elapsed = (datetime.now(timezone.utc) - t1).total_seconds()
        logger.info("360 done: status=%s fetched=%d new=%d changed=%d elapsed=%.0fs msg=%s",
            getattr(r.status, "value", r.status), r.fetched_count, r.new_count, r.changed_count, elapsed,
            (r.message or "")[:200])
    except Exception as exc:
        logger.error("360 failed: %s", exc)
    await summary("after 360")

    # Run msstore via direct API (winget search per query)
    logger.info("=== MS Store (hundreds of thousands) ===")
    try:
        t1 = datetime.now(timezone.utc)
        r = await run_collector("msstore")
        elapsed = (datetime.now(timezone.utc) - t1).total_seconds()
        logger.info("msstore done: status=%s fetched=%d new=%d changed=%d elapsed=%.0fs msg=%s",
            getattr(r.status, "value", r.status), r.fetched_count, r.new_count, r.changed_count, elapsed,
            (r.message or "")[:200])
    except Exception as exc:
        logger.error("msstore failed: %s", exc)
    await summary("after msstore")

    logger.info("=== ALL DONE ===")


if __name__ == "__main__":
    asyncio.run(collect_all())