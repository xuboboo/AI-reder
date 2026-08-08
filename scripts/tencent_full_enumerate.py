"""Enumerate ALL Tencent pc.qq.com software by iterating every page number per category."""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone

from bs4 import BeautifulSoup
from sqlalchemy import func, select

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("tencent_full")

from app.db import SessionLocal, init_db
from app.models import StoreListing
from app.services.normalization import clean_text, normalize_name, stable_fingerprint

CATEGORIES = ["c0", "c1", "c2", "c3", "c4", "c5", "c6", "c7", "c8", "c9",
              "c10", "c11", "c12", "c13", "c14", "c15", "c16", "c17", "c18", "c99"]
DETAIL_RE = re.compile(r"/detail/(\d+)/detail_\d+\.html", re.I)
ITEMS_PER_PAGE = 20
MAX_PAGES = 200  # 200 pages × 20 items = 4000 per category


async def main() -> None:
    await init_db()
    settings = None
    from app.config import get_settings
    settings = get_settings()

    import httpx
    headers = {"User-Agent": settings.user_agent, "Accept-Language": "zh-CN,zh;q=0.9"}

    seen_ids: set[str] = set()
    items: list[dict] = []

    async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers=headers) as c:
        for cat in CATEGORIES:
            # Fetch first page to detect total items from page info
            first_url = f"https://pc.qq.com/category/{cat}.html"
            try:
                r = await c.get(first_url)
                text = r.text
            except Exception as exc:
                logger.warning("cat %s first page fail: %s", cat, exc)
                continue

            # Parse total from text like "总数：36438条" or "共 36438 条"
            total_match = re.search(r"共\s*(\d+)\s*条|总数[：:]\s*(\d+)\s*条|(\d+)\s*(?:款|个|条)", text)
            total_text = "?"
            if total_match:
                total_text = total_match.group(1) or total_match.group(2) or total_match.group(3) or "?"

            # Detect actual max pages based on total/page
            try:
                max_pg = min(MAX_PAGES, max(1, int(total_text) // ITEMS_PER_PAGE + 1))
            except (ValueError, TypeError):
                max_pg = MAX_PAGES

            logger.info("cat=%s total=%s pages=1..%d", cat, total_text, max_pg)

            # Iterate all pages for this category
            cat_items = 0
            for page in range(1, max_pg + 1):
                url = f"https://pc.qq.com/category/{cat}-p{page}.html" if page > 1 else first_url
                try:
                    resp = await c.get(url)
                    if resp.status_code != 200:
                        break
                except Exception:
                    break

                soup = BeautifulSoup(resp.text, "lxml")
                parsed = 0
                for a in soup.find_all("a", href=True):
                    href = a["href"]
                    m = DETAIL_RE.search(href)
                    if not m:
                        continue
                    sid = m.group(1)
                    if sid in seen_ids:
                        continue
                    seen_ids.add(sid)
                    parsed += 1
                    name = a.get_text(" ", strip=True)[:150] or a.get("title", "")[:150]
                    if not name or name in {"立即下载", "普通下载", "详情"}:
                        continue
                    items.append({
                        "store_item_id": sid,
                        "name": clean_text(name) or name,
                        "detail_url": f"https://pc.qq.com/detail/{cat}/detail_{sid}.html",
                        "cat": cat,
                        "page": page,
                    })

                cat_items += parsed
                if page % 20 == 0:
                    logger.info("  cat=%s page=%d/%d found=%d total=%d",
                                cat, page, max_pg, cat_items, len(items))

                # Rate limit
                await asyncio.sleep(0.3)

            logger.info("cat=%s done: %d items (total unique: %d)", cat, cat_items, len(items))

    logger.info("All list pages done: %d unique items", len(items))

    # Insert into catalog
    now = datetime.now(timezone.utc)
    new_count = 0
    changed_count = 0

    async with SessionLocal() as s:
        for item in items:
            existing = await s.scalar(
                select(StoreListing).where(
                    StoreListing.source == "tencent",
                    StoreListing.store_item_id == item["store_item_id"],
                )
            )
            fp = stable_fingerprint({
                "source": "tencent",
                "store_item_id": item["store_item_id"],
                "name": item["name"],
            })
            if existing:
                existing.last_seen_at = now
                existing.is_active = True
                changed_count += 1
            else:
                s.add(StoreListing(
                    source="tencent",
                    store_item_id=item["store_item_id"],
                    name=item["name"],
                    normalized_name=normalize_name(item["name"]),
                    detail_url=item["detail_url"],
                    content_fingerprint=fp,
                    is_active=True,
                    first_seen_at=now,
                    last_seen_at=now,
                    raw_metadata={"cat": item["cat"], "page": item["page"], "batch": "full_enumeration"},
                ))
                new_count += 1

            if (new_count + changed_count) % 500 == 0:
                await s.flush()

        await s.commit()

    async with SessionLocal() as s:
        tenc = await s.scalar(
            select(func.count()).select_from(StoreListing).where(StoreListing.source == "tencent")
        )
        total = await s.scalar(select(func.count()).select_from(StoreListing))
        logger.info("tencent catalog: %d (+%d new, %d changed) total catalog: %d",
                    tenc, new_count, changed_count, total)


if __name__ == "__main__":
    asyncio.run(main())