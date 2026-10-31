"""Import a daily full operator workbook (same service as the UI upload)."""
import argparse
import asyncio
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import get_settings
from app.db import SessionLocal, engine
from app.services.yingyongbao_daily import (
    archive_daily_workbook,
    import_daily_workbook,
    parse_daily_workbook,
)


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("workbook", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    content = args.workbook.read_bytes()
    workbook = parse_daily_workbook(content)
    if args.dry_run:
        print(json.dumps({"rows": len(workbook.rows), "packages": len({r['package_name'] for r in workbook.rows}),
            "status_counts": dict(Counter(r['status'] for r in workbook.rows)),
            "checked_at": workbook.checked_at.isoformat(), "sha256": workbook.sha256}, ensure_ascii=False))
        return
    try:
        directory = Path(get_settings().import_dir) / "yingyongbao"
        archive_daily_workbook(directory, workbook, content)
        async with SessionLocal() as session:
            batch, duplicate = await import_daily_workbook(session, workbook, args.workbook.name)
            await session.commit()
            print(json.dumps({"import_id": batch.id, "duplicate": duplicate, "sha256": batch.sha256,
                "checked_at": workbook.checked_at.isoformat(), **batch.summary}, ensure_ascii=False))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
