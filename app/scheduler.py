from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

from app.config import get_settings
from app.db import init_db
from app.services.collector_runner import recheck_hot_source, recheck_watch_source, run_collector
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


_WIN_EPOCH_DELTA = 11_644_473_600  # seconds between 1601-01-01 and 1970-01-01


def _win_process_created_unix(pid: int) -> float | None:
    # Creation-time signature of a live Windows process as unix seconds, or
    # None when the process is gone / cannot be inspected.
    import ctypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        created = ctypes.c_ulonglong()
        exit_t = ctypes.c_ulonglong()
        kernel_t = ctypes.c_ulonglong()
        user_t = ctypes.c_ulonglong()
        if not ctypes.windll.kernel32.GetProcessTimes(
            handle,
            ctypes.byref(created),
            ctypes.byref(exit_t),
            ctypes.byref(kernel_t),
            ctypes.byref(user_t),
        ):
            return None
        return created.value / 10_000_000 - _WIN_EPOCH_DELTA
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def _pid_is_scheduler_owner(pid: int, recorded_created_at: float | None) -> bool:
    # PID values are reused aggressively (especially on Windows), so liveness
    # alone is meaningless: after the true scheduler exits, whichever process
    # inherits its PID makes the lock look held forever and blocks restarts.
    # Confirm identity instead: on POSIX the owner's cmdline must mention this
    # module; on Windows the stored creation-time signature must match, falling
    # back to "created around the moment the lock was written" for old locks.
    if os.name != "nt":
        try:
            cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\x00")
        except OSError:
            return True  # cannot inspect; stay conservative
        return cmdline and b"app.scheduler" in cmdline
    created = _win_process_created_unix(pid)
    if created is None:
        return False  # died between the liveness probe and now
    if recorded_created_at is None:
        # Legacy bare-pid lock written before signatures existed. Identity
        # cannot be proven (PIDs are recycled; a phantom live pid born in the
        # same second once squatted on a legacy lock and blocked restarts),
        # so unverified locks never block a takeover.
        return False
    return abs(created - recorded_created_at) < 0.001


def acquire_instance_lock() -> bool:
    """True when this process won the scheduler slot; False = duplicate exits."""
    for attempt in range(12):
        try:
            fd = os.open(INSTANCE_LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            signature = f"{os.getpid()}:{_win_process_created_unix(os.getpid()) if os.name == 'nt' else ''}"
            os.write(fd, signature.encode("ascii"))
            os.close(fd)
            return True
        except FileExistsError:
            try:
                raw = INSTANCE_LOCK.read_text(encoding="ascii").strip()
                pid_part, _, created_part = raw.partition(":")
                pid = int(pid_part)
                recorded_created_at = float(created_part) if created_part else None
            except (OSError, ValueError):
                pid = None
            if (
                pid is not None
                and _pid_alive(pid)
                and _pid_is_scheduler_owner(pid, recorded_created_at)
            ):
                # The owner may be a *just-terminated* process: Windows keeps
                # the process object (and PID liveness) alive for a moment
                # after termination, so a restart can look like a live
                # duplicate and kill the new scheduler permanently. Wait a few
                # seconds for the zombie to drain before giving up.
                if attempt < 9:
                    import time

                    time.sleep(2.0)
                    continue
                logger.info("another scheduler instance pid=%s running, exiting", pid)
                return False
            if pid is None:
                import time

                time.sleep(0.2)  # owner still writing its pid; wait briefly
                continue
            # stale lock: previous owner was killed, or its PID was recycled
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
    loop = asyncio.get_running_loop()
    intervals = {
        "tencent": max(settings.tencent_interval_minutes, 1) * 60,
        "qihoo360": max(settings.qihoo360_interval_minutes, 1) * 60,
        "lenovo": max(settings.lenovo_interval_minutes, 1) * 60,
        "microsoft": max(settings.microsoft_interval_minutes, 1) * 60,
    }
    enabled = {
        "tencent": settings.tencent_enabled,
        "qihoo360": settings.qihoo360_enabled,
        "lenovo": settings.lenovo_enabled,
        "microsoft": settings.microsoft_enabled,
    }
    next_run = {source: 0.0 for source in intervals}
    hot_recheck_seconds = max(settings.tencent_hot_recheck_minutes, 10) * 60
    next_hot_recheck = 0.0
    # Hot lane mirrors the watch lane: one background task per source, with
    # hot_running as the single-source re-entry debounce. Only used when
    # settings.hot_recheck_background is on.
    hot_running = {"tencent": False, "qihoo360": False, "lenovo": False}
    hot_tasks: set[asyncio.Task] = set()
    # Watch lane: operator-curated list, staggered per source so both never
    # run at once, backgrounded (a 3000-item run would block the loop for
    # ~40+ min otherwise). 0 disables the lane entirely.
    watch_recheck_seconds = max(settings.watch_recheck_minutes, 1) * 60
    next_watch = {
        "tencent": 0.0,
        "qihoo360": loop.time() + 1800 if watch_recheck_seconds > 0 else 0.0,
        # Lenovo joins the watch lane staggered between qihoo360 and microsoft
        # so the passes interleave instead of piling up at one instant.
        "lenovo": loop.time() + 2700 if watch_recheck_seconds > 0 else 0.0,
        # Stagger microsoft behind qihoo360 so the two never overlap.
        "microsoft": loop.time() + 3600 if watch_recheck_seconds > 0 else 0.0,
    }
    watch_running = {
        "tencent": False,
        "qihoo360": False,
        "lenovo": False,
        "microsoft": False,
    }
    # asyncio keeps only a weak reference to a running task: without a strong
    # one here the watch pass can be garbage-collected mid-run.
    watch_tasks: set[asyncio.Task] = set()
    # Cross-lane cap for backgrounded hot/watch passes: a first boot fires 3
    # hot + up to 4 watch tasks and without the semaphore they would all hold
    # a DB session / collector client at once. Each pass stays bounded by its
    # own source's dynamic RPM/concurrency policy inside the runner.
    lane_slots = asyncio.Semaphore(max(1, settings.recheck_lane_concurrency))

    async def _watch_worker(source: str) -> None:
        try:
            async with lane_slots:
                stats = await recheck_watch_source(source, settings)
            logger.info("watch recheck %s %s", source, stats)
        except Exception:
            logger.exception("watch recheck failed %s", source)
        finally:
            watch_running[source] = False

    async def _hot_worker(source: str) -> None:
        try:
            async with lane_slots:
                stats = await recheck_hot_source(source, settings)
            logger.info("hot recheck %s %s", source, stats)
        except Exception:
            logger.exception("hot recheck failed %s", source)
        finally:
            hot_running[source] = False

    logger.info("scheduler started; enabled=%s", [source for source, value in enabled.items() if value])
    # This is the process the detail-poll budget actually applies to, so the
    # mismatch warning belongs in its log too (the API logs it at boot as well).
    for warning in settings.detail_poll_budget_warnings():
        logger.warning("configuration warning: %s", warning)
    async with heartbeat_context("collector-scheduler", lane="catalog"):
        while True:
            now = loop.time()
            # Fast-lane: re-check hot lists between full rounds so popular
            # software build-level updates surface within ~1h, not ~4h. All
            # sources share one cadence but keep independent candidate sets.
            if (
                enabled["tencent"]
                or enabled["qihoo360"]
                or enabled["lenovo"]
                or enabled["microsoft"]
            ) and now >= next_hot_recheck:
                if settings.hot_recheck_background:
                    # Backgrounded like the watch lane: a 3×300-detail pass
                    # (minutes at request pacing) must not freeze due full
                    # crawls and watch starts. The schedule flips immediately
                    # instead of after all three passes finish, so the period
                    # stays stable (interval, not interval + pass time);
                    # single-source re-entry is debounced by hot_running.
                    next_hot_recheck = now + hot_recheck_seconds
                    for hot_source in ("tencent", "qihoo360", "lenovo"):
                        if not enabled.get(hot_source) or hot_running[hot_source]:
                            continue
                        hot_running[hot_source] = True
                        task = asyncio.create_task(_hot_worker(hot_source))
                        hot_tasks.add(task)
                        task.add_done_callback(hot_tasks.discard)
                else:
                    # Legacy inline path: sequential awaits keep strict
                    # ordering but block the loop; kept verbatim behind the
                    # switch as a one-flip rollback.
                    for hot_source in ("tencent", "qihoo360", "lenovo"):
                        if not enabled.get(hot_source):
                            continue
                        try:
                            stats = await recheck_hot_source(hot_source, settings)
                            logger.info("hot recheck %s %s", hot_source, stats)
                        except Exception:
                            logger.exception("hot recheck failed %s", hot_source)
                    next_hot_recheck = loop.time() + hot_recheck_seconds
            # Watch lane: fire per source as an independent task so a long
            # watch run never delays hot rechecks or full crawls.
            if watch_recheck_seconds > 0:
                for w_source in ("tencent", "qihoo360", "lenovo", "microsoft"):
                    if not enabled.get(w_source):
                        continue
                    if now >= next_watch[w_source] and not watch_running[w_source]:
                        watch_running[w_source] = True
                        task = asyncio.create_task(_watch_worker(w_source))
                        watch_tasks.add(task)
                        task.add_done_callback(watch_tasks.discard)
                        next_watch[w_source] = loop.time() + watch_recheck_seconds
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
