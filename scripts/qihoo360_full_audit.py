"""360 official full-catalog audit worker (Playwright).

The mainList category pages only render page 1 server-side (?page= is ignored)
and paginate through client-side JS, so a bare HTTP walk cannot reach the
~29k official catalog. This worker drives a real headless browser to flip
every category to its data-total, producing a full sid snapshot that is
compared against the catalog for genuine new software and removals.

Storage lives under E:\\radar-qihoo360\\snapshots (override with
Q360_AUDIT_DIR). Schedule twice a day (e.g. 03:30 / 15:30); it is
platform-neutral (Windows / Linux / Docker).

Usage:
    python scripts/qihoo360_full_audit.py --capture     # flip pages -> snapshot json
    python scripts/qihoo360_full_audit.py --compare     # snapshot vs catalog -> report
    python scripts/qihoo360_full_audit.py --verify [PATH]  # integrity gate, exit 0/2
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

AUDIT_DIR = Path(os.environ.get("Q360_AUDIT_DIR", r"E:\radar-qihoo360\snapshots"))
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
# slug, 中文名 — mirrors app/collectors/qihoo360.py
CATEGORIES: list[tuple[str, str]] = [
    ("xtgj", "系统工具"), ("bgrj", "办公软件"), ("qtfl", "网络软件"), ("txtx", "图形图像"),
    ("sprj", "视频软件"), ("jyxx", "学习教育"), ("yyrj", "应用软件"), ("bckf", "编程开发"),
    ("wlyy", "网络应用"), ("wlyx", "网络游戏"), ("yxyl", "游戏软件"), ("wygp", "网票工具"),
    ("ydfy", "阅读翻译"), ("yskl", "压缩录音"), ("ltgj", "聊天工具"), ("ztbz", "主题壁纸"),
    ("sjsm", "手机数码"), ("aqsd", "安全杀毒"), ("xzgj", "下载工具"), ("aizq", "AI 助手"),
]
ROW_RE = re.compile(r"/([a-z0-9]{4,8})/(\d+)\.html")


def _latest_snapshot() -> Path | None:
    if not AUDIT_DIR.exists():
        return None
    files = sorted(AUDIT_DIR.glob("q360_snapshot_*.json"))
    return files[-1] if files else None


def _flip_category(pg, slug: str, name: str, total: int, catalog: dict) -> int:
    """Flip one category to its data-total via the JS pagination, accumulating
    sids into `catalog`. Retries up to two full passes if the walk stalls.
    Returns the number of rows collected this pass."""
    collected = 0
    guard = 0
    last_keys: set[str] = set()
    stalls = 0
    while guard < total + 120:
        rows = pg.eval_on_selector_all(
            "ul.mainList a",
            """els => els.map(a => {
                const m = (a.getAttribute('href') || '').match(/\\/([a-z0-9]{4,8})\\/(\\d+)\\.html/);
                if (!m) return null;
                const h = a.querySelector('h3[title]') || a.querySelector('h3') || a.querySelector('h1');
                const raw = (h ? (h.getAttribute('title') || h.textContent) : (a.getAttribute('title') || a.textContent)) || '';
                return [m[2], raw.replace(/\\s+/g, ' ').trim()];
            }).filter(Boolean)""",
        )
        keys = {sid for sid, _nm in rows}
        if keys and keys == last_keys:
            stalls += 1
            if stalls >= 3:  # stuck on a page (blocked / end reached)
                break
        else:
            stalls = 0
        last_keys = keys
        for sid, row_name in rows:
            entry = catalog.setdefault(sid, {"slug": slug, "category": name})
            # A sid may appear in several categories (duplicate tail pages);
            # keep the first non-empty name ever seen.
            if row_name and not entry.get("name"):
                entry["name"] = row_name
        collected += len(rows)
        if total and collected >= total:
            break
        try:
            nxt = pg.locator(".pagination .next").first
            if nxt.count() == 0 or not nxt.is_visible():
                break
            nxt.click(timeout=4000)
        except Exception:
            break
        pg.wait_for_timeout(900)
        guard += 1
    return collected


def capture(categories: list[tuple[str, str]] | None = None) -> Path:
    from playwright.sync_api import sync_playwright

    AUDIT_DIR.mkdir(parents=True, exist_ok=True)
    categories = categories or CATEGORIES
    catalog: dict[str, dict] = {}
    category_stats: dict[str, dict] = {}

    with sync_playwright() as p:
        b = p.chromium.launch(headless=True, args=["--disable-blink-features=AutomationControlled"])
        ctx = b.new_context(user_agent=UA, locale="zh-CN")
        pg = ctx.new_page()
        for slug, name in categories:
            seen = 0
            total = 0
            for attempt in range(3):  # whole-category retry
                pg.goto(f"https://baoku.360.cn/{slug}/", timeout=45000)
                pg.wait_for_timeout(1500)
                total = int(pg.locator("ul.mainList").get_attribute("data-total") or 0)
                seen = _flip_category(pg, slug, name, total, catalog)
                if total == 0 or seen >= total:
                    break
                print(f"  retry {slug}: collected={seen} total={total}", flush=True)
            category_stats[slug] = {"name": name, "data_total": total, "collected": seen}
            print(f"[{slug}] total={total} collected={seen}", flush=True)
        b.close()

    snapshot = AUDIT_DIR / f"q360_snapshot_{datetime.now():%Y%m%d_%H%M}.json"
    snapshot.write_text(
        json.dumps(
            {"captured_at": datetime.now(timezone.utc).isoformat(), "categories": category_stats, "sids": catalog},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    print(f"snapshot saved: {snapshot} rows={len(catalog)}")
    return snapshot


def compare(snapshot_path: Path | None = None) -> int:
    import asyncio
    import logging

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    from app.config import get_settings
    from app.db import SessionLocal
    from app.models import SourceExclusion, SourceState, StoreListing
    from sqlalchemy import select

    snapshot_path = snapshot_path or _latest_snapshot()
    if not snapshot_path:
        print("no snapshot found; run --capture first")
        return 1
    data = json.loads(snapshot_path.read_text(encoding="utf-8"))
    snapshot_sids = set(data["sids"].keys())
    print(f"snapshot {snapshot_path.name}: {len(snapshot_sids)} sids")

    async def _run() -> None:
        from app.collectors.base import CollectedItem
        from app.collectors.qihoo360 import Qihoo360Collector
        from app.config import get_settings
        from app.services.collector_runner import _scan_qihoo360_snapshot_misses, _upsert_item

        settings = get_settings()
        async with SessionLocal() as session:
            rows = await session.execute(
                select(StoreListing.store_item_id).where(StoreListing.source == "qihoo360")
            )
            known = set(rows.scalars().all())
            ex_rows = await session.execute(
                select(SourceExclusion.store_item_id).where(SourceExclusion.source == "qihoo360")
            )
            excluded = set(ex_rows.scalars().all())
        new = sorted(snapshot_sids - known)
        # Stale exclusions: a sid permanently excluded (dead/placeholder/"榜单
        # 独有") that the OFFICIAL snapshot now lists again is a live product —
        # un-exclude it so it can be (re)discovered. Keeps exclusions honest
        # against the official catalog instead of drifting into a black hole.
        stale_ex = excluded & snapshot_sids
        if stale_ex:
            ex_ids = list(stale_ex)
            async with SessionLocal() as session:
                await session.execute(
                    __import__("sqlalchemy").delete(SourceExclusion).where(
                        SourceExclusion.source == "qihoo360",
                        SourceExclusion.store_item_id.in_(ex_ids),
                    )
                )
                await session.commit()
            print("un-excluded (official member returned):", len(stale_ex))
        gone = known - snapshot_sids
        print("catalog known:", len(known), "| excluded:", len(excluded))
        print("NEW candidates:", len(new), "| GONE:", len(gone), "| sample gone:", sorted(gone)[:8])

        # Verify + ingest the NEW candidates through the normal upsert so all
        # precision gates apply (soft-404, 48h window, entity dedup, one-shot).
        logger = __import__("logging").getLogger("q360_audit")
        async with Qihoo360Collector(settings=settings) as collector:
            async with SessionLocal() as session:
                for sid in new:
                    slug = (data["sids"].get(sid) or {}).get("slug", "xtgj")
                    page = f"https://baoku.360.cn/{slug}/{sid}.html"
                    item = CollectedItem(
                        source="qihoo360", store_item_id=sid, name="",
                        detail_url=page, evidence_url=page,
                        raw_metadata={"manifest_import": False, "audit_discovered": True},
                    )
                    try:
                        response = await collector.fetch(page)
                        item = collector.parse_detail_page(response.text, str(response.url), item)
                        if not item.name:
                            continue
                        item.detail_url = page
                        item.evidence_body = response.content
                        item.evidence_status = response.status_code
                        item.evidence_content_type = response.headers.get("content-type")
                        item.evidence_headers = dict(response.headers)
                        item.raw_metadata["detail_verified"] = True
                        outcome = await _upsert_item(session, item, notify=True, collector=collector)
                        await session.commit()
                        logger.info("new-slot %s %s -> %s", sid, item.name[:20], outcome.status)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("new-slot %s failed: %s", sid, exc)
                        await session.rollback()

        # Snapshot-miss delisting: only a COMPLETE capture may drive it — a
        # partial walk must never look like mass absence. The scan carries
        # its own storm breakers; the dry-run default lives in settings.
        if not _categories_complete(data):
            print("walk INCOMPLETE (a category missed its data-total) — delist scan skipped")
            return
        async with SessionLocal() as session:
            baseline_ready = (
                await session.scalar(
                    select(SourceState.baseline_completed_at).where(SourceState.source == "qihoo360")
                )
            ) is not None
            delist_stats = await _scan_qihoo360_snapshot_misses(
                session,
                snapshot_sids=snapshot_sids,
                excluded_ids=excluded,
                slug_by_category={name: slug for slug, name in CATEGORIES},
                notify=baseline_ready,
            )
            await session.commit()
        print("delist scan:", delist_stats)

    asyncio.run(_run())
    return 0


def _categories_complete(data: dict) -> bool:
    """Every captured category reached its server-reported data-total.

    A partial walk must never look like mass absence downstream: both the
    delist scan and the import step depend on the capture having paged
    every category to its end.
    """
    cat_stats = data.get("categories") or {}
    return bool(cat_stats) and all(
        (st or {}).get("data_total", 0) > 0
        and (st or {}).get("collected", 0) >= (st or {}).get("data_total", 0)
        for st in cat_stats.values()
    )


def verify_snapshot(snapshot_path: Path | None = None) -> int:
    """Integrity gate for automation (--verify): exit 0 = safe to import.

    Fails (exit 2) when the capture is incomplete or the sid count collapsed
    versus the previous complete snapshot — a partial capture or a store-side
    catalog incident must stop the weekly chain before import/delisting ever
    consume the file.
    """
    snapshot_path = snapshot_path or _latest_snapshot()
    if not snapshot_path or not snapshot_path.exists():
        print("VERIFY FAIL: no snapshot found")
        return 2
    data = json.loads(snapshot_path.read_text(encoding="utf-8"))
    if not _categories_complete(data):
        bad = {
            slug: {"data_total": (st or {}).get("data_total"), "collected": (st or {}).get("collected")}
            for slug, st in (data.get("categories") or {}).items()
            if not (
                (st or {}).get("data_total", 0) > 0
                and (st or {}).get("collected", 0) >= (st or {}).get("data_total", 0)
            )
        }
        print(f"VERIFY FAIL: incomplete categories: {bad}")
        return 2
    sids = len(data.get("sids") or {})
    floor = 25000
    prev = None
    for candidate in reversed(sorted(AUDIT_DIR.glob("q360_snapshot_*.json"))):
        if candidate != snapshot_path:
            prev = candidate
            break
    if prev is not None:
        pdata = json.loads(prev.read_text(encoding="utf-8"))
        if _categories_complete(pdata):
            floor = max(floor, int(0.85 * len(pdata.get("sids") or {})))
    if sids < floor:
        print(f"VERIFY FAIL: {sids} sids below floor {floor} (prev complete: {prev.name if prev else None})")
        return 2
    print(f"VERIFY PASS: {snapshot_path.name} sids={sids} floor={floor}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--capture", action="store_true")
    parser.add_argument("--compare", action="store_true")
    parser.add_argument("--cats", default="", help="comma slug list to limit capture (dev)")
    parser.add_argument(
        "--verify",
        nargs="?",
        const="latest",
        default=None,
        help="integrity-gate a snapshot (optional path; default latest); exit 0 = safe to import, 2 = abort",
    )
    args = parser.parse_args()
    if args.verify is not None:
        return verify_snapshot(None if args.verify == "latest" else Path(args.verify))
    selected = None
    if args.cats:
        slugs = {s for s in args.cats.split(",") if s}
        selected = [c for c in CATEGORIES if c[0] in slugs]
    if args.capture:
        capture(selected)
    if args.compare or not (args.capture or args.compare):
        compare()
    return 0


if __name__ == "__main__":
    sys.exit(main())
