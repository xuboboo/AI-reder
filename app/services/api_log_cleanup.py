"""Bounded log deletion shared by the console and maintenance worker."""
from datetime import datetime

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import ApiKey, ApiRequestLog

LOG_CLEANUP_BATCH = 5000


def workspace_log_scope(workspace_id: str):
    # NULL-key attempts belong to shared infrastructure. Workspace admins
    # cannot erase them; global maintenance applies the deployment policy.
    return ApiRequestLog.api_key_id.in_(
        select(ApiKey.id).where(ApiKey.workspace_id == workspace_id)
    )


async def prune_api_logs(session: AsyncSession, cutoff: datetime, *, workspace_id: str | None = None,
                         anonymous_only: bool = False, batch_size: int = LOG_CLEANUP_BATCH) -> int:
    conditions = [ApiRequestLog.created_at < cutoff]
    if workspace_id is not None:
        conditions.append(workspace_log_scope(workspace_id))
    if anonymous_only:
        conditions.append(ApiRequestLog.api_key_id.is_(None))
    ids = (select(ApiRequestLog.id).where(*conditions)
           .order_by(ApiRequestLog.created_at, ApiRequestLog.id).limit(batch_size))
    result = await session.execute(delete(ApiRequestLog).where(ApiRequestLog.id.in_(ids)))
    return int(result.rowcount or 0)
