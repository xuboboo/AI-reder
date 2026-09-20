"""recover_stale_monitor_checks：崩溃后遗留 RUNNING 监控检查的维护收敛。

仿 tests/test_maintenance.py 的 fixture：内存 SQLite（StaticPool 单连接 +
create_all），monkeypatch maintenance.SessionLocal / utcnow → 固定 NOW /
get_settings → Settings(_env_file=None, ...)。全部离线。

注意：这里的引擎是“裸” aiosqlite 引擎，不挂 app.db 的 PRAGMA listener
（FK 不强制），因此 MonitoringCheck 的 workspace_id / library_item_id 可以
直接用假 ID，不需要真的建父行。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.workers.maintenance as maintenance
from app.config import Settings
from app.models import Base, MonitoringCheck, TaskStatus

NOW = datetime(2026, 9, 3, 12, 0, 0, tzinfo=timezone.utc)

# lease=900s ⇒ 定性阈值 max(900*2, 600) = 1800s，与用例的 1799/1801 边界呼应。
SWEEP_SETTINGS = Settings(_env_file=None, monitor_item_lease_seconds=900)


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
def sweep_env(db_factory, monkeypatch):
    monkeypatch.setattr(maintenance, "SessionLocal", db_factory)
    monkeypatch.setattr(maintenance, "utcnow", lambda: NOW)
    monkeypatch.setattr(maintenance, "get_settings", lambda: SWEEP_SETTINGS)
    return db_factory


async def insert_check(db_factory, *, created_at: datetime, status: TaskStatus = TaskStatus.RUNNING, **extra) -> str:
    async with db_factory() as session:
        check = MonitoringCheck(
            workspace_id="ws-1",
            library_item_id="item-1",
            status=status,
            created_at=created_at,
            **extra,
        )
        session.add(check)
        await session.commit()
        return check.id


async def fetch_check(db_factory, check_id: str) -> MonitoringCheck:
    async with db_factory() as session:
        row = await session.get(MonitoringCheck, check_id)
        assert row is not None
        session.expunge(row)
        return row


@pytest.mark.asyncio
async def test_crashed_running_check_is_converged(sweep_env) -> None:
    """NOW-1801s 的 RUNNING 僵尸 → FAILED + finished_at=NOW + error 落笔。

    selected_version 必须保持 None：收敛是“标记未完成”，不是“伪造结果”。
    """
    db_factory = sweep_env
    check_id = await insert_check(db_factory, created_at=NOW - timedelta(seconds=1801))

    recovered = await maintenance.recover_stale_monitor_checks()
    assert recovered == 1

    row = await fetch_check(db_factory, check_id)
    assert row.status == TaskStatus.FAILED
    assert maintenance.ensure_utc(row.finished_at) == NOW
    assert row.error == "检查执行中断（进程崩溃或重启），由维护进程收敛"
    assert row.selected_version is None


@pytest.mark.asyncio
async def test_sweep_is_idempotent(sweep_env) -> None:
    db_factory = sweep_env
    await insert_check(db_factory, created_at=NOW - timedelta(seconds=1801))

    assert await maintenance.recover_stale_monitor_checks() == 1
    # 终态化之后不再命中 RUNNING 谓词，重跑必须为 0。
    assert await maintenance.recover_stale_monitor_checks() == 0


@pytest.mark.asyncio
async def test_check_within_boundary_untouched(sweep_env) -> None:
    """NOW-1799s（阈值内 1 秒）仍可能是活检查，不动。"""
    db_factory = sweep_env
    check_id = await insert_check(db_factory, created_at=NOW - timedelta(seconds=1799))

    assert await maintenance.recover_stale_monitor_checks() == 0

    row = await fetch_check(db_factory, check_id)
    assert row.status == TaskStatus.RUNNING
    assert row.finished_at is None
    assert row.error is None


@pytest.mark.asyncio
async def test_terminal_rows_untouched(sweep_env) -> None:
    """SUCCEEDED/FAILED 的历史行（无论多老）不属于本收敛的管辖。"""
    db_factory = sweep_env
    finished = NOW - timedelta(hours=6)
    ok_id = await insert_check(
        db_factory,
        created_at=NOW - timedelta(days=30),
        status=TaskStatus.SUCCEEDED,
        selected_version="1.2.3",
        finished_at=finished,
    )
    failed_id = await insert_check(
        db_factory,
        created_at=NOW - timedelta(days=30),
        status=TaskStatus.FAILED,
        error="历史失败",
        finished_at=finished,
    )

    assert await maintenance.recover_stale_monitor_checks() == 0

    ok = await fetch_check(db_factory, ok_id)
    failed = await fetch_check(db_factory, failed_id)
    assert ok.status == TaskStatus.SUCCEEDED
    assert ok.selected_version == "1.2.3"
    assert maintenance.ensure_utc(ok.finished_at) == finished
    assert failed.status == TaskStatus.FAILED
    # 不得覆盖历史 error / finished_at。
    assert failed.error == "历史失败"
    assert maintenance.ensure_utc(failed.finished_at) == finished


@pytest.mark.asyncio
async def test_batch_limit_caps_single_round(sweep_env, monkeypatch) -> None:
    """15 条僵尸 + batch=10 ⇒ 首轮恰 10 条，其余留待下一轮。"""
    db_factory = sweep_env
    monkeypatch.setattr(
        maintenance,
        "get_settings",
        lambda: Settings(_env_file=None, monitor_item_lease_seconds=900, maintenance_batch_size=10),
    )
    ids = [
        # 截止判据是 created_at < now-max(2x900,600)（严格小于），与
        # test_converges/边界用例的 1801/1799 约定一致：恰在 1800s 上的行
        # 仍算边界内活检查，僵尸从 1801s 起。
        await insert_check(db_factory, created_at=NOW - timedelta(seconds=1801 + i))
        for i in range(15)
    ]

    assert await maintenance.recover_stale_monitor_checks() == 10

    statuses = {}
    async with db_factory() as session:
        rows = (await session.scalars(select(MonitoringCheck))).all()
        statuses = {row.id: row.status for row in rows}
    converged = [cid for cid in ids if statuses[cid] == TaskStatus.FAILED]
    still_running = [cid for cid in ids if statuses[cid] == TaskStatus.RUNNING]
    assert len(converged) == 10
    assert len(still_running) == 5

    # 下一轮把剩余 5 条清完（主循环每个周期都会再扫）。
    assert await maintenance.recover_stale_monitor_checks() == 5
    assert await maintenance.recover_stale_monitor_checks() == 0


@pytest.mark.asyncio
async def test_only_running_rows_touched(sweep_env) -> None:
    """混合批次里只有 RUNNING 僵尸被收敛，边界内/终态行原样保留。"""
    db_factory = sweep_env
    zombie_id = await insert_check(db_factory, created_at=NOW - timedelta(seconds=3600))
    fresh_id = await insert_check(db_factory, created_at=NOW - timedelta(seconds=60))
    done_id = await insert_check(
        db_factory,
        created_at=NOW - timedelta(days=1),
        status=TaskStatus.SUCCEEDED,
        finished_at=NOW - timedelta(hours=20),
    )

    assert await maintenance.recover_stale_monitor_checks() == 1

    zombie = await fetch_check(db_factory, zombie_id)
    fresh = await fetch_check(db_factory, fresh_id)
    done = await fetch_check(db_factory, done_id)
    assert zombie.status == TaskStatus.FAILED
    assert fresh.status == TaskStatus.RUNNING
    assert done.status == TaskStatus.SUCCEEDED
