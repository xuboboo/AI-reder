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
            pg.goto(f"https://baoku.360.cn/{slug}/", timeout=45000)
            pg.wait_for_timeout(1500)
            total = int(pg.locator("ul.mainList").get_attribute("data-total") or 0)
            seen = 0
            guard = 0
            while guard < total + 120:  # hard bound per category
                sids = pg.eval_on_selector_all(
                    "ul.mainList a",
                    "els => els.map(a => (a.getAttribute('href')||'').match(/\\/([a-z0-9]{4,8})\\/(\\d+)\\.html/)?.[2]).filter(Boolean)",
                )
                for sid in sids:
                    catalog.setdefault(sid, {"name": "", "category": name})
                seen += len(sids)
                if seen >= total:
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

    from app.config import get_settings
    from app.db import SessionLocal
    from app.models import SourceExclusion, StoreListing
    from sqlalchemy import select

    snapshot_path = snapshot_path or _latest_snapshot()
    if not snapshot_path:
        print("no snapshot found; run --capture first")
        return 1
    data = json.loads(snapshot_path.read_text(encoding="utf-8"))
    snapshot_sids = set(data["sids"].keys())
    print(f"snapshot {snapshot_path.name}: {len(snapshot_sids)} sids")

    async def _run() -> None:
        async with SessionLocal() as session:
            rows = await session.execute(
                select(StoreListing.store_item_id).where(
                    StoreListing.source == "qihoo360",
                )
            )
            known = set(rows.scalars().all())
            ex_rows = await session.execute(
                select(SourceExclusion.store_item_id).where(SourceExclusion.source == "qihoo360")
            )
            excluded = set(ex_rows.scalars().all())
        new = snapshot_sids - known - excluded
        gone = known - snapshot_sids - excluded
        print("catalog known:", len(known), "| excluded:", len(excluded))
        print("NEW candidates (in official, not in catalog/excluded):", len(new), sorted(new)[:10])
        print("GONE (in catalog, absent from official):", len(gone), sorted(gone)[:10])

    asyncio.run(_run())
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--capture", action="store_true")
    parser.add_argument("--compare", action="store_true")
    parser.add_argument("--cats", default="", help="comma slug list to limit capture (dev)")
    args = parser.parse_args()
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
