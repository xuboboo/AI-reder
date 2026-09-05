"""One-off: migrate qihoo360 detail URLs to the live /xtgj route.

Rows still carrying the retired /soft/show/appid/ URL (or NULL after the old
dead-link verify cleared them) are probed against /xtgj/{sid}.html:
- alive  -> detail_url set to the /xtgj URL (evidence page usable again)
- dead   -> detail_url set to NULL (verified-delist state, placeholder copy)
"""
import asyncio
import logging
import re

import httpx
from sqlalchemy import select, update

from app.config import get_settings
from app.db import SessionLocal
from app.models import StoreListing

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("migrate_360_urls")

DEAD_FMT = re.compile(r"^https://baoku\.360\.cn/soft/show/appid/(\d+)$")


async def main() -> None:
    settings = get_settings()
    async with SessionLocal() as s:
        rows = (
            await s.execute(
                select(StoreListing.id, StoreListing.store_item_id, StoreListing.detail_url).where(
                    StoreListing.source == "qihoo360",
                    StoreListing.detail_url.is_(None)
                    | (StoreListing.detail_url == "")
                    | StoreListing.detail_url.like("%/soft/show/appid/%"),
                )
            )
        ).all()
    logger.info("rows to probe: %d", len(rows))

    sem = asyncio.Semaphore(6)
    alive: list[tuple[str, str]] = []
    dead: list[str] = []
    client = httpx.AsyncClient(
        timeout=15,
        follow_redirects=True,
        headers={"User-Agent": settings.user_agent},
    )

    async def check(rid: str, sid: str) -> None:
        async with sem:
            url = f"https://baoku.360.cn/xtgj/{sid}.html"
            try:
                r = await client.get(url)
                final = str(r.url)
                if r.status_code == 200 and "404.html" not in final and "404.htm" not in final:
                    alive.append((rid, url))
                else:
                    dead.append(rid)
            except Exception:
                logger.warning("probe failed sid=%s (skipped, retried next run)", sid)

    try:
        await asyncio.gather(*(check(rid, sid) for rid, sid, _ in rows))
    finally:
        await client.aclose()

    async with SessionLocal() as s:
        if alive:
            for rid, url in alive:
                await s.execute(update(StoreListing).where(StoreListing.id == rid).values(detail_url=url))
        if dead:
            await s.execute(update(StoreListing).where(StoreListing.id.in_(dead)).values(detail_url=None))
        await s.commit()
    logger.info("migrated alive=%d dead=%d total_probed=%d", len(alive), len(dead), len(rows))


if __name__ == "__main__":
    asyncio.run(main())
