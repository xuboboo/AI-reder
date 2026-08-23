import asyncio
import json
from pathlib import Path
from sqlalchemy import select, desc
from app.db import SessionLocal
from app.models import SoftwareLibraryItem, MonitoringCheck, VersionObservation

ITEM_ID = "4e8d6928-6648-49bd-8564-336654201cba"

async def main():
    async with SessionLocal() as s:
        item = await s.scalar(select(SoftwareLibraryItem).where(SoftwareLibraryItem.id == ITEM_ID))
        out = {
            "name": item.name,
            "source_type": item.source_type.value,
            "source_ref": item.source_ref,
            "publisher": item.publisher,
            "official_url": item.official_url,
            "current_version": item.current_version,
            "status": item.status.value,
            "confidence": item.confidence,
            "evidence_count": item.evidence_count,
            "last_success_at": str(item.last_success_at),
            "last_error": item.last_error,
            "next_check_at": str(item.next_check_at),
            "consecutive_failures": item.consecutive_failures,
        }
        checks = (await s.execute(
            select(MonitoringCheck).where(MonitoringCheck.library_item_id == ITEM_ID).order_by(desc(MonitoringCheck.created_at)).limit(3)
        )).scalars().all()
        out["recent_checks"] = [
            {
                "status": c.status.value,
                "selected_version": c.selected_version,
                "error": c.error,
                "changed": c.changed,
                "confidence": c.confidence,
                "created_at": str(c.created_at),
            }
            for c in checks
        ]
        obs = (await s.execute(
            select(VersionObservation).where(VersionObservation.library_item_id == ITEM_ID).order_by(desc(VersionObservation.fetched_at)).limit(3)
        )).scalars().all()
        out["observations"] = [
            {
                "source_type": o.source_type,
                "source_name": o.source_name,
                "version": o.observed_version,
                "is_selected": o.is_selected,
                "final_score": o.final_score,
            }
            for o in obs
        ]
        Path("tmp/captures/_wecom_result.json").write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
        print("wrote tmp/captures/_wecom_result.json")

asyncio.run(main())