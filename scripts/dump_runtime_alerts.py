"""Dump critical runtime monitoring alerts to JSON."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from sqlalchemy import select

from app.config import get_settings
from app.db import SessionLocal
from app.models import User, UserRole
from app.services.runtime_monitoring import (
    build_runtime_alerts,
    collect_database_health,
    collect_nats_health,
    collect_notification_health,
    collect_quality_health,
    collect_service_health,
    collect_source_health,
    collect_task_health,
    derive_overall_status,
    utcnow,
)


async def main() -> None:
    settings = get_settings()
    async with SessionLocal() as session:
        user = await session.scalar(
            select(User).where(User.role.in_([UserRole.OWNER, UserRole.ADMIN])).order_by(User.created_at.asc())
        )
        if user is None:
            user = await session.scalar(select(User).order_by(User.created_at.asc()))
        if user is None:
            raise SystemExit("no users")
        services = await collect_service_health(session, settings)
        tasks = await collect_task_health(session, user, 24)
        notifications = await collect_notification_health(session, user, 24)
        quality = await collect_quality_health(session, user, 24)
        sources = await collect_source_health(session)
        database = await collect_database_health(session, settings)
        messaging = await collect_nats_health(settings)
        summary = {
            "generated_at": utcnow(),
            "window_hours": 24,
            "services": services,
            "tasks": tasks,
            "notifications": notifications,
            "quality": quality,
            "sources": sources,
            "database": database,
            "messaging": messaging,
        }
        alerts = build_runtime_alerts(summary)
        overall = derive_overall_status(alerts)
        payload = {
            "overall_status": overall,
            "alerts": alerts,
            "missing_core_services": services.get("missing_core_services"),
            "healthy_instance_count": services.get("healthy_instance_count"),
            "stale_instance_count": services.get("stale_instance_count"),
            "healthy_services": sorted(
                {
                    i["service_name"]
                    for i in services.get("instances") or []
                    if i.get("healthy")
                }
            ),
            "all_service_names": sorted({i["service_name"] for i in services.get("instances") or []}),
            "tasks_backlog": tasks.get("backlog"),
            "tasks_oldest": tasks.get("oldest_backlog_age_seconds"),
            "expired_leases": tasks.get("expired_lease_count"),
            "nats_available": messaging.get("available"),
            "nats_error": messaging.get("error"),
            "db_available": database.get("available"),
            "db_error": database.get("error"),
            "source_statuses": [
                {"source": s.get("source"), "status": s.get("status"), "health_score": s.get("health_score")}
                for s in (sources.get("sources") or [])
            ],
        }
        Path("tmp/captures/_runtime_summary.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        print("overall", overall)
        for a in alerts:
            print(a.get("severity"), a.get("code"), a.get("title"), "|", a.get("detail"))
        print("missing", services.get("missing_core_services"))
        print("healthy services", payload["healthy_services"])


if __name__ == "__main__":
    asyncio.run(main())