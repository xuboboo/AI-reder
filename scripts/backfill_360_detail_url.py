"""Backfill detail_url for all qihoo360 listings: baoku public detail pages."""
import asyncio
import logging

from sqlalchemy import func, select

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("backfill_360_url")

from app.db import SessionLocal
from app.models import StoreListing


async def main() -> None:
    async with SessionLocal() as s:
        rows = (await s.execute(
            select(StoreListing.id, StoreListing.store_item_id)
            .where(StoreListing.source == "qihoo360", StoreListing.detail_url.is_(None))
        )).all()
    logger.info("to backfill: %d", len(rows))

    batch = 500
    for i in range(0, len(rows), batch):
        chunk = rows[i : i + batch]
        async with SessionLocal() as s:
            for pk, sid in chunk:
                row = await s.get(StoreListing, pk)
                row.detail_url = f"https://baoku.360.cn/soft/show/appid/{sid}"
            await s.commit()
        if (i // batch + 1) % 10 == 0:
            logger.info("  %d/%d", i + len(chunk), len(rows))

    async with SessionLocal() as s:
        no_url = await s.scalar(select(func.count()).select_from(StoreListing)
                                .where(StoreListing.source == "qihoo360", StoreListing.detail_url.is_(None)))
        has_url = await s.scalar(select(func.count()).select_from(StoreListing)
                                 .where(StoreListing.source == "qihoo360", StoreListing.detail_url.is_not(None)))
    logger.info("RESULT qihoo360: has_url=%d no_url=%d", has_url, no_url)


if __name__ == "__main__":
    asyncio.run(main())