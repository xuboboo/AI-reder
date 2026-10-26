from __future__ import annotations

import asyncio
import logging
import os
import socket
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.db import SessionLocal
from app.models import ServiceHeartbeat

from app.timeutil import utcnow

logger = logging.getLogger(__name__)
_BOOT_ID = uuid.uuid4().hex


def instance_id(service_name: str) -> str:
    return f"{service_name}:{socket.gethostname()}:{os.getpid()}:{_BOOT_ID}"


async def write_heartbeat(
    service_name: str,
    *,
    lane: str = "default",
    metadata: dict[str, Any] | None = None,
    identity: str | None = None,
) -> str:
    identity = identity or instance_id(service_name)
    now = utcnow()
    async with SessionLocal() as session:
        row = await session.scalar(select(ServiceHeartbeat).where(ServiceHeartbeat.id == identity))
        if row is None:
            row = ServiceHeartbeat(
                id=identity,
                service_name=service_name,
                lane=lane,
                hostname=socket.gethostname(),
                process_id=os.getpid(),
                metadata_json=metadata or {},
                started_at=now,
                last_seen_at=now,
            )
            session.add(row)
        else:
            row.service_name = service_name
            row.lane = lane
            row.hostname = socket.gethostname()
            row.process_id = os.getpid()
            row.metadata_json = metadata if metadata is not None else (row.metadata_json or {})
            row.last_seen_at = now
        await session.commit()
    return identity


async def live_lanes(session: AsyncSession, settings: Settings) -> set[str]:
    """Lanes with a heartbeat seen within the stale window (mirrors the
    cleanup cutoff; deliberately NOT the delete threshold of maintenance)."""
    cutoff = utcnow() - timedelta(seconds=max(settings.service_heartbeat_stale_seconds * 3, 180))
    rows = await session.scalars(select(ServiceHeartbeat.lane).where(ServiceHeartbeat.last_seen_at >= cutoff))
    return set(rows)


async def heartbeat_loop(
    service_name: str,
    *,
    lane: str = "default",
    metadata: dict[str, Any] | None = None,
    interval_seconds: int = 15,
) -> None:
    identity = instance_id(service_name)
    while True:
        try:
            await write_heartbeat(
                service_name,
                lane=lane,
                metadata=metadata,
                identity=identity,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("service heartbeat failed service=%s", service_name, exc_info=True)
        await asyncio.sleep(max(5, interval_seconds))


@asynccontextmanager
async def heartbeat_context(
    service_name: str,
    *,
    lane: str = "default",
    metadata: dict[str, Any] | None = None,
    interval_seconds: int = 15,
) -> AsyncIterator[None]:
    task = asyncio.create_task(
        heartbeat_loop(
            service_name,
            lane=lane,
            metadata=metadata,
            interval_seconds=interval_seconds,
        )
    )
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
