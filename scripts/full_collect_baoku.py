"""Full baoku.360.cn collection: walk every category page (50/page) until empty.

Parses sid, name, rating, description, size, download url from SSR list pages
and upserts into StoreListing directly.
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone

import httpx
from bs4 import BeautifulSoup
from sqlalchemy import func, select

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("baoku_full")

from app.config import get_settings
from app.db import SessionLocal, init_db
from app.models import StoreListing
from app.services.normalization import clean_text, normalize_name, stable_fingerprint

CATS = [149, 150, 151, 153, 100000409, 157, 154, 155, 156, 152,
        158, 159, 100000186, 161, 162, 163, 165, 167, 168, 100000376, 169,
        0]  # 0 = 全部分类
CONCURRENCY = 8
MAX_PAGES_PER_CAT = 2000  # 2000 × 50 = 100k, way beyond any category
EMPTY_STOP = 3


def parse_list_page(text: str, cat_id: int, page: int) -> list[dict]:
    soup = BeautifulSoup(text, "lxml")
    items = []
    for li in soup.select("li[sid]"):
        sid = li.get("sid", "").strip()
        if not sid:
            continue
        h1 = li.select_one("h1")
        name = clean_text(h1.get("title") or h1.get_text(" ", strip=True)) if h1 else ""
        desc_node = li.select_one("p[title]")
        desc = clean_text(desc_node.get("title")) if desc_node else None
        size_node = li.select_one(".sizeViewer span")
        size_text = size_node.get_text(" ", strip=True) if size_node else None
        dl_a = li.select_one("a.safeDownloadButton")
        dl_url = dl_a.get("safe_url") if dl_a else None
        star_node = li.select_one(".activeStars")
        rating = star_node.get("data-width") if star_node else None
        img = li.select_one("img.mainListIcon")
        icon = img.get("src") if img else None
        items.append({
            "store_item_id": sid,
            "name": name,
            "description": desc,
            "size_text": size_text,
            "download_reference": dl_url,
            "rating": rating,
            "icon_url": icon,
            "category": f"cat{cat_id}",
            "raw_metadata": {"baoku_cat": cat_id, "page": page},
        })
    return items


async def main() -> None:
    settings = get_settings()
    await init_db()

    async with SessionLocal() as s:
        before = await s.scalar(select(func.count()).select_from(StoreListing).where(StoreListing.source == "qihoo360"))
    logger.info("360 before: %d", before)

    headers = {"User-Agent": settings.user_agent, "Accept-Language": "zh-CN,zh;q=0.9"}
    all_items: dict[str, dict] = {}
    list_pages = 0
    lock = asyncio.Lock()
    sem = asyncio.Semaphore(CONCURRENCY)

    async def walk(client: httpx.AsyncClient, cat_id: int) -> None:
        nonlocal list_pages
        empties = 0
        page = 1
        while empties < EMPTY_STOP and page <= MAX_PAGES_PER_CAT:
            try:
                async with sem:
                    r = await client.get(
                        "https://baoku.360.cn/soft/list",
                        params={"catId": cat_id, "page": page},
                        timeout=20,
                    )
                    text = r.text
            except Exception:
                empties += 1
                page += 1
                continue
            items = parse_list_page(text, cat_id, page)
            if not items:
                empties += 1
            else:
                empties = 0
                list_pages += 1
                async with lock:
                    for it in items:
                        sid = it["store_item_id"]
                        if sid not in all_items or not all_items[sid].get("name"):
                            all_items[sid] = it
            page += 1
            if page % 100 == 0:
                logger.info("  cat=%s page=%d unique=%d", cat_id, page, len(all_items))
        logger.info("cat=%s done at page=%d", cat_id, page - 1)

    async with httpx.AsyncClient(
        timeout=25, follow_redirects=True, headers=headers,
        limits=httpx.Limits(max_connections=CONCURRENCY, max_keepalive_connections=CONCURRENCY),
    ) as client:
        await asyncio.gather(*(walk(client, cid) for cid in CATS))

    logger.info("discovery done: %d unique items over %d pages", len(all_items), list_pages)

    now = datetime.now(timezone.utc)
    new_count = 0
    upd_count = 0
    skip_count = 0

    async with SessionLocal() as s:
        existing_sids: set[str] = set()
        for row in (await s.execute(select(StoreListing.store_item_id).where(StoreListing.source == "qihoo360"))):
            existing_sids.add(row[0])

    batch = 100
    for i in range(0, len(all_items), batch):
        chunk = list(all_items.values())[i : i + batch]
        async with SessionLocal() as s:
            for it in chunk:
                if not it.get("name"):
                    skip_count += 1
                    continue
                sid = it["store_item_id"]
                row = await s.scalar(
                    select(StoreListing).where(StoreListing.source == "qihoo360", StoreListing.store_item_id == sid)
                )
                fp = stable_fingerprint({"source": "qihoo360", "store_item_id": sid, "name": it["name"]})
                if row:
                    row.last_seen_at = now
                    row.is_active = True
                    if row.name != it["name"]:
                        row.name = it["name"]
                        row.normalized_name = normalize_name(it["name"])
                    if it["description"]:
                        row.description = it["description"]
                    if it["download_reference"]:
                        row.download_reference = it["download_reference"]
                    if it["icon_url"]:
                        row.icon_url = it["icon_url"]
                    row.content_fingerprint = fp
                    upd_count += 1
                else:
                    s.add(StoreListing(
                        source="qihoo360",
                        store_item_id=sid,
                        name=it["name"],
                        normalized_name=normalize_name(it["name"]),
                        description=it["description"],
                        download_reference=it["download_reference"],
                        icon_url=it["icon_url"],
                        category=it.get("category"),
                        content_fingerprint=fp,
                        is_active=True,
                        first_seen_at=now,
                        last_seen_at=now,
                        raw_metadata=it.get("raw_metadata") or {"batch": "baoku_full"},
                    ))
                    new_count += 1
            await s.commit()
        if (i // batch + 1) % 10 == 0:
            logger.info("  upsert %d/%d new=%d upd=%d", i + len(chunk), len(all_items), new_count, upd_count)

    async with SessionLocal() as s:
        q360 = await s.scalar(select(func.count()).select_from(StoreListing).where(StoreListing.source == "qihoo360"))
        total = await s.scalar(select(func.count()).select_from(StoreListing))
    logger.info("RESULT qihoo360=%d (+%d new, %d upd, %d skip) catalog_total=%d", q360, new_count, upd_count, skip_count, total)


if __name__ == "__main__":
    asyncio.run(main())