from __future__ import annotations

import asyncio
import logging

from app.config import get_settings
from app.db import init_db
from app.services.collector_runner import run_collector
from app.services.heartbeat import heartbeat_context

logger = logging.getLogger(__name__)


async def _run_source(source: str) -> tuple[str, object]:
    try:
        result = await run_collector(source)
        logger.info(
            "collector=%s status=%s fetched=%s new=%s changed=%s errors=%s",
            source,
            result.status.value,
            result.fetched_count,
            result.new_count,
            result.changed_count,
            result.error_count,
        )
        return source, result
    except Exception as exc:
        logger.exception("scheduled collector failed source=%s", source)
        return source, exc


async def scheduler_loop() -> None:
    settings = get_settings()
    await init_db()
    intervals = {
        "tencent": max(settings.tencent_interval_minutes, 1) * 60,
        "qihoo360": max(settings.qihoo360_interval_minutes, 1) * 60,
    }
    enabled = {
        "tencent": settings.tencent_enabled,
        "qihoo360": settings.qihoo360_enabled,
    }
    next_run = {source: 0.0 for source in intervals}
    loop = asyncio.get_running_loop()

    logger.info("scheduler started; enabled=%s", [source for source, value in enabled.items() if value])
    async with heartbeat_context("collector-scheduler", lane="catalog"):
        while True:
            now = loop.time()
            due = [source for source in intervals if enabled[source] and now >= next_run[source]]
            if due:
                results = await asyncio.gather(*(_run_source(source) for source in due))
                for source, result in results:
                    # Avoid hammering a failing source while still recovering automatically.
                    failures = getattr(result, "error_count", 1) if not isinstance(result, Exception) else 1
                    multiplier = 2 if failures else 1
                    next_run[source] = loop.time() + min(intervals[source] * multiplier, intervals[source] * 6)
            await asyncio.sleep(15)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(scheduler_loop())
