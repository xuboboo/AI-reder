"""Backfill icons from stored HTML evidence only. No HTTP requests or events."""
import asyncio
import gzip
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sqlalchemy import select
from app.collectors.yingyongbao import YingyongbaoCollector
from app.collectors.base import CollectorError
from app.db import SessionLocal
from app.models import StoreListing, EvidenceSnapshot


async def main():
    parser = object.__new__(YingyongbaoCollector)
    count = 0
    async with SessionLocal() as session:
        listings = (await session.scalars(select(StoreListing).where(StoreListing.source == "yingyongbao", StoreListing.icon_url.is_(None), StoreListing.id.in_(select(EvidenceSnapshot.listing_id))))).all()
        for listing in listings:
            evidence = await session.scalar(select(EvidenceSnapshot).where(EvidenceSnapshot.listing_id == listing.id).order_by(EvidenceSnapshot.fetched_at.desc()).limit(1))
            if evidence is None:
                continue
            path = Path(evidence.storage_path)
            if not path.is_file():
                continue
            body = path.read_bytes()
            if path.suffix == ".gz":
                body = gzip.decompress(body)
            item = parser.item_from_manifest({"store_item_id": listing.store_item_id, "name": listing.name, "detail_url": listing.detail_url, "huajun_mappings": listing.huajun_mappings})
            try:
                parser.parse_detail_page(body.decode("utf-8"), evidence.url, item)
            except (CollectorError, UnicodeError):
                continue
            if item.icon_url:
                listing.icon_url = item.icon_url
                count += 1
        await session.commit()
    print(f"Backfilled {count} icons from stored evidence; no upstream requests.")


if __name__ == "__main__":
    asyncio.run(main())
