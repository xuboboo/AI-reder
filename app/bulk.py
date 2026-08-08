from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.models import SoftwareLibraryItem, TaskRecord
from app.routing import monitor_subject
from app.tasks import create_task


async def process_check_all_task(session: AsyncSession, task: TaskRecord, settings: Settings | None = None) -> dict[str, int]:
    settings = settings or get_settings()
    if not task.workspace_id:
        raise ValueError("批量检查任务缺少工作区")
    cursor: str | None = None
    queued = scanned = 0
    while True:
        statement = (
            select(SoftwareLibraryItem)
            .where(
                SoftwareLibraryItem.workspace_id == task.workspace_id,
                SoftwareLibraryItem.is_enabled.is_(True),
            )
            .order_by(SoftwareLibraryItem.id)
            .limit(settings.maintenance_batch_size)
        )
        if cursor:
            statement = statement.where(SoftwareLibraryItem.id > cursor)
        rows = list((await session.scalars(statement)).all())
        if not rows:
            break
        for item in rows:
            _, created = await create_task(
                session,
                task_type="monitor.check",
                subject=monitor_subject(item.source_type),
                dedupe_key=f"bulk-check:{task.id}:{item.id}",
                payload={"library_item_id": item.id, "trigger": "manual"},
                workspace_id=task.workspace_id,
                priority=max(item.priority, 70),
            )
            queued += int(created)
            scanned += 1
        cursor = rows[-1].id
        await session.commit()
    return {"scanned": scanned, "queued": queued}
