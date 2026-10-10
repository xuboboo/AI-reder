# D24 热修回归：告警去重键必须包含 sent——否则按分钟循环的告警在
# notifier 置 sent 后会无限重发（实测质量日报向飞书重发 527 条）。
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.models import Base, NotificationOutbox
from app.workers import maintenance as maintenance_mod
from app.workers.maintenance import session_scalar_or_none

KEY = "quality:daily:20261010"


@pytest.fixture()
async def db():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield maker
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("status,exists", [
    ("pending", True),
    ("retry", True),
    ("sending", True),
    ("sent", True),    # D24 修复点：sent 也必须拦截（旧实现放行 → 无限重发）
    ("dead", False),   # 投递失败的同日告警允许重试
])
async def test_dedup_covers_all_statuses(db, monkeypatch, status, exists):
    # 函数内部自建会话：把模块级 SessionLocal 指向测试库
    monkeypatch.setattr(maintenance_mod, "SessionLocal", db)
    async with db() as s:
        s.add(NotificationOutbox(
            event_id=None, workspace_id=None, channel_id=None,
            channel_key=KEY, channel="FEISHU",
            status=status, payload_json={},
        ))
        await s.commit()

    assert await session_scalar_or_none(KEY) is exists
