"""Deploy/restart recovery fixes (2026-10-29).

Root cause of the 2026-10-29 "巡检超时": every docker compose recreate delivered
SIGTERM, but the scheduler only handled SIGINT/SIGBREAK. The process died with
the source lease (COLLECTOR_LEASE_MINUTES=300) and a RUNNING crawl row still
open; the recreated scheduler then saw the old container-id owner as a *remote*
owner and answered SKIPPED, and the old backoff pushed the next attempt two
whole periods (4h at the 120-minute interval) into the future.

These tests pin the three independent guards:
1. SIGTERM cooperatively drains (handler is registered).
2. A recreated container with a stable lease host can prove its predecessor
   dead and reclaim the lease immediately.
3. SKIPPED retries in about a minute instead of two periods; a health gate
   that carries retry_at keeps waiting until then.
"""
from __future__ import annotations

import asyncio
import signal
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.scheduler as scheduler
from app.models import Base, CrawlRun, CrawlStatus, SourceState
from app.services import process_identity


class _Status:
    def __init__(self, name: str) -> None:
        self.name = name


def _result(name: str, *, message: str = "", metadata: dict | None = None) -> SimpleNamespace:
    return SimpleNamespace(status=_Status(name), message=message, metadata_json=metadata or {})


def test_stop_signal_handlers_include_sigterm(monkeypatch) -> None:
    async def main() -> dict[int, object]:
        captured: dict[int, object] = {}
        monkeypatch.setattr(
            scheduler.signal, "signal", lambda sig, handler: captured.__setitem__(sig, handler)
        )
        scheduler._install_stop_signal_handlers(asyncio.Event())
        return captured

    captured = asyncio.run(main())
    assert signal.SIGTERM in captured, "docker stop delivers SIGTERM; without a handler it strands the lease"
    assert signal.SIGINT in captured


def test_busy_skip_retries_quickly() -> None:
    result = _result("SKIPPED", message="该来源正在采集中（已有一轮采集在运行），稍后刷新即可看到结果")
    assert scheduler._skip_retry_seconds(result, 7200) == scheduler.BUSY_SKIP_RETRY_SECONDS


def test_health_gate_retry_at_is_honoured() -> None:
    now = datetime(2026, 10, 29, 10, 0, tzinfo=timezone.utc)
    result = _result(
        "SKIPPED",
        message="source health gate: cooldown",
        metadata={"retry_at": (now + timedelta(minutes=20)).isoformat()},
    )
    assert scheduler._skip_retry_seconds(result, 7200, now=now) == 1200.0


def test_health_gate_without_retry_at_waits_one_period() -> None:
    result = _result("SKIPPED", message="source health gate: blocked")
    assert scheduler._skip_retry_seconds(result, 7200) == 7200.0


def test_lease_host_env_is_used_for_new_owners(monkeypatch) -> None:
    monkeypatch.setenv(process_identity.LEASE_HOST_ENV, "radar-collector-scheduler")
    owner = process_identity.make_lease_owner(start_probe=lambda pid: 1000.0)
    assert owner.startswith("radar-collector-scheduler:")


def test_recreated_container_can_reclaim_its_predecessor(monkeypatch) -> None:
    monkeypatch.setenv(process_identity.LEASE_HOST_ENV, "radar-collector-scheduler")
    owner = "radar-collector-scheduler:7:1000.000:abcd"
    # The recreated container reuses pid 7 for itself: liveness says alive, but
    # the creation epoch proves it is a different process -> reclaim (False).
    state = process_identity._lease_owner_alive(
        owner, alive_probe=lambda pid: True, start_probe=lambda pid: 2000.0
    )
    assert state is False


def test_other_service_lease_stays_remote(monkeypatch) -> None:
    monkeypatch.setenv(process_identity.LEASE_HOST_ENV, "radar-collector-scheduler")
    owner = "radar-api:7:1000.000:abcd"
    state = process_identity._lease_owner_alive(
        owner, alive_probe=lambda pid: True, start_probe=lambda pid: 2000.0
    )
    assert state is True


def test_dead_predecessor_pid_reclaims(monkeypatch) -> None:
    monkeypatch.setenv(process_identity.LEASE_HOST_ENV, "radar-collector-scheduler")
    owner = "radar-collector-scheduler:7:1000.000:abcd"
    state = process_identity._lease_owner_alive(
        owner, alive_probe=lambda pid: False, start_probe=lambda pid: 2000.0
    )
    assert state is False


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


async def test_startup_reclaim_only_closes_provably_dead_same_service_runs(db_factory, monkeypatch) -> None:
    monkeypatch.setattr(scheduler, "SessionLocal", db_factory)
    dead = "radar-collector-scheduler:7:1000.000:old"
    live_other = "radar-api:9:2000.000:api"
    now = datetime(2026, 10, 29, 10, 0, tzinfo=timezone.utc)
    async with db_factory() as session:
        session.add(SourceState(source="tencent", lease_owner=dead, lease_expires_at=now + timedelta(minutes=300)))
        session.add(SourceState(source="qihoo360", lease_owner=live_other, lease_expires_at=now + timedelta(minutes=300)))
        session.add(CrawlRun(source="tencent", status=CrawlStatus.RUNNING, started_at=now, metadata_json={"lease_owner": dead}))
        session.add(CrawlRun(source="qihoo360", status=CrawlStatus.RUNNING, started_at=now, metadata_json={"lease_owner": live_other}))
        await session.commit()

    monkeypatch.setattr(
        scheduler,
        "_lease_owner_alive",
        lambda recorded: recorded != dead,
    )
    released = await scheduler._reclaim_dead_predecessor_runs("radar-collector-scheduler:7:3000.000:new")
    assert released == 1

    async with db_factory() as session:
        runs = {run.source: run for run in (await session.scalars(select(CrawlRun))).all()}
        assert runs["tencent"].status == CrawlStatus.FAILED
        assert "predecessor died" in (runs["tencent"].message or "")
        assert runs["qihoo360"].status == CrawlStatus.RUNNING
        assert (await session.get(SourceState, "tencent")).lease_owner is None
        assert (await session.get(SourceState, "qihoo360")).lease_owner == live_other
