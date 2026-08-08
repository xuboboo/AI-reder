"""Force-run all catalog collectors after configuration expansion."""
from __future__ import annotations

import asyncio
import json

from sqlalchemy import func, select

from app.config import get_settings
from app.db import SessionLocal, init_db
from app.models import SourceState, StoreListing
from app.services.collector_runner import run_collector
from app.services.source_health import ensure_source_state, force_half_open


async def main() -> None:
    settings = get_settings()
    await init_db()

    async with SessionLocal() as session:
        for src in ("tencent", "qihoo360", "msstore"):
            st = await ensure_source_state(session, src, settings)
            print(f"{src}: {st.health_status} score={st.health_score}")
            if getattr(st.health_status, "value", str(st.health_status)) in ("disabled", "blocked", "cooldown"):
                st2 = await force_half_open(session, src, settings=settings)
                print(f"  -> forced to {getattr(st2.health_status, 'value', str(st2.health_status))}")

    for src in ("tencent", "qihoo360"):
        print(f"\n=== Running {src} ===")
        try:
            result = await run_collector(src)
            print(json.dumps({
                "src": src,
                "status": getattr(result.status, "value", str(result.status)),
                "fetched": result.fetched_count,
                "new": result.new_count,
                "changed": result.changed_count,
                "errors": result.error_count,
            }, ensure_ascii=False))
        except Exception as exc:
            print(f"FAIL {src}: {exc}")

    print("\n=== Catalog summary ===")
    async with SessionLocal() as session:
        total = await session.scalar(select(func.count()).select_from(StoreListing))
        by = (await session.execute(select(StoreListing.source, func.count()).group_by(StoreListing.source))).all()
        print(f"total: {total}")
        for a, b in by:
            av = getattr(a, "value", a)
            print(f"  {av}: {b}")


if __name__ == "__main__":
    asyncio.run(main())