import asyncio
import json
from sqlalchemy import select, or_, desc
from app.db import SessionLocal
from app import models

async def main():
    async with SessionLocal() as s:
        rows = (await s.execute(
            select(models.SoftwareLibraryItem).where(
                or_(
                    models.SoftwareLibraryItem.name.contains("企业微信"),
                    models.SoftwareLibraryItem.name.contains("WeCom"),
                    models.SoftwareLibraryItem.name.contains("wework"),
                    models.SoftwareLibraryItem.name.contains("WXWork"),
                )
            )
        )).scalars().all()
        print("items", len(rows))
        for r in rows:
            data = {
                "id": r.id,
                "name": r.name,
                "publisher": r.publisher,
                "official_url": r.official_url,
                "source_type": r.source_type.value if r.source_type else None,
                "source_ref": r.source_ref,
                "current_version": r.current_version,
                "status": r.status.value if r.status else None,
                "confidence": r.confidence,
                "evidence_count": r.evidence_count,
                "check_interval_minutes": r.check_interval_minutes,
                "next_check_at": str(r.next_check_at),
                "last_success_at": str(r.last_success_at),
                "last_error": r.last_error,
                "is_enabled": r.is_enabled,
                "source_config": r.source_config,
                "aliases": r.aliases,
                "tags": r.tags,
            }
            print(json.dumps(data, ensure_ascii=False, default=str))
            checks = (await s.execute(
                select(models.LibraryCheck)
                .where(models.LibraryCheck.library_item_id == r.id)
                .order_by(desc(models.LibraryCheck.created_at))
                .limit(5)
            )).scalars().all()
            for c in checks:
                print("  check", c.status, c.error, c.evidence_summary, c.created_at)

        # catalog hits
        listings = (await s.execute(
            select(models.SoftwareListing).where(
                or_(
                    models.SoftwareListing.name.contains("企业微信"),
                    models.SoftwareListing.name.contains("WeCom"),
                    models.SoftwareListing.name.contains("微信"),
                )
            ).limit(20)
        )).scalars().all()
        print("catalog matches", len(listings))
        for L in listings:
            print(json.dumps({
                "name": L.name,
                "source": L.source.value if hasattr(L.source, 'value') else L.source,
                "version": L.version_claimed,
                "publisher": L.publisher_claimed,
                "store_item_id": L.store_item_id,
            }, ensure_ascii=False))

asyncio.run(main())