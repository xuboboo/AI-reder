"""ServiceHeartbeat 清理语义（v12）：900s 过期改墓碑，7d 保留期照删。

背景：v11 的硬 DELETE 在进程死后 900s 抹掉整行，代价是停摆事故完全不可回溯
（2026-09-24 调度器停摆 ~21h，心跳侧零证据）。v12 把过期行打 exited_at 墓碑：
存活视图（runtime_monitoring / prometheus_snapshot / live_lanes）用
exited_at IS NULL 过滤，UI 与告警零污染；start/stop 窗口保留 7d 供排障，
超保留期由 retention 分支照旧硬删。900s 阈值本身仍是"DB 拥塞期心跳写失败
的活进程"的容忍窗口，语义不变。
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
from app.services.runtime_monitoring import ensure_utc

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
    # 显式钉住删除阈值：环境变量漂移不得把"存活/墓碑"断言在两个期望间翻转。
    monkeypatch.setattr(
        maintenance,
        "get_settings",
        lambda: Settings(_env_file=None, service_heartbeat_delete_after_seconds=900),
    )
    return db_factory


async def insert_heartbeat(
    db_factory,
    *,
    hb_id: str,
    last_seen_at: datetime,
    exited_at: datetime | None = None,
) -> None:
    async with db_factory() as session:
        session.add(
            ServiceHeartbeat(
                id=hb_id,
                service_name="test-worker",
                hostname="test-host",
                process_id=1234,
                started_at=NOW - timedelta(days=30),
                last_seen_at=last_seen_at,
                exited_at=exited_at,
            )
        )
        await session.commit()


async def fetch_heartbeats(db_factory) -> dict[str, ServiceHeartbeat]:
    async with db_factory() as session:
        rows = (await session.scalars(select(ServiceHeartbeat))).all()
        return {row.id: row for row in rows}


@pytest.mark.asyncio
async def test_5min_silence_untouched(cleanup_patches) -> None:
    """核心反例：NOW-5min 在旧阈值（3min）下会被删，900s 阈值下必须存活。"""
    await insert_heartbeat(cleanup_patches, hb_id="stalled-5m", last_seen_at=NOW - timedelta(minutes=5))
    cleaned = await maintenance.cleanup_history()
    rows = await fetch_heartbeats(cleanup_patches)
    assert set(rows) == {"stalled-5m"}
    assert rows["stalled-5m"].exited_at is None
    assert cleaned["service_heartbeats"] == 0
    assert cleaned["service_heartbeats_deleted"] == 0


@pytest.mark.asyncio
async def test_20min_silence_tombstoned_not_deleted(cleanup_patches) -> None:
    """NOW-20min 超过 900s：打墓碑保留（排障可回溯），不再硬删。"""
    await insert_heartbeat(cleanup_patches, hb_id="dead-20m", last_seen_at=NOW - timedelta(minutes=20))
    cleaned = await maintenance.cleanup_history()
    rows = await fetch_heartbeats(cleanup_patches)
    assert set(rows) == {"dead-20m"}
    # SQLite 往返丢时区（naive），与 aware NOW 比较前必须归一。
    assert ensure_utc(rows["dead-20m"].exited_at) == NOW
    assert cleaned["service_heartbeats"] == 1
    assert cleaned["service_heartbeats_deleted"] == 0


@pytest.mark.asyncio
async def test_tombstone_is_idempotent(cleanup_patches) -> None:
    """已墓碑的行不被重复计数（exited_at IS NULL 守卫）。"""
    await insert_heartbeat(
        cleanup_patches,
        hb_id="dead-20m",
        last_seen_at=NOW - timedelta(minutes=20),
        exited_at=NOW - timedelta(minutes=10),
    )
    cleaned = await maintenance.cleanup_history()
    assert cleaned["service_heartbeats"] == 0
    rows = await fetch_heartbeats(cleanup_patches)
    assert ensure_utc(rows["dead-20m"].exited_at) == NOW - timedelta(minutes=10)


@pytest.mark.asyncio
async def test_8days_silence_swept_by_retention(cleanup_patches) -> None:
    """8d 静默 > 7d 保留期：retention 分支仍硬删（墓碑行同理）。"""
    await insert_heartbeat(cleanup_patches, hb_id="ancient-8d", last_seen_at=NOW - timedelta(days=8))
    cleaned = await maintenance.cleanup_history()
    assert await fetch_heartbeats(cleanup_patches) == {}
    assert cleaned["service_heartbeats_deleted"] == 1


@pytest.mark.asyncio
async def test_mixed_rows_only_past_threshold_tombstoned(cleanup_patches) -> None:
    """混合场景：存活行不动、过期行墓碑、古董行硬删，计数逐行核对。"""
    await insert_heartbeat(cleanup_patches, hb_id="live-14m", last_seen_at=NOW - timedelta(minutes=14))
    await insert_heartbeat(cleanup_patches, hb_id="stalled-16m", last_seen_at=NOW - timedelta(minutes=16))
    await insert_heartbeat(cleanup_patches, hb_id="ancient-8d", last_seen_at=NOW - timedelta(days=8))
    cleaned = await maintenance.cleanup_history()
    rows = await fetch_heartbeats(cleanup_patches)
    assert set(rows) == {"live-14m", "stalled-16m"}
    assert rows["live-14m"].exited_at is None
    assert ensure_utc(rows["stalled-16m"].exited_at) == NOW
    assert cleaned["service_heartbeats"] == 1
    assert cleaned["service_heartbeats_deleted"] == 1


def test_last_seen_at_is_not_null_by_schema() -> None:
    """last_seen_at 列恒非空：NULL 残渣行在 schema 层面就不可能存在。"""
    assert ServiceHeartbeat.__table__.c.last_seen_at.nullable is False


def test_exited_at_column_exists() -> None:
    """墓碑列必须存在且可空：清理 SQL 与存活视图过滤都依赖它。"""
    column = ServiceHeartbeat.__table__.c.exited_at
    assert column.nullable is True
