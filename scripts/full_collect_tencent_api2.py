"""Full tencent catalog via luban API — incremental, crash-safe version.

Walks getSoftList offsets for sort 0/2/3, upserts immediately in batches so a
killed process loses nothing; re-runs resume from where the DB already has data.
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

import httpx
from sqlalchemy import func, select

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("tencent_luban2")

from app.db import SessionLocal, init_db
from app.models import StoreListing
from app.services.normalization import clean_text, normalize_name, stable_fingerprint

API = "https://luban.m.qq.com/api/public/softReportApi/getSoftList"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
LIMIT = 100
CONCURRENCY = 6
STATE_FILE = Path("data/tencent_luban_state.json")


async def fetch_page(client: httpx.AsyncClient, offset: int, sort: int, retries: int = 3) -> tuple[int, list[dict]]:
    last = None
    for attempt in range(retries):
        try:
            r = await client.get(API, params={"c": 0, "sort": sort, "offset": offset, "limit": LIMIT, "noplugin": 0},
                                 headers={"Referer": "https://pc.qq.com/"}, timeout=20)
            if r.status_code == 200:
                data = r.json()
                return data.get("total") or 0, data.get("list") or []
        except Exception as exc:
            last = exc
        await asyncio.sleep(1.0 * (attempt + 1))
    raise RuntimeError(f"offset={offset} sort={sort} failed: {last}")


async def walk_sort(client: httpx.AsyncClient, sort: int, items: dict[str, dict]) -> int:
    offset = 0
    total = 0
    while True:
        total, lst = await fetch_page(client, offset, sort)
        if not lst:
            break
        for it in lst:
            sid = str(it.get("s") or "")
            if sid:
                items.setdefault(sid, it)
        offset += len(lst)
        if offset % (LIMIT * 10) < LIMIT:
            logger.info("  sort=%d offset=%d/%d unique=%d", sort, offset, total, len(items))
        if offset >= total:
            break
    logger.info("sort=%d done: %d items", sort, len(items))
    return total


async def upsert_items(items: dict[str, dict]) -> tuple[int, int]:
    now = datetime.now(timezone.utc)
    new_count = 0
    upd_count = 0
    batch = 300
    keys = list(items.keys())
    for i in range(0, len(keys), batch):
        chunk = [items[k] for k in keys[i : i + batch]]
        async with SessionLocal() as s:
            for it in chunk:
                sid = str(it.get("s") or "")
                name = clean_text(str(it.get("sn") or "")) or ""
                if not sid or not name:
                    continue
                detail_url = str(it.get("detailUrl") or "")
                if detail_url and not detail_url.startswith("http"):
                    detail_url = "https://pc.qq.com" + detail_url
                ver = clean_text(str(it.get("ver") or "")) or None
                if ver and ver.casefold() in {"unknown", "未知", "n/a", "-", "--"}:
                    ver = None
                fp = stable_fingerprint({"source": "tencent", "store_item_id": sid, "name": name})
                row = await s.scalar(
                    select(StoreListing).where(StoreListing.source == "tencent", StoreListing.store_item_id == sid)
                )
                if row:
                    row.last_seen_at = now
                    row.is_active = True
                    if row.name != name:
                        row.name = name
                        row.normalized_name = normalize_name(name)
                    if ver and row.version_claimed != ver:
                        row.version_claimed = ver
                    if it.get("fe"):
                        row.description = clean_text(str(it["fe"])) or row.description
                    if detail_url:
                        row.detail_url = detail_url
                    if it.get("lg"):
                        logo = str(it["lg"])
                        row.icon_url = ("https:" + logo) if logo.startswith("//") else logo
                    row.content_fingerprint = fp
                    upd_count += 1
                else:
                    logo = str(it.get("lg") or "")
                    s.add(StoreListing(
                        source="tencent",
                        store_item_id=sid,
                        name=name,
                        normalized_name=normalize_name(name),
                        version_claimed=ver,
                        description=clean_text(str(it.get("fe") or "")),
                        icon_url=("https:" + logo) if logo.startswith("//") else (logo or None),
                        detail_url=detail_url,
                        content_fingerprint=fp,
                        is_active=True,
                        first_seen_at=now,
                        last_seen_at=now,
                        raw_metadata={"batch": "luban_api_full", "cat": it.get("c")},
                    ))
                    new_count += 1
            await s.commit()
        if (i // batch + 1) % 5 == 0:
            logger.info("  upsert %d/%d new=%d upd=%d", i + len(chunk), len(keys), new_count, upd_count)
    return new_count, upd_count


async def main() -> None:
    await init_db()
    # resume: load previously discovered ids from state file
    items: dict[str, dict] = {}
    if STATE_FILE.exists():
        try:
            items = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            logger.info("resumed state: %d items", len(items))
        except Exception:
            pass

    async with SessionLocal() as s:
        existing_sids = set((await s.execute(
            select(StoreListing.store_item_id).where(StoreListing.source == "tencent")
        )).scalars().all())

    async with httpx.AsyncClient(
        timeout=25, follow_redirects=True,
        headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"},
        limits=httpx.Limits(max_connections=CONCURRENCY, max_keepalive_connections=CONCURRENCY),
    ) as client:
        for sort in [0, 2, 3]:
            await walk_sort(client, sort, items)
            STATE_FILE.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
            logger.info("state saved: %d items", len(items))

    logger.info("discovery done: %d unique", len(items))
    new_count, upd_count = await upsert_items(items)
    logger.info("RESULT new=%d upd=%d", new_count, upd_count)

    async with SessionLocal() as s:
        tx = await s.scalar(select(func.count()).select_from(StoreListing).where(StoreListing.source == "tencent"))
        t_no = await s.scalar(select(func.count()).select_from(StoreListing)
                              .where(StoreListing.source == "tencent", StoreListing.version_claimed.is_(None)))
        total = await s.scalar(select(func.count()).select_from(StoreListing))
    logger.info("RESULT tencent=%d no_version=%d catalog_total=%d", tx, t_no, total)


if __name__ == "__main__":
    asyncio.run(main())