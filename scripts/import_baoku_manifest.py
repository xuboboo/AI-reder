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

Writes under the qihoo360 source (upsert with the same _upsert_item pipeline
as crawl runs, so dedup/version events/baseline guards all apply). detail_verified
stays NULL until a detail fetch confirms it — the existing poll rotation then
upgrades rows build-wise over subsequent crawl runs, or add --enrich to fetch
versions inline (slow: ~1 req/s at the polite 60rpm; resumable).
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path
from typing import Any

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
    parser.add_argument("--xlsx", type=Path, required=True)
    parser.add_argument("--apply", action="store_true", help="write into the catalog")
    parser.add_argument("--enrich", action="store_true", help="fetch detail pages for versions")
    parser.add_argument("--limit", type=int, default=0, help="stop after N rows (0 = all)")
    args = parser.parse_args()

    rows = load_manifest(args.xlsx)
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
                    logger.warning("row %s failed: %s", sid, exc)
                    await session.rollback()
                if idx % 200 == 0:
                    logger.info("imported %d rows…", idx)
    logger.info("done: %d rows", len(rows))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
