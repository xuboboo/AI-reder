"""Directly invoke tencent collector without run_collector lease gates."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import func, select

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger()

from app.config import get_settings
from app.db import SessionLocal, init_db
from app.models import StoreListing
from app.collectors.tencent import TencentCollector


async def main():
    settings = get_settings()
    await init_db()

    before_tc = await count_tencent()
    logger.info("tencent before: %d", before_tc)

    logger.info("Starting direct tencent collect...")
    now = datetime.now(timezone.utc)

    async with TencentCollector() as collector:
        items = await collector.collect()

    elapsed = (datetime.now(timezone.utc) - now).total_seconds()
    logger.info("tencent collect done: %d items in %.0fs", len(items), elapsed)

    # Now upsert each item into the catalog
    from app.services.collector_runner import run_collector
    from app.algorithms.evidence import fuse_observations

    logger.info("Starting upsert via collector runner...")
    # Use another session to upsert items individually
    from app.services.collector_runner import _upsert_item
    from app.db import SessionLocal

    new_count = 0
    changed_count = 0
    total = len(items)
    for idx, item in enumerate(items):
        if idx % 50 == 0:
            logger.info("  processing %d/%d...", idx, total)
        async with SessionLocal() as session:
            async with session.begin_nested():
                outcome = await _upsert_item(session, item, notify=False)
            if outcome.status == "new":
                new_count += 1
            elif outcome.status == "changed":
                changed_count += 1

    after_tc = await count_tencent()
    logger.info("tencent after: %d (+%d)", after_tc, after_tc - before_tc)
    logger.info("upserted: %d new, %d changed, %d total", new_count, changed_count, total)


async def count_tencent():
    async with SessionLocal() as s:
        return await s.scalar(select(func.count()).select_from(StoreListing).where(StoreListing.source == "tencent"))


if __name__ == "__main__":
    asyncio.run(main())