from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.config import get_settings
from app.db import SessionLocal, init_db
from app.models import SoftwareLibraryItem, TaskRecord, TaskStatus
from app.tasks import create_task
from app.routing import monitor_subject
from app.services.heartbeat import heartbeat_context

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger(__name__)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


async def schedule_due_once() -> int:
    settings = get_settings()
    now = utcnow()
    async with SessionLocal() as session:
        statement = (
            select(SoftwareLibraryItem)
            .where(SoftwareLibraryItem.is_enabled.is_(True), SoftwareLibraryItem.next_check_at <= now)
            .order_by(SoftwareLibraryItem.priority.desc(), SoftwareLibraryItem.next_check_at)
            .limit(settings.monitor_claim_batch)
            .with_for_update(skip_locked=True)
        )
        items = list((await session.scalars(statement)).all())
        created = 0
        for item in items:
            # Pile-up cap: if any active task (queued/dispatched/retry/running)
            # already exists for this item, do not queue another one. The
            # dedupe key changes every poll bucket, so without this guard a
            # saturated or down worker would accumulate one skip-only task per
            # lease window indefinitely.
            active = await session.scalar(
                select(TaskRecord.id).where(
                    TaskRecord.dedupe_key.like(f"scheduled:{item.id}:%"),
                    TaskRecord.status.notin_([TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.CANCELED]),
                ).limit(1)
            )
            if active is not None:
                continue
            bucket = int(now.timestamp() // max(settings.monitor_scheduler_poll_seconds, 15))
            _, was_created = await create_task(
                session,
                task_type="monitor.check",
                subject=monitor_subject(item.source_type),
                dedupe_key=f"scheduled:{item.id}:{bucket}",
                payload={"library_item_id": item.id, "trigger": "scheduled"},
                workspace_id=item.workspace_id,
                priority=item.priority,
            )
            if was_created:
                created += 1
                # Temporary lease. The resolver writes the adaptive next_check_at after completion.
                # Only advance on a genuinely new task so dedupe hits do not push
                # the schedule while the previous task is still queued. Use the
                # long monitor lease so a slow check cannot re-arm within its run.
                item.next_check_at = now + timedelta(seconds=settings.monitor_item_lease_seconds)
        await session.commit()
        return created


async def main() -> None:
    settings = get_settings()
    await init_db()
    logger.info("monitor scheduler started")
    async with heartbeat_context("monitor-scheduler", lane="control"):
        while True:
            try:
                count = await schedule_due_once()
                if count:
                    logger.info("scheduled monitor checks=%s", count)
            except Exception:
                logger.exception("monitor scheduler iteration failed")
            await asyncio.sleep(settings.monitor_scheduler_poll_seconds)


if __name__ == "__main__":
    asyncio.run(main())
