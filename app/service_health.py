"""Bounded, credential-free health snapshot for the local Windows watchdog."""
from __future__ import annotations

import asyncio
import json
import socket

from sqlalchemy import select

from app.models import ServiceHeartbeat
from app.timeutil import ensure_utc, utcnow


async def snapshot(session, *, hostname: str | None = None) -> dict:
    now = utcnow()
    rows = (await session.scalars(select(ServiceHeartbeat).where(
        ServiceHeartbeat.hostname == (hostname or socket.gethostname()),
        ServiceHeartbeat.exited_at.is_(None),
    ))).all()
    return {"available": True, "as_of": now.isoformat(), "instances": [
        {"pid": row.process_id, "service": row.service_name,
         "age_seconds": max(0, (now - ensure_utc(row.last_seen_at)).total_seconds()),
         "started_at": ensure_utc(row.started_at).isoformat(),
         "metadata": {key: value for key, value in (row.metadata_json or {}).items()
                      if key in {"last_poll_at", "last_batch_finished_at", "batch_deadline_at", "catalog_deadlines"}}}
        for row in rows
    ]}


async def main() -> None:
    from app.db import SessionLocal, engine

    async def read():
        async with SessionLocal() as session:
            return await snapshot(session)
    try:
        result = await asyncio.wait_for(read(), timeout=10)
    except Exception as exc:
        # DB failure is not proof that a live worker needs killing.
        result = {"available": False, "error_type": type(exc).__name__, "instances": []}
    finally:
        await engine.dispose()
    print(json.dumps(result))


if __name__ == "__main__":
    asyncio.run(main())
