"""One-shot backfill: restore full build versions for tencent listings.

The luban list API only reports a coarse version (11.178), and since the
detail-page enrichment stopped for known ids, store_listings.version_claimed
was truncated from the full build (11.178.5334.0) to the coarse form across
~35k tencent rows. This script re-fetches each detail page with the same
semantic parser the collector uses, and upgrades version_claimed when the
detail page carries a higher-precision or genuinely newer version.

Design constraints:
- Writes only version_claimed; never emits DiscoveryEvent rows (this is a
  precision restore, not a new update).
- Resumable: processed listing ids are persisted to a state file; rerunning
  continues from where it stopped instead of refetching.
- Auditable: every change is appended to a backup JSONL before it is written.
- Safe against the running collector: single sqlite3 writer with a busy
  timeout, batched commits, WAL-compatible.

Usage:
  .venv\\Scripts\\python scripts\\backfill_tencent_versions.py [--concurrency 6] [--delay 0.25] [--limit N] [--dry-run]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import time
from datetime import datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

logger = logging.getLogger("backfill_tencent_versions")

STATE_FILE = ROOT / "data" / "backfill_tencent_versions_state.json"
INSTANCE_LOCK = ROOT / "data" / "backfill_tencent_versions.lock"
DEFAULT_LOG_FILE = ROOT / "data" / "backfill_tencent_versions.log"

# Only rows whose stored version is coarse (<= 2 dotted segments) need a
# detail-page pass; 3+/4-segment rows already carry full builds.
CANDIDATE_SQL = """
    SELECT id, store_item_id, name, version_claimed, detail_url
    FROM store_listings
    WHERE source = 'tencent'
      AND detail_url IS NOT NULL AND detail_url != ''
      AND version_claimed IS NOT NULL AND version_claimed != ''
      AND (length(version_claimed) - length(replace(version_claimed, '.', '')) + 1) <= 2
    ORDER BY last_seen_at DESC
"""


def should_upgrade(old: str, new: str) -> bool:
    """True when the detail-page version should replace the stored one.

    Precision restore: new is the stored value written at higher precision
    (11.178 -> 11.178.5334.0). Genuine upgrade: new compares strictly newer
    (5.3 -> 5.4). Downgrades and unrelated parse artifacts never overwrite.
    """
    if not old or not new or old == new:
        return False
    try:
        from packaging.version import Version

        old_rel = Version(old).release
        new_rel = Version(new).release
    except Exception:
        return False
    if len(new_rel) > len(old_rel) and new_rel[: len(old_rel)] == old_rel:
        return True
    from app.algorithms.versions import version_is_newer

    return version_is_newer(new, old)


def looks_like_challenge(text: str) -> bool:
    lowered = text[:4000].casefold()
    return any(
        marker in lowered
        for marker in ("captcha", "access denied", "verify you are human", "安全验证", "访问过于频繁", "人机验证")
    )


class State:
    """Processed-id set with periodic persistence (crash-safe resume).

    dry=True keeps everything in memory so a --dry-run probe never marks
    rows as processed for the real run. Persistence is guarded by a
    cross-process file lock because the launch environment may run two
    instances of this script side by side; save() merges both instances'
    progress instead of letting one clobber the other.
    """

    def __init__(self, path: Path, dry: bool = False) -> None:
        self.path = path if not dry else None
        self.done: set[str] = set()
        self.stats: dict[str, int] = {}
        self._delta: dict[str, int] = {}  # stats accrued since last save
        self._dirty_since_save = 0
        if path.exists() and self.path is not None:
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                self.done = set(raw.get("done", []))
                self.stats = raw.get("stats", {})
                logger.info("resume: %d already processed, stats=%s", len(self.done), self.stats)
            except (ValueError, OSError) as exc:
                logger.warning("state file unreadable, starting fresh: %s", exc)

    def mark(self, listing_id: str, outcome: str) -> None:
        self.done.add(listing_id)
        self._delta[outcome] = self._delta.get(outcome, 0) + 1
        self._dirty_since_save += 1
        if self._dirty_since_save >= 200:
            self.save()

    def save(self) -> None:
        if self.path is None:
            return
        try:
            self._save_locked()
        except Exception:
            logger.exception("state save failed; continuing in-memory")
        self._dirty_since_save = 0

    def _save_locked(self) -> None:
        lock_path = self.path.with_suffix(".lock")
        with open(lock_path, "a+b") as lock_fh:
            import msvcrt

            # "a+" leaves the file position at EOF; locking must cover a
            # byte that actually exists, so seek to 0 first.
            lock_fh.seek(0)
            msvcrt.locking(lock_fh.fileno(), msvcrt.LK_LOCK, 1)
            try:
                merged_done = set(self.done)
                merged_stats = dict(self.stats)
                if self.path.exists():
                    try:
                        raw = json.loads(self.path.read_text(encoding="utf-8"))
                        merged_done |= set(raw.get("done", []))
                    except (ValueError, OSError):
                        pass  # keep in-memory state as the fallback
                for outcome, count in self._delta.items():
                    merged_stats[outcome] = merged_stats.get(outcome, 0) + count
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(
                    json.dumps({"done": sorted(merged_done), "stats": merged_stats}, ensure_ascii=False),
                    encoding="utf-8",
                )
                os.replace(tmp, self.path)
                self.done = merged_done
                self.stats = merged_stats
                self._delta = {}
            finally:
                lock_fh.seek(0)
                msvcrt.locking(lock_fh.fileno(), msvcrt.LK_UNLCK, 1)


def setup_logging(log_file: Path | None) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
    )
    if log_file:
        Path(log_file).parent.mkdir(parents=True, exist_ok=True)
        logging.getLogger().addHandler(logging.FileHandler(log_file, encoding="utf-8"))
    # httpx debug chatter drowns the progress lines.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


async def run(args: argparse.Namespace, log_file: Path | None) -> None:
    import sqlite3

    from app.collectors.base import CollectedItem
    from app.collectors.tencent import TencentCollector

    con = sqlite3.connect(str(ROOT / "data" / "radar.db"), timeout=30)
    con.execute("PRAGMA busy_timeout = 30000")
    rows = con.execute(CANDIDATE_SQL).fetchall()
    if args.limit > 0:
        rows = rows[: args.limit]
    logger.info("待处理 %d 条(段数<=2)", len(rows))

    state = State(STATE_FILE, dry=args.dry_run)
    pending = [r for r in rows if r[0] not in state.done]
    logger.info("剩余 %d 条(已完成 %d)", len(pending), len(rows) - len(pending))
    if not pending:
        logger.info("全部已完成，直接退出")
        return

    collector = TencentCollector()
    headers = {
        "User-Agent": collector.settings.user_agent,
        "From": collector.settings.contact_email,
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
        "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
    }
    # trust_env=False: this machine's duplicate-process wrapper can inject
    # proxy settings that stall collector traffic on a local proxy.
    client = httpx.AsyncClient(follow_redirects=True, timeout=30, trust_env=False, headers=headers)

    backup_fh = None
    if not args.dry_run:
        backup_path = ROOT / "data" / "backups" / f"backfill_tencent_versions_{datetime.now().strftime('%Y%m%d-%H%M%S')}.jsonl"
        backup_path.parent.mkdir(parents=True, exist_ok=True)
        backup_fh = open(backup_path, "a", encoding="utf-8")
        logger.info("backup file: %s", backup_path)

    semaphore = asyncio.Semaphore(max(1, args.concurrency))
    throttle_lock = asyncio.Lock()
    last_request_at = 0.0
    started = time.monotonic()

    async def fetch_one(row: tuple) -> tuple[str, str, str | None]:
        """Return (listing_id, outcome, new_version). Any per-row failure is
        contained: a single bad page must never kill the whole run."""
        nonlocal last_request_at
        listing_id, sid, name, old_version, detail_url = row
        try:
            async with semaphore:
                async with throttle_lock:
                    wait = args.delay - (time.monotonic() - last_request_at)
                    if wait > 0:
                        await asyncio.sleep(wait)
                    last_request_at = time.monotonic()
                try:
                    response = await client.get(detail_url)
                except Exception as exc:
                    logger.warning("fetch failed sid=%s %s: %s", sid, detail_url, exc)
                    return listing_id, "failed", None
                if response.status_code != 200:
                    logger.warning("http %s sid=%s %s", response.status_code, sid, detail_url)
                    return listing_id, "failed", None
                if looks_like_challenge(response.text):
                    logger.warning("challenge page sid=%s %s", sid, detail_url)
                    return listing_id, "blocked", None
                try:
                    base = CollectedItem(source="tencent", store_item_id=sid, name=name, version_claimed=old_version)
                    parsed = collector.parse_detail_page(response.text, str(response.url), base)
                except Exception as exc:  # parser must never kill the run
                    logger.warning("parse failed sid=%s: %s", sid, exc)
                    return listing_id, "failed", None
                new_version = parsed.version_claimed
                if not new_version:
                    return listing_id, "no_version", None
                if new_version == old_version:
                    return listing_id, "same", None
                if not should_upgrade(old_version, new_version):
                    logger.info("skip downgrade/less-precise sid=%s %s -> %s", sid, old_version, new_version)
                    return listing_id, "skip", None
                return listing_id, "updated", new_version
        except Exception as exc:  # last-resort containment
            logger.warning("unexpected error sid=%s: %s", sid, exc)
            return listing_id, "failed", None

    def write_batch(results: list[tuple[str, str, str | None]]) -> None:
        for (listing_id, outcome, new_version), row in zip(results, batch):
            if outcome == "updated":
                _, sid, name, old_version, _ = row
                logger.info("upgrade sid=%s %s -> %s", sid, old_version, new_version)
                if not args.dry_run:
                    assert backup_fh is not None
                    backup_fh.write(
                        json.dumps(
                            {"id": listing_id, "sid": sid, "name": name, "old_version": old_version, "new_version": new_version},
                            ensure_ascii=False,
                        )
                        + "\n"
                    )
                    con.execute("UPDATE store_listings SET version_claimed = ? WHERE id = ?", (new_version, listing_id))
            state.mark(listing_id, outcome)

    batch: list[tuple] = []
    processed = 0
    try:
        for row in pending:
            batch.append(row)
            if len(batch) >= args.concurrency * 4:
                results = await asyncio.gather(*(fetch_one(r) for r in batch))
                write_batch(results)
                processed += len(batch)
                con.commit()
                if backup_fh is not None:
                    backup_fh.flush()
                logger.info("进度 %d/%d %s", processed, len(pending), state.stats)
                batch = []
        if batch:
            results = await asyncio.gather(*(fetch_one(r) for r in batch))
            write_batch(results)
            processed += len(batch)
            con.commit()
    except Exception:
        logger.exception("backfill crashed at processed=%d; state saved for resume", processed)
        state.save()

    state.save()
    con.close()
    if backup_fh is not None:
        backup_fh.close()
    logger.info("完成 %.1fs, 统计=%s", time.monotonic() - started, state.stats)
    if not args.dry_run:
        logger.info("备份文件: %s", backup_fh.name if backup_fh else "N/A")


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


class InstanceLock:
    """Single-writer guard for the state file and database batches.

    The launch environment may start the same command twice (two interpreter
    copies sharing a job object); O_EXCL makes exactly one instance win the
    lock. A stale lock (killed process) is detected via the recorded pid.
    """

    def __init__(self, path: Path) -> None:
        self.path = path

    def acquire(self) -> bool:
        for attempt in range(5):  # brief retries absorb the duplicate-launch race
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
                return True
            except FileExistsError:
                pid = self._read_pid(self.path)
                if pid is not None and _pid_alive(pid):
                    logger.info("another instance pid=%s running, exiting", pid)
                    return False
                if pid is None:
                    # owner created the file but has not written its pid yet;
                    # wait instead of deleting a live owner's lock
                    time.sleep(0.2)
                    continue
                # stale lock: previous owner was killed
                self.path.unlink(missing_ok=True)
                continue
        logger.info("could not acquire instance lock, exiting")
        return False

    @staticmethod
    def _read_pid(path: Path) -> int | None:
        """Return the recorded pid; None while the file is being written,
        0 when the content is unreadable (deletable as stale)."""
        try:
            text = path.read_text(encoding="ascii").strip()
        except OSError:
            return None
        if not text:
            return None
        try:
            return int(text)
        except ValueError:
            return 0

    def release(self) -> None:
        self.path.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--concurrency", type=int, default=6, help="parallel detail fetches")
    parser.add_argument("--delay", type=float, default=0.25, help="minimum gap between request starts (seconds)")
    parser.add_argument("--limit", type=int, default=0, help="process at most N rows (debug)")
    parser.add_argument("--dry-run", action="store_true", help="resolve pages but do not write the database")
    parser.add_argument("--log-file", type=str, default=str(DEFAULT_LOG_FILE), help="append log file ('' disables)")
    args = parser.parse_args()
    log_file = Path(args.log_file) if args.log_file else None
    setup_logging(log_file)
    lock = InstanceLock(INSTANCE_LOCK)
    if not lock.acquire():
        return
    try:
        asyncio.run(run(args, log_file))
    finally:
        lock.release()


if __name__ == "__main__":
    main()