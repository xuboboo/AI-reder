from __future__ import annotations

"""Software heat API: dashboard-scoped config, sweep runs and the top-500 rank."""

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db import SessionLocal, get_session
from app.models import SoftwareHeatRun, SoftwareHeatSettings, SoftwareHeatSnapshot, User, UserRole
from app.security import encrypt_secret, get_current_user, require_csrf
from app.services.audit import write_audit
from app.services.software_heat import latest_completed_run, rank_payload, run_heat_query

router = APIRouter(prefix="/api/v1/heat", tags=["software-heat"])

MAX_LIMIT = 1000


def _heat_hint(heat_row: SoftwareHeatSettings) -> dict[str, Any]:
    return {
        "is_enabled": heat_row.is_enabled,
        "interval_hours": heat_row.interval_hours,
        "batch_size": heat_row.batch_size,
        "concurrency": heat_row.concurrency,
        "delay_seconds": heat_row.delay_seconds,
        "retention_days": heat_row.retention_days,
        "cookie_set": bool(heat_row.cookie_encrypted),
        "user_id_set": bool(heat_row.user_id_encrypted),
        "token_set": bool(heat_row.token_encrypted),
        "running": heat_row.running,
        "last_run_at": heat_row.last_run_at.isoformat() if heat_row.last_run_at else None,
        "last_run_status": heat_row.last_run_status,
        "last_run_error": heat_row.last_run_error,
        "last_run_total": heat_row.last_run_total,
        "last_run_with_data": heat_row.last_run_with_data,
        "last_run_zero": heat_row.last_run_zero,
    }


async def _get_heat_settings(session: AsyncSession, workspace_id: str) -> SoftwareHeatSettings:
    row = (
        await session.scalar(
            select(SoftwareHeatSettings).where(SoftwareHeatSettings.workspace_id == workspace_id)
        )
    )
    if row is None:
        row = SoftwareHeatSettings(workspace_id=workspace_id)
        session.add(row)
        await session.commit()
        await session.refresh(row)
    return row


class HeatSettingsUpdate(BaseModel):
    is_enabled: bool | None = None
    interval_hours: int | None = Field(default=None, ge=1, le=168)
    batch_size: int | None = Field(default=None, ge=100, le=1000)
    concurrency: int | None = Field(default=None, ge=1, le=8)
    delay_seconds: float | None = Field(default=None, ge=0, le=60)
    retention_days: int | None = Field(default=None, ge=1, le=365)
    # 留空表示不修改（避免前端把加密文本回显造成覆盖）
    cookie: str | None = Field(default=None, max_length=16000)
    user_id: str | None = Field(default=None, max_length=200)
    token: str | None = Field(default=None, max_length=200)


@router.get("/settings")
async def get_heat_settings(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    row = await _get_heat_settings(session, user.workspace_id)
    return _heat_hint(row)


@router.patch("/settings")
async def update_heat_settings(
    data: HeatSettingsUpdate,
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    row = await _get_heat_settings(session, user.workspace_id)
    changes = data.model_dump(exclude_unset=True)
    for secret_field in ("cookie", "user_id", "token"):
        raw = changes.pop(secret_field, None)
        if raw is None:
            continue
        value = str(raw).strip()
        if not value:
            raise HTTPException(status_code=422, detail=f"{secret_field} 不能为空（留空表示不修改）")
        target = {
            "cookie": "cookie_encrypted",
            "user_id": "user_id_encrypted",
            "token": "token_encrypted",
        }[secret_field]
        setattr(row, target, encrypt_secret(value, settings))
    for key, value in changes.items():
        if value is not None:
            setattr(row, key, value)
    await write_audit(
        session,
        action="heat.settings_updated",
        user=user,
        request=request,
        resource_type="software_heat",
        resource_id=row.id,
    )
    await session.commit()
    await session.refresh(row)
    return _heat_hint(row)


async def _run_background(workspace_id: str) -> None:
    async with SessionLocal() as session:
        row = await _get_heat_settings(session, workspace_id)
        try:
            await run_heat_query(session, row, get_settings())
        finally:
            row.running = False
            await session.commit()


@router.post("/run")
async def trigger_heat_run(
    request: Request,
    user: User = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    if user.role not in {UserRole.OWNER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    row = await _get_heat_settings(session, user.workspace_id)
    if not row.is_enabled:
        raise HTTPException(status_code=400, detail="软件热度功能未开启，请先在系统设置中启用")
    if not row.cookie_encrypted or not row.user_id_encrypted:
        raise HTTPException(status_code=400, detail="Cookie / UserID 尚未配置，请先在系统设置中填写")
    # 原子抢占：并发点击 / 多个 API 实例同时触发时，只有一个能真正启动。
    claimed = await session.execute(
        update(SoftwareHeatSettings)
        .where(
            SoftwareHeatSettings.id == row.id,
            SoftwareHeatSettings.running.is_(False),
        )
        .values(running=True)
    )
    if claimed.rowcount != 1:
        raise HTTPException(status_code=409, detail="已有查询任务正在运行，请等待完成")
    await write_audit(
        session,
        action="heat.run_started",
        user=user,
        request=request,
        resource_type="software_heat",
        resource_id=row.id,
    )
    await session.commit()
    asyncio.create_task(_run_background(user.workspace_id))
    return {"status": "started"}


@router.get("/rank")
async def get_heat_rank(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    limit: int = Query(default=500, ge=1, le=MAX_LIMIT),
) -> dict[str, Any]:
    row = await _get_heat_settings(session, user.workspace_id)
    return await rank_payload(session, user.workspace_id, row, limit=limit)


@router.get("/export.xlsx")
async def export_heat_excel(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> Any:
    """Full software-heat export (all keywords of the latest completed sweep)."""
    from io import BytesIO

    from fastapi.responses import Response
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell

    run = await latest_completed_run(session, user.workspace_id)
    if run is None:
        raise HTTPException(404, "暂无热度数据，请先完成一次查询")
    rows = list(
        (
            await session.scalars(
                select(SoftwareHeatSnapshot)
                .where(
                    SoftwareHeatSnapshot.run_id == run.id,
                    SoftwareHeatSnapshot.workspace_id == user.workspace_id,
                )
                .order_by(
                    SoftwareHeatSnapshot.monthly_pv.desc(),
                    SoftwareHeatSnapshot.keyword.asc(),
                )
            )
        ).all()
    )
    wb = Workbook(write_only=True)
    ws = wb.create_sheet("软件热度")
    ws.append(["口径说明", "百度凤巢关键词月均搜索量（用户搜索意向指数），非安装量/下载量"])
    ws.append(["排名", "软件名称", "月均搜索量", "状态", "批次", "记录时间"])
    for index, r in enumerate(rows, start=1):
        keyword = WriteOnlyCell(ws, value=r.keyword)
        keyword.data_type = "s"
        ws.append([
            index,
            keyword,
            r.monthly_pv,
            "有数据" if r.status == "ok" and r.monthly_pv > 0 else ("0 搜索量" if r.status == "zero" else "失败"),
            r.batch_no or 0,
            r.created_at.isoformat() if r.created_at else None,
        ])
    buffer = BytesIO()
    wb.save(buffer)
    filename = f"software_heat_{run.started_at.strftime('%Y%m%d') if run.started_at else 'latest'}.xlsx"
    return Response(
        bytes(buffer.getvalue()),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/runs")
async def list_heat_runs(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    limit: int = Query(default=12, ge=1, le=60),
) -> list[dict[str, Any]]:
    rows = list(
        (
            await session.scalars(
                select(SoftwareHeatRun)
                .where(SoftwareHeatRun.workspace_id == user.workspace_id)
                .order_by(SoftwareHeatRun.started_at.desc())
                .limit(limit)
            )
        ).all()
    )
    return [
        {
            "id": row.id,
            "status": row.status,
            "started_at": row.started_at.isoformat() if row.started_at else None,
            "finished_at": row.finished_at.isoformat() if row.finished_at else None,
            "total_keywords": row.total_keywords,
            "with_data": row.with_data,
            "zero": row.zero,
            "error_count": row.error_count,
            "message": row.message,
            "error": row.error,
        }
        for row in rows
    ]
