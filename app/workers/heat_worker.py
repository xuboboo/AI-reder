from __future__ import annotations

"""Software heat sweep worker: runs due full-sweeps (default every 12h).

Runs as its own process (like report_worker) so a long Baidu sweep never
blocks the API, the catalog scheduler or the notification worker.
"""

import asyncio
import logging

from app.config import get_settings
from app.db import SessionLocal, init_db
from app.services.heartbeat import heartbeat_context
from app.services.software_heat import maybe_run_due

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger(__name__)


async def main() -> None:
    settings = get_settings()
    await init_db()
    logger.info("software heat worker started; poll=%ss", settings.heat_worker_poll_seconds)
    async with heartbeat_context("heat-worker", lane="catalog"):
        while True:
            try:
                stats = await maybe_run_due(SessionLocal, settings)
                if stats["checked"] or stats["started"] or stats["failed"]:
                    logger.info("software heat worker stats=%s", stats)
            except Exception:
                logger.exception("software heat worker iteration failed")
            await asyncio.sleep(max(settings.heat_worker_poll_seconds, 30))


if __name__ == "__main__":
    asyncio.run(main())
