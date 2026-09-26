"""调度器优雅停机（2026-09-26 审计修复）。

强杀调度器会留下两笔残骸：SourceState.lease_* 阻塞下一轮调度直到租约过期，
RUNNING CrawlRun 要等 lease+10min 才被维护 worker 当孤儿回收（9/24 重启曾把
一条 lenovo 运行行挂了 ~2.6h，配合调度器死亡造成 ~21h 发现空窗）。
_graceful_drain 按 owner id 一次清干净；stop 文件 + 信号是两种触发途径。
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.scheduler as scheduler
from app.models import Base, CrawlRun, CrawlStatus, SourceState

OWNER = "TESTHOST:123:1000.0:abcd"
OTHER = "TESTHOST:999:2000.0:ffff"
NOW = datetime(2026, 9, 26, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
async def db_factory():
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    yield maker
    await engine.dispose()


@pytest.fixture
def drain_patches(db_factory, monkeypatch) -> async_sessionmaker:
    monkeypatch.setattr(scheduler, "SessionLocal", db_factory)
    return db_factory


async def _seed(db_factory) -> None:
    async with db_factory() as session:
        session.add(
            SourceState(
                source="lenovo",
                lease_owner=OWNER,
                lease_expires_at=NOW + timedelta(minutes=150),
            )
        )
        session.add(SourceState(source="tencent", lease_owner=OTHER))
        session.add(
            CrawlRun(
                source="lenovo",
                status=CrawlStatus.RUNNING,
                started_at=NOW,
                metadata_json={"lease_owner": OWNER},
            )
        )
        session.add(
            CrawlRun(
                source="tencent",
                status=CrawlStatus.RUNNING,
                started_at=NOW,
                metadata_json={"lease_owner": OTHER},
            )
        )
        session.add(
            CrawlRun(
                source="lenovo",
                status=CrawlStatus.SUCCEEDED,
                started_at=NOW - timedelta(hours=3),
                metadata_json={"lease_owner": OWNER},
            )
        )
        await session.commit()


@pytest.mark.asyncio
async def test_drain_releases_only_own_leases_and_runs(drain_patches) -> None:
    """只清自己 owner 的租约与 RUNNING 行；他人资产与历史行分毫不动。"""
    await _seed(drain_patches)

    released = await scheduler._graceful_drain(OWNER)
    assert released == 1

    async with drain_patches() as session:
        lenovo_state = await session.get(SourceState, "lenovo")
        tencent_state = await session.get(SourceState, "tencent")
        assert lenovo_state.lease_owner is None
        assert lenovo_state.lease_expires_at is None
        assert tencent_state.lease_owner == OTHER

        runs = {
            run.source: run
            for run in (await session.scalars(select(CrawlRun))).all()
            if run.status == CrawlStatus.RUNNING
        }
        # 自己的 RUNNING 行被关闭；他人的 RUNNING 行保留。
        assert "lenovo" not in runs
        assert "tencent" in runs
        closed = (
            await session.scalars(
                select(CrawlRun).where(CrawlRun.message == "scheduler graceful shutdown")
            )
        ).all()
        assert len(closed) == 1
        assert closed[0].source == "lenovo"
        assert closed[0].finished_at is not None
        # 历史成功行不受影响。
        succeeded = (
            await session.scalars(
                select(CrawlRun).where(CrawlRun.status == CrawlStatus.SUCCEEDED)
            )
        ).all()
        assert len(succeeded) == 1


@pytest.mark.asyncio
async def test_drain_is_idempotent(drain_patches) -> None:
    await _seed(drain_patches)
    assert await scheduler._graceful_drain(OWNER) == 1
    # 第二遍：租约已清、行已关，不再产生任何变更。
    assert await scheduler._graceful_drain(OWNER) == 0


@pytest.mark.asyncio
async def test_stop_watcher_reacts_to_stop_file(db_factory, monkeypatch, tmp_path) -> None:
    stop_file = tmp_path / "scheduler.stop"
    monkeypatch.setattr(scheduler, "STOP_FILE", stop_file)

    # 文件不存在：观察者保持等待。
    event = asyncio.Event()
    watcher = asyncio.create_task(scheduler._stop_watcher(event))
    await asyncio.sleep(0.1)
    assert not event.is_set()
    watcher.cancel()

    # 文件一出现：立刻置位。
    event2 = asyncio.Event()
    stop_file.write_text("", encoding="ascii")
    watcher2 = asyncio.create_task(scheduler._stop_watcher(event2))
    await asyncio.wait_for(event2.wait(), timeout=2.0)
    assert event2.is_set()


def test_stop_file_path_is_data_dir() -> None:
    """stop 文件必须落在 data/ 下（与 INSTANCE_LOCK 同级，运维脚本按此约定）。"""
    assert scheduler.STOP_FILE.name == "scheduler.stop"
    assert scheduler.STOP_FILE.parent.name == "data"
