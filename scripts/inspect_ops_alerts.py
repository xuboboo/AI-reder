"""Inspect oldest backlog tasks and stale heartbeats."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone, timedelta
from pathlib import Path

from sqlalchemy import select, func, delete, update

from app.config import get_settings
from app.db import SessionLocal
from app.models import ServiceHeartbeat, TaskRecord, TaskStatus

ACTIVE = {TaskStatus.QUEUED, TaskStatus.DISPATCHED, TaskStatus.RUNNING, TaskStatus.RETRY}


def ensure_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


async def main() -> None:
    settings = get_settings()
    now = datetime.now(timezone.utc)
    stale_cut = now - timedelta(seconds=settings.service_heartbeat_stale_seconds)
    async with SessionLocal() as session:
        counts = (
            await session.execute(select(TaskRecord.status, func.count()).group_by(TaskRecord.status))
        ).all()
        status_counts = {getattr(s, "value", str(s)): int(c) for s, c in counts}

        active = list(
            (
                await session.scalars(
                    select(TaskRecord)
                    .where(TaskRecord.status.in_(list(ACTIVE)))
                    .order_by(TaskRecord.created_at.asc())
                    .limit(30)
                )
            ).all()
        )
        oldest = []
        for t in active:
            created = ensure_utc(t.created_at) or now
            age_min = (now - created).total_seconds() / 60
            oldest.append(
                {
                    "id": t.id,
                    "type": t.task_type,
                    "subject": t.subject,
                    "status": t.status.value,
                    "priority": t.priority,
                    "attempt": t.attempt_count,
                    "max_attempts": t.max_attempts,
                    "age_min": round(age_min, 1),
                    "not_before": str(t.not_before),
                    "lease_owner": t.lease_owner,
                    "lease_expires_at": str(t.lease_expires_at),
                    "last_error": (t.last_error or "")[:300],
                    "created_at": str(t.created_at),
                    "payload": t.payload_json,
                }
            )

        hearts = list((await session.scalars(select(ServiceHeartbeat))).all())
        healthy = []
        stale = []
        for h in hearts:
            last = ensure_utc(h.last_seen_at)
            row = {
                "id": h.id,
                "service_name": h.service_name,
                "lane": h.lane,
                "hostname": h.hostname,
                "process_id": h.process_id,
                "last_seen_at": str(h.last_seen_at),
                "age_sec": None if last is None else round((now - last).total_seconds(), 1),
            }
            if last and last >= stale_cut:
                healthy.append(row)
            else:
                stale.append(row)

        # group stale by service
        stale_by = {}
        for s in stale:
            stale_by.setdefault(s["service_name"], 0)
            stale_by[s["service_name"]] += 1

        out = {
            "now": str(now),
            "status_counts": status_counts,
            "active_count": sum(status_counts.get(s.value, 0) for s in ACTIVE),
            "oldest_active": oldest,
            "heartbeat_total": len(hearts),
            "healthy_count": len(healthy),
            "stale_count": len(stale),
            "stale_by_service": stale_by,
            "healthy_services": sorted({h["service_name"] for h in healthy}),
            "stale_sample": sorted(stale, key=lambda x: -(x["age_sec"] or 0))[:20],
        }
        Path("tmp/captures/_ops_alerts.json").write_text(json.dumps(out, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        print(json.dumps({k: out[k] for k in ("status_counts", "active_count", "healthy_count", "stale_count", "stale_by_service", "healthy_services")}, ensure_ascii=False, indent=2))
        print("OLDEST:")
        for row in oldest[:10]:
            print(json.dumps(row, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())