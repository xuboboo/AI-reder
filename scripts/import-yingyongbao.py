"""Import the fixed software universe locally. Makes no HTTP requests."""
import asyncio
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sqlalchemy import func, select
from app.collectors.yingyongbao import YingyongbaoCollector
from app.db import SessionLocal
from app.models import StoreListing
from app.services.collector_runner import _upsert_item


async def main():
    async with YingyongbaoCollector() as collector:
        apps = collector.load_manifest()
        async with SessionLocal() as session:
            existing = set((await session.scalars(select(StoreListing.store_item_id).where(StoreListing.source == collector.source))).all())
            inserted = 0
            for index, app in enumerate(apps, 1):
                # Existing metadata edits must keep the last observed version.
                item = collector.item_from_manifest(app)
                if item.store_item_id in existing:
                    row = await session.scalar(select(StoreListing).where(StoreListing.source == collector.source, StoreListing.store_item_id == item.store_item_id))
                    row.raw_metadata = {**(row.raw_metadata or {}), **item.raw_metadata}
                else:
                    await _upsert_item(session, item, notify=False)
                    inserted += 1
                if index % 200 == 0:
                    await session.commit()
                    print(f"Imported {index}/{len(apps)}", flush=True)
            await session.commit()
            count = await session.scalar(select(func.count()).select_from(StoreListing).where(StoreListing.source == collector.source))
            print(f"Applications in database: {count}; newly inserted: {inserted}; manifest mappings: {sum(len(a['huajun_mappings']) for a in apps)}")


if __name__ == "__main__":
    asyncio.run(main())
