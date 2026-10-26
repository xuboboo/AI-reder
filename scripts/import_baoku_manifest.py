"""Import the baoku mainList full-catalog manifest into the radar catalog.

The web walk (soft/list aggregate) covers ~19k rows; the official per-category
mainList pages report ~29.2k unique products (per-category data-total sums)
but only serve page 1 server-side (?page=N is ignored). This script imports a
pre-extracted manifest instead: 类目/名称/sid/详情路径 per row, exactly the
sheet produced for `360软件宝库_全量软件清单.xlsx`.

Usage:
    python scripts/import_baoku_manifest.py --xlsx "PATH.xlsx"            # dry-run preview
    python scripts/import_baoku_manifest.py --xlsx PATH.xlsx --apply       # upsert catalog rows
    python scripts/import_baoku_manifest.py --xlsx PATH.xlsx --apply --enrich --limit 500
    python scripts/import_baoku_manifest.py --json q360_snapshot_*.json --apply   # snapshot capture

Excluded sids (source_exclusions) and nameless rows are filtered before the
upsert — the runner drops exclusions pre-upsert, but this script drives
_upsert_item directly.

Writes under the qihoo360 source (upsert with the same _upsert_item pipeline
as crawl runs, so dedup/version events/baseline guards all apply). detail_verified
stays NULL until a detail fetch confirms it — the existing poll rotation then
upgrades rows build-wise over subsequent crawl runs, or add --enrich to fetch
versions inline (slow: ~1 req/s at the polite 60rpm; resumable).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path
from typing import Any

# Direct script execution puts scripts/, not the repository, on sys.path.
# The scheduled task uses this entry point as well as operators' CLI calls.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import openpyxl

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("import_baoku_manifest")

CATEGORY_NAMES = {
    "xtgj": "系统工具", "bgrj": "办公软件", "qtfl": "网络软件", "txtx": "图形图像",
    "sprj": "视频软件", "jyxx": "学习教育", "yyrj": "应用软件", "bckf": "编程开发",
    "wlyy": "网络应用", "wlyx": "网络游戏", "yxyl": "游戏软件", "wygp": "网票工具",
    "ydfy": "阅读翻译", "yskl": "压缩录音", "ltgj": "聊天工具", "ztbz": "主题壁纸",
    "sjsm": "手机数码", "aqsd": "安全杀毒", "xzgj": "下载工具", "aizq": "AI 助手",
}


def load_manifest(path: Path) -> list[tuple[str, str, str, str]]:
    """Returns (category_name, sid, name, detail_url) rows."""
    wb = openpyxl.load_workbook(path, read_only=True)
    ws = wb[wb.sheetnames[1] if len(wb.sheetnames) > 1 else wb.sheetnames[0]]
    rows: list[tuple[str, str, str, str]] = []
    for row in ws.iter_rows(min_row=2, values_only=True):
        if not row or not row[2]:
            continue
        category, _idx, name, rel_path = row[0], row[1], row[2], row[3]
        if not rel_path or not str(rel_path).startswith("/"):
            continue
        slug = str(rel_path).split("/")[1]
        sid = str(rel_path).rsplit("/", 1)[-1].replace(".html", "")
        rows.append((CATEGORY_NAMES.get(slug, str(category or "")), sid, str(name or ""), f"https://baoku.360.cn{rel_path}"))
    wb.close()
    return rows


def load_snapshot(path: Path) -> list[tuple[str, str, str, str]]:
    """Load a q360_snapshot_*.json capture (scripts/qihoo360_full_audit.py).

    Returns the same (category_name, sid, name, detail_url) rows as
    load_manifest. Rows without a captured name are dropped by the caller —
    an empty name would overwrite the stored one during upsert.
    """
    data = json.loads(path.read_text(encoding="utf-8"))
    rows: list[tuple[str, str, str, str]] = []
    for sid, entry in (data.get("sids") or {}).items():
        slug = str((entry or {}).get("slug") or "xtgj")
        category = str((entry or {}).get("category") or CATEGORY_NAMES.get(slug, slug))
        name = str((entry or {}).get("name") or "").strip()
        rows.append((category, sid, name, f"https://baoku.360.cn/{slug}/{sid}.html"))
    return rows


def summarize(rows: list[tuple[str, str, str, str]]) -> None:
    by_cat: dict[str, int] = {}
    sids: set[str] = set()
    for cat, sid, _name, _url in rows:
        by_cat[cat] = by_cat.get(cat, 0) + 1
        sids.add(sid)
    print(f"rows={len(rows)} unique_sids={len(sids)}")
    for cat, count in sorted(by_cat.items(), key=lambda kv: -kv[1]):
        print(f"  {cat}: {count}")


async def main() -> int:
    parser = argparse.ArgumentParser()
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--xlsx", type=Path)
    source.add_argument("--json", type=Path, dest="json_path",
                        help="q360_snapshot_*.json from scripts/qihoo360_full_audit.py --capture")
    parser.add_argument("--apply", action="store_true", help="write into the catalog")
    parser.add_argument("--enrich", action="store_true", help="fetch detail pages for versions")
    parser.add_argument("--limit", type=int, default=0, help="stop after N rows (0 = all)")
    args = parser.parse_args()

    rows = load_manifest(args.xlsx) if args.xlsx else load_snapshot(args.json_path)
    # Empty names must not reach the upsert: _item_payload would overwrite the
    # stored name with "" (None-means-unobserved does not apply to "").
    named = [row for row in rows if row[2]]
    empty_named = len(rows) - len(named)
    rows = named

    # Never resurrect excluded sids: the runner drops exclusions BEFORE
    # upsert, but this script calls _upsert_item directly, so the filter has
    # to happen here (placeholder/榜单-only entries live in source_exclusions).
    from sqlalchemy import select

    from app.db import SessionLocal
    from app.models import SourceExclusion

    async with SessionLocal() as session:
        excluded = set(
            (
                await session.execute(
                    select(SourceExclusion.store_item_id).where(SourceExclusion.source == "qihoo360")
                )
            ).scalars().all()
        )
    skipped_excluded = sum(1 for row in rows if row[1] in excluded)
    rows = [row for row in rows if row[1] not in excluded]

    if empty_named or skipped_excluded:
        logger.info("filtered: %d row(s) without name, %d excluded sid(s)", empty_named, skipped_excluded)
    summarize(rows)
    if not args.apply:
        print("dry-run: no changes (add --apply to import)")
        return 0
    if args.limit:
        rows = rows[: args.limit]

    from app.collectors.base import CollectedItem
    from app.collectors.qihoo360 import Qihoo360Collector
    from app.config import get_settings
    from app.db import SessionLocal
    from app.services.collector_runner import _upsert_item

    settings = get_settings()
    failed = 0
    async with Qihoo360Collector(settings=settings) as collector:
        async with SessionLocal() as session:
            for idx, (category, sid, name, detail_url) in enumerate(rows, 1):
                item = CollectedItem(
                    source="qihoo360",
                    store_item_id=sid,
                    name=name,
                    category=category,
                    detail_url=detail_url,
                    evidence_url=detail_url,
                    raw_metadata={"manifest_import": True},
                )
                if args.enrich:
                    try:
                        response = await collector.fetch(detail_url)
                        item = collector.parse_detail_page(response.text, str(response.url), item)
                        item.evidence_body = response.content
                        item.evidence_status = response.status_code
                        item.evidence_content_type = response.headers.get("content-type")
                        item.evidence_headers = dict(response.headers)
                        item.raw_metadata["detail_verified"] = True
                    except Exception:
                        pass
                try:
                    outcome = await _upsert_item(session, item, notify=False, collector=collector)
                    await session.commit()
                except Exception as exc:  # noqa: BLE001
                    failed += 1
                    logger.warning("row %s failed: %s", sid, exc)
                    await session.rollback()
                if idx % 200 == 0:
                    logger.info("imported %d rows…", idx)
    logger.info("done: %d rows, %d failed", len(rows), failed)
    return 1 if failed else 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    sys.exit(asyncio.run(main()))
