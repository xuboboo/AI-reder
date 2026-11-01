from __future__ import annotations

import asyncio
import logging
import os
import signal
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import select

from app.collectors import COLLECTOR_TYPES
from app.config import get_settings
from app.db import SessionLocal, init_db
from app.models import CrawlRun, CrawlStatus, SourceState
from app.services.collector_runner import (
    _lease_owner_alive,
    make_lease_owner,
    recheck_hot_source,
    recheck_watch_source,
    run_collector,
)
from app.services.heartbeat import heartbeat_context
from app.source_registry import SOURCE_REGISTRY
from app.timeutil import ensure_utc

logger = logging.getLogger(__name__)

# Operator stop protocol: restart tooling creates this file, the loop drains
# (leases released, owned RUNNING runs closed) and exits cleanly. Signals are
# the in-process alternative; the file works for detached Windows processes
# that share no console.
STOP_FILE = Path(__file__).resolve().parent.parent / "data" / "scheduler.stop"

# Guard against duplicate scheduler instances. The launch environment may
# start the same command twice (two interpreter copies in one job object);
# the duplicate must exit instead of racing for source leases.
INSTANCE_LOCK = Path(__file__).resolve().parent.parent / "data" / "scheduler.lock"


def _pid_alive(pid: int) -> bool:
    # Share the exit-code-aware Windows probe; an exited process object can
    # remain open long after its worker has stopped.
    from app.services.collector_runner import _pid_alive as process_alive
    return process_alive(pid)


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
            # 容器重启后进程号会被复用（常回到 7）：上一代进程遗留的锁文件里
            # 记的正是“我们自己”的 PID，存活探测命中自身会让调度器永远认为有
            # 另一个实例在跑，从而在重启循环里再也起不来。
            if pid is not None and pid == os.getpid():
                INSTANCE_LOCK.unlink(missing_ok=True)
                continue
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


async def _stop_watcher(stop_event: asyncio.Event) -> None:
    """Poll the operator stop-file; scripts restart via file, not signals."""
    while not stop_event.is_set():
        if STOP_FILE.exists():
            logger.info("stop file detected: %s", STOP_FILE)
            stop_event.set()
            return
        await asyncio.sleep(2.0)


def _install_stop_signal_handlers(stop_event: asyncio.Event) -> None:
    """Best-effort SIGINT/SIGBREAK -> stop_event.

    asyncio does not implement add_signal_handler on Windows (Proactor), so
    the plain signal module is used; SIGBREAK is what taskkill-less restarts
    and closed consoles deliver. SIGINT replaces the default KeyboardInterrupt
    with the same cooperative stop, so Ctrl+C now drains instead of stranding
    the in-flight crawl as an orphan row.
    """
    loop = asyncio.get_running_loop()

    def _request_stop(signum, frame) -> None:  # noqa: ARG001 (signal ABI)
        loop.call_soon_threadsafe(stop_event.set)

    # SIGTERM is what "docker stop" / "compose up --recreate" delivers. Without
    # it the process dies immediately, leaving the source lease (300 minutes in
    # production) and an open RUNNING crawl row behind, so the recreated
    # scheduler cannot collect until the lease expires.
    for sig in (signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGBREAK", None)):
        if sig is None:
            continue
        try:
            signal.signal(sig, _request_stop)
        except (OSError, ValueError):  # not the main thread / unsupported
            logger.warning("could not install stop handler for signal %s", sig)


def _same_lease_process(recorded: str | None, owner: str) -> bool:
    if recorded == owner:
        return True
    a, b = str(recorded or "").split(":"), owner.split(":")
    if len(a) != 4 or len(b) != 4:
        return False  # legacy identities without creation time cannot prove a match
    try:
        return a[0].casefold() == b[0].casefold() and int(a[1]) == int(b[1]) and abs(float(a[2]) - float(b[2])) < 0.001
    except ValueError:
        return False


async def _reclaim_dead_predecessor_runs(owner: str) -> int:
    """Close leases / RUNNING rows left by a predecessor that is provably dead.

    A hard kill (SIGKILL, OOM) skips _graceful_drain. When the replacement runs
    on the same stable lease host (custom compose hostname / RADAR_LEASE_HOST)
    it can prove the old pid+epoch is gone and reclaim immediately; anything
    owned by another service, another host, or an unreadable owner is left for
    the normal expiry path. Only the proven-dead case is touched.
    """
    released = 0
    async with SessionLocal() as session:
        states = list(
            (await session.scalars(select(SourceState).with_for_update())).all()
        )
        for state in states:
            recorded = state.lease_owner
            if not recorded or recorded == owner:
                continue
            if _lease_owner_alive(recorded) is False:
                state.lease_owner = None
                state.lease_expires_at = None
        now = datetime.now(timezone.utc)
        runs = list(
            (await session.scalars(select(CrawlRun).where(CrawlRun.status == CrawlStatus.RUNNING))).all()
        )
        for run in runs:
            recorded = (run.metadata_json or {}).get("lease_owner")
            if not recorded or recorded == owner:
                continue
            if _lease_owner_alive(recorded) is False:
                run.status = CrawlStatus.FAILED
                run.finished_at = now
                run.message = "predecessor died before this scheduler started; reclaimed"
                released += 1
        await session.commit()
    if released:
        logger.info("reclaimed %d crawl run(s) from a dead predecessor", released)
    return released


async def _graceful_drain(owner: str) -> int:
    """Release the leases and close the RUNNING runs THIS process owns.

    A force-killed scheduler leaves both behind: the lease blocks the next
    scheduled run until expiry, and the RUNNING CrawlRun is only reclaimed as
    an orphan after lease+10min (the 2026-09-24 restart stranded a lenovo run
    row for ~2.6h and a dead scheduler once stalled discovery for ~21h). A
    graceful stop cleans both in one pass keyed on the owner id, so restart
    tooling that waits for a graceful exit never leaves orphans behind.
    """
    released = 0
    async with SessionLocal() as session:
        states = list(
            (await session.scalars(select(SourceState).order_by(SourceState.source).with_for_update())).all()
        )
        for state in states:
            if not _same_lease_process(state.lease_owner, owner):
                continue
            state.lease_owner = None
            state.lease_expires_at = None
        now = datetime.now(timezone.utc)
        runs = list(
            (await session.scalars(select(CrawlRun).where(CrawlRun.status == CrawlStatus.RUNNING))).all()
        )
        for run in runs:
            if not _same_lease_process((run.metadata_json or {}).get("lease_owner"), owner):
                continue
            run.status = CrawlStatus.FAILED
            run.finished_at = now
            run.message = "scheduler graceful shutdown"
            released += 1
        await session.commit()
    return released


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


# A skip is "source busy / gated", not "source broken". Backing off two whole
# periods turned a 20-second restart collision into four hours with no discovery
# walk; retry a busy source quickly instead.
BUSY_SKIP_RETRY_SECONDS = 60.0


def _status_name(result: object) -> str:
    return getattr(getattr(result, "status", None), "name", "")


def _skip_retry_seconds(
    result: object, interval_seconds: float, *, now: datetime | None = None
) -> float:
    """Delay before retrying a SKIPPED source.

    - health gate with a retry_at: wait until then (capped at one period);
    - any other gate (no retry_at): one period, to avoid a SKIPPED row/minute;
    - busy lease: a short retry, so a restart collision heals in about a minute.
    """
    current = now or datetime.now(timezone.utc)
    metadata = getattr(result, "metadata_json", None) or {}
    retry_at = metadata.get("retry_at") if isinstance(metadata, dict) else None
    if retry_at:
        try:
            target = ensure_utc(datetime.fromisoformat(str(retry_at)))
        except (TypeError, ValueError):
            target = None
        if target is not None:
            delay = (target - current).total_seconds()
            return max(BUSY_SKIP_RETRY_SECONDS, min(delay, interval_seconds))
    message = str(getattr(result, "message", "") or "")
    if message.startswith("source health gate"):
        return float(interval_seconds)
    return BUSY_SKIP_RETRY_SECONDS


async def scheduler_loop() -> None:
    settings = get_settings()
    await init_db()
    loop = asyncio.get_running_loop()
    source_definitions = [SOURCE_REGISTRY[source] for source in COLLECTOR_TYPES]
    intervals = {
        definition.key: max(int(getattr(settings, definition.interval_setting)), 1) * 60
        for definition in source_definitions
    }
    enabled = {
        definition.key: bool(getattr(settings, definition.enabled_setting, True))
        for definition in source_definitions
    }
    next_run = {source: 0.0 for source in intervals}
    independent_schedule = bool(getattr(settings, "collector_independent_schedule", False))
    running_sources: set[str] = set()
    scheduled_tasks: set[asyncio.Task] = set()
    hot_recheck_seconds = max(settings.tencent_hot_recheck_minutes, 10) * 60
    next_hot_recheck = {source: 0.0 for source in COLLECTOR_TYPES}
    lane_locks = {source: asyncio.Lock() for source in COLLECTOR_TYPES}
    # Hot lane mirrors the watch lane: one background task per source, with
    # hot_running as the single-source re-entry debounce. Only used when
    # settings.hot_recheck_background is on.
    hot_running = {source: False for source in COLLECTOR_TYPES}
    hot_tasks: set[asyncio.Task] = set()
    # Watch lane: operator-curated list, staggered per active source so passes
    # interleave instead of piling up at one instant.
    watch_recheck_seconds = max(settings.watch_recheck_minutes, 0) * 60
    offsets = {"tencent": 0, "qihoo360": 1800, "lenovo": 2700}
    next_watch = {
        source: loop.time() + min(offsets.get(source, 0), watch_recheck_seconds * offsets.get(source, 0) / 3600)
        if watch_recheck_seconds > 0 else 0.0
        for source in COLLECTOR_TYPES
    }
    watch_running = {source: False for source in COLLECTOR_TYPES}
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
            async with lane_locks[source]:
                async with lane_slots:
                    started = loop.time()
                    stats = await recheck_watch_source(source, settings)
            # A busy source is deferred, not considered a completed interval.
            next_watch[source] = (
                loop.time() + 30 if stats.get("skipped") in {-4, -7}
                else started + watch_recheck_seconds
            )
            logger.info("watch recheck %s %s", source, stats)
        except Exception:
            next_watch[source] = loop.time() + 60
            logger.exception("watch recheck failed %s", source)
        finally:
            watch_running[source] = False

    async def _hot_worker(source: str) -> None:
        try:
            async with lane_locks[source]:
                async with lane_slots:
                    stats = await recheck_hot_source(source, settings)
            # A busy source is deferred, not considered a completed interval.
            next_hot_recheck[source] = loop.time() + (30 if stats.get("skipped") in {-4, -7} else hot_recheck_seconds)
            logger.info("hot recheck %s %s", source, stats)
        except Exception:
            next_hot_recheck[source] = loop.time() + 60
            logger.exception("hot recheck failed %s", source)
        finally:
            hot_running[source] = False

    catalog_deadlines: dict[str, str] = {}

    async def _scheduled_source_worker(source: str) -> None:
        started_at = datetime.now(timezone.utc)
        started_monotonic = loop.time()
        due_monotonic = next_run[source]
        catalog_deadlines[source] = (started_at + timedelta(minutes=max(1, settings.collector_lease_minutes))).isoformat()
        logger.info(
            "collector scheduled start source=%s due_monotonic=%.3f started_at=%s lag_seconds=%.1f",
            source, due_monotonic, started_at.isoformat(), max(0.0, started_monotonic - due_monotonic),
        )
        try:
            _source, result = await _run_source(source)
            # 审计 D4：退避只看源侧失败——异常或未达 SUCCEEDED（走查截断/
            # item 错误超阈的 PARTIAL）才把下次爬取推迟一倍；item 级小错误
            # 的 SUCCEEDED 轮不再触发退避。
            if isinstance(result, Exception):
                multiplier = 2
            else:
                status_name = getattr(getattr(result, "status", None), "name", "")
                multiplier = 1 if status_name == "SUCCEEDED" else 2
            # The configured period is a start-to-start cadence. If a crawl
            # runs longer than its period, the next loop launches immediately
            # after the lease is released rather than adding another period.
            next_run[source] = started_monotonic + intervals[source] * multiplier
            logger.info(
                "collector scheduled finish source=%s next_due_monotonic=%.3f duration_seconds=%.1f",
                source, next_run[source], (datetime.now(timezone.utc) - started_at).total_seconds(),
            )
        finally:
            catalog_deadlines.pop(source, None)
            running_sources.discard(source)

    async def _launch_independent_due() -> None:
        if not independent_schedule:
            return
        now = loop.time()
        due = [source for source in intervals if enabled[source] and source not in running_sources and now >= next_run[source]]
        for source in due:
            running_sources.add(source)
            task = asyncio.create_task(_scheduled_source_worker(source))
            scheduled_tasks.add(task)
            task.add_done_callback(scheduled_tasks.discard)

    # This is the process the detail-poll budget actually applies to, so the
    # mismatch warning belongs in its log too (the API logs it at boot as well).
    for warning in settings.detail_poll_budget_warnings():
        logger.warning("configuration warning: %s", warning)
    stop_event = asyncio.Event()
    _install_stop_signal_handlers(stop_event)
    owner = make_lease_owner()
    try:
        await _reclaim_dead_predecessor_runs(owner)
    except Exception:
        logger.exception("startup reclaim of dead predecessor runs failed; continuing")
    stop_watcher = asyncio.create_task(_stop_watcher(stop_event))
    try:
        async with heartbeat_context("collector-scheduler", lane="catalog", metadata={"catalog_deadlines": catalog_deadlines}):
            logger.info("scheduler started pid=%s", os.getpid())
            while not stop_event.is_set():
                await _launch_independent_due()
                now = loop.time()
                # Fast-lane: re-check hot lists between full rounds so popular
                # software build-level updates surface within ~1h, not ~4h. All
                # sources share one cadence but keep independent candidate sets.
                if any(enabled.get(src) and now >= due for src, due in next_hot_recheck.items()):
                    if settings.hot_recheck_background:
                        # Backgrounded like the watch lane: a 3×300-detail pass
                        # (minutes at request pacing) must not freeze due full
                        # crawls and watch starts. Each source schedules its next
                        # pass after completion, or retries a busy source in 30s;
                        # single-source re-entry is debounced by hot_running.
                        for hot_source in COLLECTOR_TYPES:
                            if not enabled.get(hot_source) or hot_running[hot_source] or now < next_hot_recheck[hot_source]:
                                continue
                            hot_running[hot_source] = True
                            task = asyncio.create_task(_hot_worker(hot_source))
                            hot_tasks.add(task)
                            task.add_done_callback(hot_tasks.discard)
                    else:
                        # Legacy inline path: sequential awaits keep strict
                        # ordering but block the loop; kept verbatim behind the
                        # switch as a one-flip rollback.
                        for hot_source in COLLECTOR_TYPES:
                            if not enabled.get(hot_source) or now < next_hot_recheck[hot_source]:
                                continue
                            try:
                                stats = await recheck_hot_source(hot_source, settings)
                                next_hot_recheck[hot_source] = loop.time() + (30 if stats.get("skipped") in {-4, -7} else hot_recheck_seconds)
                                logger.info("hot recheck %s %s", hot_source, stats)
                            except Exception:
                                next_hot_recheck[hot_source] = loop.time() + 60
                                logger.exception("hot recheck failed %s", hot_source)
                # Watch lane: fire per source as an independent task so a long
                # watch run never delays hot rechecks or full crawls.
                if watch_recheck_seconds > 0:
                    for w_source in COLLECTOR_TYPES:
                        if not enabled.get(w_source):
                            continue
                        if now >= next_watch[w_source] and not watch_running[w_source]:
                            watch_running[w_source] = True
                            task = asyncio.create_task(_watch_worker(w_source))
                            watch_tasks.add(task)
                            task.add_done_callback(watch_tasks.discard)
                            next_watch[w_source] = loop.time() + watch_recheck_seconds
                if independent_schedule:
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=5)
                        break
                    except asyncio.TimeoutError:
                        continue
                due = [source for source in intervals if enabled[source] and now >= next_run[source]]
                if due:
                    # gather() returns a Future (not a coroutine), so it joins
                    # asyncio.wait directly; create_task(gather(...)) would
                    # raise "a coroutine was expected, got <_GatheringFuture>".
                    crawl = asyncio.gather(*(_run_source(source) for source in due))
                    stop_wait = asyncio.create_task(stop_event.wait())
                    done, _pending = await asyncio.wait(
                        {crawl, stop_wait}, return_when=asyncio.FIRST_COMPLETED
                    )
                    if crawl in done:
                        # The round finished before the stop request: process it
                        # normally, then let the loop top see the stop flag.
                        stop_wait.cancel()
                        results = crawl.result()
                        for source, result in results:
                            # Avoid hammering a failing source while still recovering automatically.
                            # 审计 D4：同独立调度路径，退避只看源侧失败。
                            if isinstance(result, Exception):
                                multiplier = 2
                            else:
                                status_name = getattr(getattr(result, "status", None), "name", "")
                                multiplier = 1 if status_name == "SUCCEEDED" else 2
                            next_run[source] = loop.time() + min(intervals[source] * multiplier, intervals[source] * 6)
                    else:
                        # Stop requested mid-round: cancelling propagates into
                        # run_collector; the drain below releases the leases and
                        # closes the stranded RUNNING rows keyed on our owner id
                        # instead of waiting out the lease+orphan windows.
                        logger.info("stop requested mid-round; cancelling due runs %s", due)
                        crawl.cancel()
                        await asyncio.gather(crawl, return_exceptions=True)
                        break
                else:
                    # Polite idle wait that wakes instantly on a stop request.
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=15)
                        break
                    except asyncio.TimeoutError:
                        pass
    finally:
        stop_watcher.cancel()
        # 审计 D3：全量轮 worker（scheduled_tasks）必须与 hot/watch 一道
        # 取消并等待——否则 drain 已释放租约/关闭 RUNNING 行后，旧进程的
        # worker 仍逐条 commit，finalize 还会覆写终态（僵尸写）。取消会
        # 传播进 run_collector，与 mid-round 停止路径（:441-448）语义一致。
        lane_tasks = [
            task
            for task in (*hot_tasks, *watch_tasks, *scheduled_tasks)
            if not task.done()
        ]
        for task in lane_tasks:
            task.cancel()
        if lane_tasks:
            await asyncio.gather(*lane_tasks, return_exceptions=True)
        # The stop file must go even on a hard cancellation path, or the next
        # boot would read it as a stop request and exit immediately.
        STOP_FILE.unlink(missing_ok=True)
        try:
            released = await asyncio.shield(_graceful_drain(owner))
            logger.info("scheduler stopped gracefully; released_runs=%d", released)
        except asyncio.CancelledError:
            logger.warning("graceful drain interrupted; maintenance worker will reclaim")
        except Exception:
            logger.exception("graceful drain failed; maintenance worker will reclaim")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    if not acquire_instance_lock():
        raise SystemExit(0)
    try:
        asyncio.run(scheduler_loop())
    finally:
        release_instance_lock()
