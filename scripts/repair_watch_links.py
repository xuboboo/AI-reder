"""Repair exact watch associations; default preview, --apply keeps a before snapshot."""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select
from app.db import SessionLocal, engine
from app.models import WatchedItem
from app.services.watch_reconciliation import reconcile_watch_links
from app.timeutil import utcnow


async def main(apply: bool) -> None:
    try:
        async with SessionLocal() as session:
            rows = list((await session.scalars(select(WatchedItem))).all())
            before = [{column.name: getattr(row, column.name) for column in WatchedItem.__table__.columns} for row in rows]
            stats = await reconcile_watch_links(session)
            print(json.dumps(stats))
            if apply:
                path = Path(__file__).resolve().parents[1] / "data/reports" / ("watch-links-before-" + utcnow().strftime("%Y%m%dT%H%M%S%fZ") + ".json")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(before, ensure_ascii=False, default=str, indent=2), encoding="utf-8")
                await session.commit()
                print(f"Applied; before snapshot: {path}")
            else:
                await session.rollback()
                print("Preview only; use --apply")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    asyncio.run(main(parser.parse_args().apply))
