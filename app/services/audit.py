from __future__ import annotations

from typing import Any

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AuditLog, User


async def write_audit(
    session: AsyncSession,
    *,
    action: str,
    user: User | None = None,
    request: Request | None = None,
    resource_type: str | None = None,
    resource_id: str | None = None,
    metadata: dict[str, Any] | None = None,
    workspace_id: str | None = None,
) -> AuditLog:
    row = AuditLog(
        workspace_id=workspace_id or (user.workspace_id if user else None),
        user_id=user.id if user else None,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        ip_address=request.client.host if request and request.client else None,
        user_agent=(request.headers.get("user-agent") or "")[:500] if request else None,
        metadata_json=metadata or {},
    )
    session.add(row)
    await session.flush()
    return row
