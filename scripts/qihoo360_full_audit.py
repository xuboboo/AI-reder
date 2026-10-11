"""360 official full-catalog audit worker.

The category pages' ``data-total`` values are stale and can overstate their
routable pages (for example, ``xtgj`` reports 17,751 rows while its sitemap
inventory currently ends at page 286). This worker reads the official
``sitemap_core.xml`` page inventory, fetches each server-rendered category
page, and deduplicates software IDs across regular and newest-first pages.
The resulting snapshot is compared against the catalog for new products and
removals.

Storage lives under E:\\radar-qihoo360\\snapshots (override with
Q360_AUDIT_DIR). Schedule twice a day (e.g. 03:30 / 15:30); it is
platform-neutral (Windows / Linux / Docker).

Usage:
    python scripts/qihoo360_full_audit.py --capture     # sitemap pages -> snapshot json
    python scripts/qihoo360_full_audit.py --compare     # snapshot vs catalog -> report
    python scripts/qihoo360_full_audit.py --verify [PATH]  # integrity gate, exit 0/2
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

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
# 360's HTML category totals are currently stale. Use the published page
# inventory from sitemap_core.xml instead of trusting data-total or the next
# button, which may stop early / point to 404. The sitemap also lists *_new
# pages separately; both orders are walked and sid-deduplicated.
SITEMAP_INDEX_URL = "https://baoku.360.cn/sitemap.xml"
SITEMAP_CORE_URL = "https://baoku.360.cn/sitemap_core.xml"
SITEMAP_TIMEOUT_MS = 45000
PAGE_RETRIES = 3
PAGE_DELAY_MS = 250
SITEMAP_CATEGORY_URL_RE = re.compile(
    r"^https://baoku\.360\.cn/([a-z0-9]{4,8})(?:_new)?(?:_\d+)?/$"
)
ROW_RE = re.compile(r"/([a-z0-9]{4,8})/(\d+)\.html")

_DEBUG_LOG_PATH = Path(r"C:\Users\YDSD\Desktop\ai-reader\AI-reder\.cursor\debug-552ec0.log")
_DEBUG_SESSION_ID = "552ec0"


def _debug_write(hypothesis_id: str, message: str, data: dict) -> None:
    timestamp = int(datetime.now(timezone.utc).timestamp() * 1000)
    payload = {
        "sessionId": _DEBUG_SESSION_ID,
        "runId": f"audit-{timestamp}",
        "hypothesisId": hypothesis_id,
        "location": "scripts/qihoo360_full_audit.py:capture",
        "message": message,
        "data": data,
        "timestamp": timestamp,
        "id": f"log_{timestamp}_{hypothesis_id}",
    }
    try:
        with _DEBUG_LOG_PATH.open("a", encoding="utf-8") as debug_file:
            debug_file.write(json.dumps(payload, ensure_ascii=False) + "\n")
    except OSError:
        pass
# endregion


def _latest_snapshot() -> Path | None:
    if not AUDIT_DIR.exists():
        return None
    files = sorted(AUDIT_DIR.glob("q360_snapshot_*.json"))
    return files[-1] if files else None


def _category_page_urls_from_sitemap(pg, categories: list[tuple[str, str]]) -> dict[str, list[str]]:
    """Return published page URLs for selected official categories.

    baoku currently ships a 404 after xtgj_286 even though the category page
    reports data-total=17,751. sitemap_core.xml contains the actual routable
    pages and also the *_new sort, so use it as the completeness contract.
    """
    response = pg.request.get(SITEMAP_INDEX_URL, timeout=SITEMAP_TIMEOUT_MS)
    if response.status != 200:
        raise RuntimeError(f"sitemap index returned HTTP {response.status}")
    root = ET.fromstring(response.text())
    ns = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    core_url = next(
        (
            (node.text or "").strip()
            for node in root.findall(".//sm:loc", ns)
            if (node.text or "").strip().endswith("/sitemap_core.xml")
        ),
        SITEMAP_CORE_URL,
    )
    core_response = pg.request.get(core_url, timeout=SITEMAP_TIMEOUT_MS)
    if core_response.status != 200:
        raise RuntimeError(f"sitemap core returned HTTP {core_response.status}")
    core_root = ET.fromstring(core_response.text())
    selected = {slug for slug, _name in categories}
    urls: dict[str, list[str]] = {slug: [] for slug in selected}
    for node in core_root.findall(".//sm:loc", ns):
        url = (node.text or "").strip()
        match = SITEMAP_CATEGORY_URL_RE.match(url)
        if match and match.group(1) in selected:
            urls[match.group(1)].append(url)
    for slug in selected:
        if not urls[slug]:
            # AI专区 is a static top-18 grouping and is not currently listed
            # in sitemap_core.xml; include its root page so omissions fail
            # visibly rather than silently dropping the category.
            urls[slug].append(f"https://baoku.360.cn/{slug}/")
    return {slug: sorted(set(entries)) for slug, entries in urls.items()}


def _capture_sitemap_page(
    pg, url: str, slug: str, name: str, catalog: dict, category_sids: set[str]
) -> int:
    """Load one server-rendered category page and add its unique sids."""
    last_error: Exception | None = None
    for attempt in range(PAGE_RETRIES):
        try:
            response = pg.request.get(url, timeout=SITEMAP_TIMEOUT_MS)
            if response.status != 200:
                raise RuntimeError(f"HTTP {response.status}")
            final_url = response.url
            if urlparse(final_url).path.rstrip("/") == "/404.html":
                raise RuntimeError(f"sitemap page redirected to 404: {url}")
            soup = BeautifulSoup(response.text(), "lxml")
            main_list = soup.select_one("ul.mainList")
            if main_list is None:
                raise RuntimeError(f"sitemap page has no ul.mainList: {url}")
            items = 0
            for anchor in main_list.find_all("a", href=True):
                match = ROW_RE.search(urljoin(final_url, anchor["href"]))
                if not match:
                    continue
                sid = match.group(2)
                heading = anchor.select_one("h3[title]") or anchor.select_one("h3") or anchor.select_one("h1")
                row_name = ""
                if heading is not None:
                    row_name = (heading.get("title") or heading.get_text(" ", strip=True) or "").strip()
                entry = catalog.setdefault(sid, {"slug": slug, "category": name})
                category_sids.add(sid)
                if row_name and not entry.get("name"):
                    entry["name"] = " ".join(row_name.split())
                items += 1
            if items == 0:
                raise RuntimeError(f"sitemap page parsed zero product rows: {url}")
            return items
        except Exception as exc:
            last_error = exc
            if attempt + 1 < PAGE_RETRIES:
                pg.wait_for_timeout(PAGE_DELAY_MS * (attempt + 1))
    raise RuntimeError(f"failed to capture sitemap page {url}: {last_error}") from last_error


def _flip_category(pg, slug: str, name: str, total: int, catalog: dict) -> int:
    """Flip one category to its data-total via the JS pagination, accumulating
    sids into `catalog`. The caller retries a stalled category up to two full
    passes. Returns the number of unique rows collected for this category pass.
    `total` is checked against unique sids, not repeated page rows, so a
    clamped or overlapping pagination sequence cannot claim full coverage
    prematurely.
    """
    category_sids: set[str] = set()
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
            category_sids.add(sid)
            entry = catalog.setdefault(sid, {"slug": slug, "category": name})
            # A sid may appear in several categories (duplicate tail pages);
            # keep the first non-empty name ever seen.
            if row_name and not entry.get("name"):
                entry["name"] = row_name
        if total and len(category_sids) >= total:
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
    return len(category_sids)


def capture(categories: list[tuple[str, str]] | None = None) -> Path:
    from playwright.sync_api import sync_playwright

    AUDIT_DIR.mkdir(parents=True, exist_ok=True)
    categories = categories or CATEGORIES
    catalog: dict[str, dict] = {}
    category_stats: dict[str, dict] = {}
    expected_pages: dict[str, list[str]] = {}
    page_errors: list[str] = []

    with sync_playwright() as p:
        b = p.chromium.launch(headless=True, args=["--disable-blink-features=AutomationControlled"])
        ctx = b.new_context(user_agent=UA, locale="zh-CN")
        pg = ctx.new_page()
        page_urls = _category_page_urls_from_sitemap(pg, categories)
        for slug, name in categories:
            urls = page_urls.get(slug, [])
            expected_pages[slug] = urls
            category_sids: set[str] = set()
            page_rows = 0
            pages_captured = 0
            for url in urls:
                try:
                    page_rows += _capture_sitemap_page(pg, url, slug, name, catalog, category_sids)
                    pages_captured += 1
                except Exception as exc:
                    page_errors.append(f"{slug}: {url} ({exc})")
                    print(f"  page failed {slug}: {url} ({exc})", flush=True)
                    # 崩溃韧性（2026-10-11）：渲染进程崩溃（TargetClosedError） 会毒化共享页面——重开新页继续剩余 url，而不是丢弃整轮。
                    try:
                        pg = ctx.new_page()
                    except Exception as reopen_exc:
                        page_errors.append(f"{slug}: page reopen failed ({reopen_exc})")
                        break
                try:
                    pg.wait_for_timeout(PAGE_DELAY_MS)
                except Exception as exc:
                    page_errors.append(f"{slug}: delay interrupted ({exc})")
                    try:
                        pg = ctx.new_page()
                    except Exception as reopen_exc:
                        page_errors.append(f"{slug}: page reopen failed ({reopen_exc})")
                        break
            category_stats[slug] = {
                "name": name,
                "data_total": 0,
                "collected": len(category_sids),
                "page_rows": page_rows,
                "pages_expected": len(urls),
                "pages_captured": pages_captured,
            }
            print(
                f"[{slug}] pages={pages_captured}/{len(urls)} "
                f"page_rows={page_rows} unique={len(category_sids)}",
                flush=True,
            )
        b.close()

    snapshot = AUDIT_DIR / f"q360_snapshot_{datetime.now():%Y%m%d_%H%M}.json"
    snapshot_data = {
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "categories_requested": [slug for slug, _name in categories],
        "expected_pages": expected_pages,
        "page_errors": page_errors,
        "categories": category_stats,
        "sids": catalog,
    }
    snapshot.write_text(json.dumps(snapshot_data, ensure_ascii=False), encoding="utf-8")
    print(
        f"snapshot saved: {snapshot} rows={len(catalog)} "
        f"pages={sum(s['pages_captured'] for s in category_stats.values())}/"
        f"{sum(s['pages_expected'] for s in category_stats.values())} "
        f"complete={_categories_complete(snapshot_data)}"
    )
    return snapshot


def compare(snapshot_path: Path | None = None) -> int:
    import asyncio
    import logging

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    import sys as _sys
    _root = Path(__file__).resolve().parent.parent
    if str(_root) not in _sys.path:
        _sys.path.insert(0, str(_root))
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
            print("walk INCOMPLETE (one or more sitemap pages were not captured) — delist scan skipped")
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
    """Every requested category page listed by the site was captured."""
    cat_stats = data.get("categories") or {}
    if not isinstance(cat_stats, dict) or not cat_stats:
        return False
    requested = data.get("categories_requested")
    if requested is not None and set(cat_stats) != set(requested):
        return False
    if data.get("page_errors"):
        return False
    expected_pages = data.get("expected_pages")
    if isinstance(expected_pages, dict):
        if set(expected_pages) != set(cat_stats):
            return False
        return all(
            isinstance(stats, dict)
            and int(stats.get("pages_expected") or 0) == len(expected_pages[slug])
            and int(stats.get("pages_captured") or 0) == len(expected_pages[slug])
            and int(stats.get("pages_expected") or 0) > 0
            for slug, stats in cat_stats.items()
        )
    # Backward-compatible validation for legacy snapshots that used HTML
    # data-total. Their category names/counts remain verifiable, but the
    # stale total issue applies only to newly captured snapshots.
    return all(
        isinstance(stats, dict)
        and (
            (
                int(stats.get("pages_expected") or 0) <= 0
                and int(stats.get("data_total") or 0) > 0
                and int(stats.get("collected") or 0) >= int(stats.get("data_total") or 0)
            )
            or (
                int(stats.get("pages_expected") or 0) > 0
                and int(stats.get("pages_captured") or 0) == int(stats.get("pages_expected") or 0)
            )
        )
        for stats in cat_stats.values()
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
            slug: {
                "pages_expected": (stats or {}).get("pages_expected"),
                "pages_captured": (stats or {}).get("pages_captured"),
            }
            for slug, stats in (data.get("categories") or {}).items()
            if data.get("expected_pages")
            and (stats or {}).get("pages_captured") != len(data["expected_pages"].get(slug, []))
        }
        if data.get("page_errors"):
            bad["page_errors"] = data["page_errors"][:10]
        print(f"VERIFY FAIL: incomplete category pages: {bad or 'snapshot has no page inventory'}")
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
