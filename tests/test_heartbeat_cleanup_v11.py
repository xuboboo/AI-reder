"""ServiceHeartbeat 清理阈值放宽（v11）：删除阈值从 3min 提到 900s。

背景：旧阈值 max(3x stale, 180s)=3min 会在 DB 拥塞期把"心跳写失败 3min 的
活进程"的行删掉，触发 prometheus absent 假告警与仪表盘实例消失。新阈值
service_heartbeat_delete_after_seconds=900s（约 20x 45s stale 窗口）后：
5min 静默必须存活，7d 保留清扫照常工作。last_seen_at 由 schema 保证非空
（模型 default + 全环境按 NOT NULL 建列，现网 PG 实测 is_nullable=NO、
0 行 NULL），"NULL 残渣行"场景在物理上不存在——继承自 v11 之前的 IS NULL
分支是死代码，已随死前提删除；test_last_seen_at_is_not_null_by_schema
守住这一前提。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.workers.maintenance as maintenance
from app.config import Settings
from app.models import Base, ServiceHeartbeat

NOW = datetime(2026, 9, 20, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
async def db_engine():
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest.fixture
def db_factory(db_engine):
    return async_sessionmaker(db_engine, expire_on_commit=False, class_=AsyncSession)


@pytest.fixture
def cleanup_patches(db_factory, monkeypatch) -> async_sessionmaker:
    monkeypatch.setattr(maintenance, "SessionLocal", db_factory)
    monkeypatch.setattr(maintenance, "utcnow", lambda: NOW)
    # 显式钉住删除阈值：环境变量漂移不得把"存活/删除"断言在两个期望间翻转。
    monkeypatch.setattr(
        maintenance,
        "get_settings",
        lambda: Settings(_env_file=None, service_heartbeat_delete_after_seconds=900),
    )
    return db_factory


async def insert_heartbeat(db_factory, *, hb_id: str, last_seen_at: datetime) -> None:
    async with db_factory() as session:
        session.add(
            ServiceHeartbeat(
                id=hb_id,
                service_name="test-worker",
                hostname="test-host",
                process_id=1234,
                started_at=NOW - timedelta(days=30),
                last_seen_at=last_seen_at,
            )
        )
        await session.commit()


async def fetch_heartbeat_ids(db_factory) -> set[str]:
    async with db_factory() as session:
        return set((await session.scalars(select(ServiceHeartbeat.id))).all())


@pytest.mark.asyncio
async def test_5min_silence_kept(cleanup_patches) -> None:
    """核心反例：NOW-5min 在旧阈值（3min）下会被删，新阈值下必须保留。

    DB 拥塞期活进程心跳写失败 5min 不再丢行，prometheus absent 不再假告警。
    """
    await insert_heartbeat(cleanup_patches, hb_id="stalled-5m", last_seen_at=NOW - timedelta(minutes=5))
    cleaned = await maintenance.cleanup_history()
    assert await fetch_heartbeat_ids(cleanup_patches) == {"stalled-5m"}
    assert cleaned["service_heartbeats"] == 0


@pytest.mark.asyncio
async def test_8days_silence_swept_by_retention(cleanup_patches) -> None:
    """8d 静默 > 7d 保留期：保留清扫分支仍然工作。"""
    await insert_heartbeat(cleanup_patches, hb_id="ancient-8d", last_seen_at=NOW - timedelta(days=8))
    cleaned = await maintenance.cleanup_history()
    assert await fetch_heartbeat_ids(cleanup_patches) == set()
    assert cleaned["service_heartbeats"] == 1


@pytest.mark.asyncio
async def test_20min_silence_deleted_by_new_threshold(cleanup_patches) -> None:
    """NOW-20min 超过 900s 删除阈值（但远未到 7d）：删除分支仍然工作。"""
    await insert_heartbeat(cleanup_patches, hb_id="dead-20m", last_seen_at=NOW - timedelta(minutes=20))
    cleaned = await maintenance.cleanup_history()
    assert await fetch_heartbeat_ids(cleanup_patches) == set()
    assert cleaned["service_heartbeats"] == 1


def test_last_seen_at_is_not_null_by_schema() -> None:
    """last_seen_at 列恒非空：NULL 残渣行在 schema 层面就不可能存在。

    清理 SQL 因此不需要 IS NULL 分支（列带 default=utcnow 且全环境按
    NOT NULL 建列，现网 PG 实测 is_nullable=NO、0 行 NULL）。若未来有人把
    列改成可空，这条先红——恢复分支之前先想清楚残渣语义。
    """
    assert ServiceHeartbeat.__table__.c.last_seen_at.nullable is False


@pytest.mark.asyncio
async def test_mixed_rows_only_past_threshold_deleted(cleanup_patches) -> None:
    """混合场景：只有越过删除阈值/保留期的行被删，计数逐行核对。"""
    await insert_heartbeat(cleanup_patches, hb_id="live-14m", last_seen_at=NOW - timedelta(minutes=14))
    await insert_heartbeat(cleanup_patches, hb_id="stalled-16m", last_seen_at=NOW - timedelta(minutes=16))
    await insert_heartbeat(cleanup_patches, hb_id="ancient-8d", last_seen_at=NOW - timedelta(days=8))
    cleaned = await maintenance.cleanup_history()
    assert await fetch_heartbeat_ids(cleanup_patches) == {"live-14m"}
    assert cleaned["service_heartbeats"] == 2
