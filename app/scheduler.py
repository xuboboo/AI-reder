from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

from app.config import get_settings
from app.db import init_db
from app.services.collector_runner import recheck_hot_source, run_collector
from app.services.heartbeat import heartbeat_context

logger = logging.getLogger(__name__)

# Guard against duplicate scheduler instances. The launch environment may
# start the same command twice (two interpreter copies in one job object);
# the duplicate must exit instead of racing for source leases.
INSTANCE_LOCK = Path(__file__).resolve().parent.parent / "data" / "scheduler.lock"


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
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
    except OSError:
        return False


def acquire_instance_lock() -> bool:
    """True when this process won the scheduler slot; False = duplicate exits."""
    for _ in range(5):
        try:
            fd = os.open(INSTANCE_LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return True
        except FileExistsError:
            try:
                pid = int(INSTANCE_LOCK.read_text(encoding="ascii").strip())
            except (OSError, ValueError):
                pid = None
            if pid is not None and _pid_alive(pid):
                logger.info("another scheduler instance pid=%s running, exiting", pid)
                return False
            if pid is None:
                import time

                time.sleep(0.2)  # owner still writing its pid; wait briefly
                continue
            # stale lock: previous owner was killed
            INSTANCE_LOCK.unlink(missing_ok=True)
            continue
    logger.info("could not acquire scheduler lock, exiting")
    return False


def release_instance_lock() -> None:
    INSTANCE_LOCK.unlink(missing_ok=True)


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
    hot_recheck_seconds = max(settings.tencent_hot_recheck_minutes, 10) * 60
    next_hot_recheck = 0.0
    loop = asyncio.get_running_loop()

    logger.info("scheduler started; enabled=%s", [source for source, value in enabled.items() if value])
    async with heartbeat_context("collector-scheduler", lane="catalog"):
        while True:
            now = loop.time()
            # Fast-lane: re-check hot lists between full rounds so popular
            # software build-level updates surface within ~1h, not ~4h. Both
            # sources share one cadence but keep independent candidate sets.
            if (enabled["tencent"] or enabled["qihoo360"]) and now >= next_hot_recheck:
                for hot_source in ("tencent", "qihoo360"):
                    if not enabled.get(hot_source):
                        continue
                    try:
                        stats = await recheck_hot_source(hot_source, settings)
                        logger.info("hot recheck %s %s", hot_source, stats)
                    except Exception:
                        logger.exception("hot recheck failed %s", hot_source)
                next_hot_recheck = loop.time() + hot_recheck_seconds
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
    if not acquire_instance_lock():
        raise SystemExit(0)
    try:
        asyncio.run(scheduler_loop())
    finally:
        release_instance_lock()
