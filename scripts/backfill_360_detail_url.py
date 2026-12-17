"""Backfill dead-link-cleared qihoo360 detail_url values with LIVE probes.

WARNING: the old version of this script wrote the retired
``https://baoku.360.cn/soft/show/appid/{sid}`` route for every null row.
That route now 302s to 404.html, so running it would re-introduce exactly the
404 links the maintenance sweep is supposed to remove.

This version probes the live mainList route
``https://baoku.360.cn/xtgj/{sid}.html`` and only writes the URL back when the
page actually renders a product detail (new .bk-hero-meta or legacy
.soft-name block). Rows whose pages are still dead stay untouched.
"""
import asyncio
import logging
import re

import httpx

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("backfill_360_url")

from app.config import get_settings
from app.db import SessionLocal
from app.models import StoreListing
from sqlalchemy import select

APPID_RE = re.compile(r"^\d{1,20}$")


async def main() -> None:
    settings = get_settings()
    async with SessionLocal() as s:
        rows = (await s.execute(
            select(StoreListing.id, StoreListing.store_item_id)
            .where(StoreListing.source == "qihoo360", StoreListing.detail_url.is_(None))
        )).all()
    logger.info("to probe: %d", len(rows))

    sem = asyncio.Semaphore(4)
    restored: list[tuple[str, str]] = []
    client = httpx.AsyncClient(
        timeout=settings.source_link_verify_timeout_seconds,
        follow_redirects=True,
        headers={"User-Agent": settings.user_agent},
        limits=httpx.Limits(max_connections=4, max_keepalive_connections=4),
    )

    async def probe(pk: str, sid: str) -> None:
        if not APPID_RE.fullmatch(sid):
            return
        url = f"https://baoku.360.cn/xtgj/{sid}.html"
        async with sem:
            try:
                response = await client.get(url)
            except Exception:
                return
        final = str(response.url)
        if response.status_code != 200 or "404.html" in final or "404.htm" in final:
            return
        body = response.text
        if "bk-hero-meta" not in body and "soft-name" not in body:
            return
        restored.append((pk, url))

    try:
        await asyncio.gather(*(probe(pk, sid) for pk, sid in rows))
    finally:
        await client.aclose()

    if restored:
        async with SessionLocal() as s:
            for pk, url in restored:
                await s.execute(
                    StoreListing.__table__.update().where(StoreListing.id == pk).values(detail_url=url)
                )
            await s.commit()
    logger.info("RESULT probed=%d restored=%d", len(rows), len(restored))


if __name__ == "__main__":
    asyncio.run(main())
