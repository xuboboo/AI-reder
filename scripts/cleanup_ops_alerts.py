"""One-shot ops cleanup: zombie tasks + stale heartbeats + obsolete WeCom retries."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select, update

from app.config import get_settings
from app.db import SessionLocal
from app.models import ServiceHeartbeat, SoftwareLibraryItem, TaskRecord, TaskStatus
from app.workers.maintenance import recover_stale_tasks


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def ensure_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


async def main() -> None:
    settings = get_settings()
    now = utcnow()
    stale_cut = now - timedelta(seconds=settings.service_heartbeat_stale_seconds)
    lease_grace = now - timedelta(seconds=max(settings.task_lease_seconds * 2, 600))

    async with SessionLocal() as session:
        # 1) Zombie RUNNING: no lease / expired lease / ancient started_at
        running = list(
            (
                await session.scalars(select(TaskRecord).where(TaskRecord.status == TaskStatus.RUNNING))
            ).all()
        )
        zombie_fixed = []
        for task in running:
            started = ensure_utc(task.started_at) or ensure_utc(task.created_at) or now
            lease_exp = ensure_utc(task.lease_expires_at)
            is_zombie = False
            reason = ""
            if lease_exp is None and started < lease_grace:
                is_zombie = True
                reason = "running 无租约且超时，标记失败以免永久占住积压"
            elif lease_exp is not None and lease_exp < now:
                is_zombie = True
                reason = "running 租约已过期"
            # Script-created non-NATS subject that already finished work
            if task.subject == "monitor.check.manual" and task.attempt_count >= 1:
                is_zombie = True
                reason = "本地脚本直跑任务，收口为成功/失败"
                # If library item already has version, succeed
                item_id = (task.payload_json or {}).get("library_item_id")
                item = None
                if item_id:
                    item = await session.scalar(select(SoftwareLibraryItem).where(SoftwareLibraryItem.id == item_id))
                if item and item.current_version:
                    task.status = TaskStatus.SUCCEEDED
                    task.result_json = {"closed_by": "ops_cleanup", "version": item.current_version}
                    task.last_error = None
                    task.lease_owner = None
                    task.lease_expires_at = None
                    task.finished_at = now
                    zombie_fixed.append({"id": task.id, "action": "succeeded", "reason": reason})
                    continue
            if not is_zombie:
                continue
            if task.attempt_count >= task.max_attempts or task.subject == "monitor.check.manual":
                task.status = TaskStatus.FAILED
                task.finished_at = now
                task.last_error = (task.last_error or reason)[:8000]
            else:
                task.status = TaskStatus.RETRY
                task.not_before = now
                task.last_error = (task.last_error or reason)[:8000]
                task.dispatched_at = None
                task.finished_at = None
            task.lease_owner = None
            task.lease_expires_at = None
            zombie_fixed.append({"id": task.id, "action": task.status.value, "reason": reason, "type": task.task_type})

        # 2) Obsolete WeCom retries: item already healthy with winget baseline
        wecom_id = "4e8d6928-6648-49bd-8564-336654201cba"
        wecom = await session.scalar(select(SoftwareLibraryItem).where(SoftwareLibraryItem.id == wecom_id))
        canceled_retries = []
        if wecom and wecom.current_version and wecom.source_type.value == "winget":
            retries = list(
                (
                    await session.scalars(
                        select(TaskRecord).where(
                            TaskRecord.status.in_([TaskStatus.RETRY, TaskStatus.QUEUED, TaskStatus.DISPATCHED, TaskStatus.RUNNING]),
                            TaskRecord.task_type == "monitor.check",
                        )
                    )
                ).all()
            )
            for task in retries:
                payload = task.payload_json or {}
                if payload.get("library_item_id") != wecom_id:
                    continue
                if task.id in {z["id"] for z in zombie_fixed}:
                    continue
                task.status = TaskStatus.CANCELED
                task.finished_at = now
                task.lease_owner = None
                task.lease_expires_at = None
                task.last_error = "企业微信已配置 WinGet 基线，取消旧的失败重试"
                canceled_retries.append(task.id)

        # 3) Purge stale heartbeats (dead process rows) — keep only healthy/recent
        hb_result = await session.execute(
            delete(ServiceHeartbeat).where(
                (ServiceHeartbeat.last_seen_at.is_(None)) | (ServiceHeartbeat.last_seen_at < stale_cut)
            )
        )
        stale_deleted = int(hb_result.rowcount or 0)

        await session.commit()

    # 4) Run improved recover once after code patch (caller may patch first)
    recovered = await recover_stale_tasks()

    print(
        json.dumps(
            {
                "zombie_fixed": zombie_fixed,
                "canceled_wecom_retries": canceled_retries,
                "stale_heartbeats_deleted": stale_deleted,
                "maintenance_recovered": recovered,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    asyncio.run(main())