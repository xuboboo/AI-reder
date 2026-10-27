"""Hide completed history from lists without deleting evidence or files."""
from fastapi import HTTPException, Request, Response
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import User
from app.services.audit import write_audit
from app.timeutil import utcnow


async def hide_workspace_history(session: AsyncSession, model, record_id: str, user: User,
                                 request: Request, *, allowed_statuses=None,
                                 action: str, resource_type: str, extra_conditions=()) -> Response:
    row = await session.scalar(select(model).where(
        model.id == record_id, model.workspace_id == user.workspace_id,
        model.hidden_at.is_(None),
    ).with_for_update())
    if row is None:
        raise HTTPException(404, "记录不存在")
    if allowed_statuses is not None and row.status not in allowed_statuses:
        raise HTTPException(409, "只能隐藏已结束的记录")
    clauses = [model.id == record_id, model.workspace_id == user.workspace_id, model.hidden_at.is_(None)]
    if allowed_statuses is not None:
        clauses.append(model.status.in_(allowed_statuses))
    clauses.extend(extra_conditions)
    result = await session.execute(update(model).where(*clauses).values(hidden_at=utcnow())
                                   .execution_options(synchronize_session=False))
    if not result.rowcount:
        raise HTTPException(409, "记录状态已变化，请刷新后重试")
    status = row.status.value if hasattr(row.status, "value") else row.status
    await write_audit(session, action=action, user=user, request=request,
                      resource_type=resource_type, resource_id=record_id,
                      metadata={"status": status})
    await session.commit()
    return Response(status_code=204)


async def restore_workspace_history(session: AsyncSession, model, record_id: str, user: User,
                                    request: Request, *, action: str, resource_type: str) -> Response:
    result = await session.execute(update(model).where(
        model.id == record_id, model.workspace_id == user.workspace_id, model.hidden_at.is_not(None),
    ).values(hidden_at=None).execution_options(synchronize_session=False))
    if not result.rowcount:
        raise HTTPException(404, "已隐藏的记录不存在")
    await write_audit(session, action=action, user=user, request=request,
                      resource_type=resource_type, resource_id=record_id)
    await session.commit()
    return Response(status_code=204)
