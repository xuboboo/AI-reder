from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.workers.maintenance as maintenance
from app.config import Settings
from app.models import (
    Base,
    ChannelType,
    CrawlRun,
    CrawlStatus,
    NotificationChannel,
    NotificationOutbox,
    SourceState,
    Workspace,
)

NOW = datetime(2026, 9, 3, 12, 0, 0, tzinfo=timezone.utc)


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
def fixed_now(monkeypatch) -> datetime:
    monkeypatch.setattr(maintenance, "utcnow", lambda: NOW)
    monkeypatch.setattr(
        maintenance,
        "get_settings",
        lambda: Settings(_env_file=None, collector_lease_minutes=150),
    )
    return NOW


@pytest.fixture
def db_factory(db_engine):
    return async_sessionmaker(db_engine, expire_on_commit=False, class_=AsyncSession)


async def insert_state_and_run(db_factory, *, source: str, owner: str | None, expires: datetime | None, run_started: datetime | None) -> None:
    async with db_factory() as session:
        session.add(
            SourceState(source=source, lease_owner=owner, lease_expires_at=expires)
        )
        if run_started is not None:
            session.add(
                CrawlRun(source=source, status=CrawlStatus.RUNNING, started_at=run_started)
            )
        await session.commit()


async def fetch_lease(db_factory, source: str) -> tuple[str | None, datetime | None]:
    async with db_factory() as session:
        state = await session.get(SourceState, source)
        return state.lease_owner, maintenance.ensure_utc(state.lease_expires_at)


async def fetch_run_status(db_factory, source: str) -> str:
    async with db_factory() as session:
        run = (await session.scalars(select(CrawlRun).where(CrawlRun.source == source))).one()
        return run.status.value


@pytest.mark.asyncio
async def test_expired_lease_reclaimed_and_run_failed(db_factory, monkeypatch, fixed_now) -> None:
    monkeypatch.setattr(maintenance, "SessionLocal", db_factory)
    await insert_state_and_run(
        db_factory,
        source="tencent",
        owner="host:1:0.0:abc",
        expires=NOW - timedelta(minutes=1),
        run_started=NOW - timedelta(minutes=30),
    )
    recovered = await maintenance.recover_source_leases()
    assert recovered == 2
    owner, expires = await fetch_lease(db_factory, "tencent")
    assert owner is None
    assert expires is None
    assert await fetch_run_status(db_factory, "tencent") == "failed"


@pytest.mark.asyncio
async def test_dead_owner_unexpired_lease_reclaimed_early(db_factory, monkeypatch, fixed_now) -> None:
    monkeypatch.setattr(maintenance, "SessionLocal", db_factory)
    monkeypatch.setattr(maintenance, "_lease_owner_alive", lambda owner: False)
    await insert_state_and_run(
        db_factory,
        source="tencent",
        owner="host:1234:0.0:deadbeef",
        expires=NOW + timedelta(minutes=60),
        run_started=NOW - timedelta(minutes=5),
    )
    recovered = await maintenance.recover_source_leases()
    assert recovered == 2
    owner, expires = await fetch_lease(db_factory, "tencent")
    assert owner is None
    assert expires is None
    assert await fetch_run_status(db_factory, "tencent") == "failed"


@pytest.mark.asyncio
async def test_remote_alive_owner_unexpired_lease_untouched(db_factory, monkeypatch, fixed_now) -> None:
    monkeypatch.setattr(maintenance, "SessionLocal", db_factory)
    monkeypatch.setattr(maintenance, "_lease_owner_alive", lambda owner: True)
    await insert_state_and_run(
        db_factory,
        source="qihoo360",
        owner="other-host:999:0.0:xyz",
        expires=NOW + timedelta(minutes=60),
        run_started=NOW - timedelta(minutes=5),
    )
    recovered = await maintenance.recover_source_leases()
    assert recovered == 0
    owner, expires = await fetch_lease(db_factory, "qihoo360")
    assert owner == "other-host:999:0.0:xyz"
    assert expires == NOW + timedelta(minutes=60)
    assert await fetch_run_status(db_factory, "qihoo360") == "running"


@pytest.mark.asyncio
async def test_run_age_backstop_still_fails_very_old_run(db_factory, monkeypatch, fixed_now) -> None:
    monkeypatch.setattr(maintenance, "SessionLocal", db_factory)
    monkeypatch.setattr(maintenance, "_lease_owner_alive", lambda owner: True)
    await insert_state_and_run(
        db_factory,
        source="tencent",
        owner="host:1:0.0:abc",
        expires=NOW + timedelta(minutes=60),
        run_started=NOW - timedelta(hours=3),
    )
    recovered = await maintenance.recover_source_leases()
    assert recovered == 1
    owner, expires = await fetch_lease(db_factory, "tencent")
    assert owner == "host:1:0.0:abc"
    assert await fetch_run_status(db_factory, "tencent") == "failed"


@pytest.mark.asyncio
async def test_reclaim_mixed_sources_only_touches_orphans(db_factory, monkeypatch, fixed_now) -> None:
    monkeypatch.setattr(maintenance, "SessionLocal", db_factory)
    monkeypatch.setattr(maintenance, "_lease_owner_alive", lambda owner: owner == "live")
    await insert_state_and_run(
        db_factory,
        source="tencent",
        owner="dead-pid",
        expires=NOW + timedelta(minutes=60),
        run_started=NOW - timedelta(minutes=5),
    )
    await insert_state_and_run(
        db_factory,
        source="qihoo360",
        owner="live",
        expires=NOW + timedelta(minutes=60),
        run_started=NOW - timedelta(minutes=5),
    )
    recovered = await maintenance.recover_source_leases()
    assert recovered == 2
    assert await fetch_run_status(db_factory, "tencent") == "failed"
    assert await fetch_run_status(db_factory, "qihoo360") == "running"


def backup_settings(**overrides) -> Settings:
    return Settings(
        _env_file=None,
        feishu_webhook_url="https://example.test/feishu",
        dashboard_base_url="http://radar.test",
        **overrides,
    )


@pytest.fixture
def backup_patches(db_engine, tmp_path, monkeypatch) -> async_sessionmaker:
    factory = async_sessionmaker(db_engine, expire_on_commit=False, class_=AsyncSession)
    monkeypatch.setattr(maintenance, "SessionLocal", factory)
    monkeypatch.setattr(maintenance, "BACKUP_DIR", tmp_path)
    monkeypatch.setattr(maintenance, "utcnow", lambda: NOW)
    monkeypatch.setattr(maintenance, "get_settings", lambda: backup_settings())
    return factory


async def insert_backup_channel(db_factory, *, name: str, channel_type: ChannelType, is_enabled: bool) -> tuple[str, str]:
    async with db_factory() as session:
        workspace = Workspace(name=name, slug=f"ws-{name}")
        session.add(workspace)
        await session.flush()
        channel = NotificationChannel(
            workspace_id=workspace.id,
            name=name,
            channel_type=channel_type,
            is_enabled=is_enabled,
            config_encrypted="",
        )
        session.add(channel)
        await session.commit()
        return workspace.id, channel.id


@pytest.mark.asyncio
async def test_backup_fresh_no_alert(backup_patches, tmp_path) -> None:
    dump = tmp_path / "radar_20260902_020000.dump"
    dump.write_bytes(b"x" * 2048)
    os.utime(dump, (NOW.timestamp() - 3600, NOW.timestamp() - 3600))
    assert await maintenance.check_backup_freshness() == 0
    async with backup_patches() as session:
        rows = (await session.scalars(select(NotificationOutbox))).all()
        assert rows == []


@pytest.mark.asyncio
async def test_backup_stale_alerts_once_then_deduped(backup_patches, tmp_path) -> None:
    dump = tmp_path / "radar_20260902_020000.dump"
    dump.write_bytes(b"x" * 2048)
    os.utime(dump, (NOW.timestamp() - 40 * 3600, NOW.timestamp() - 40 * 3600))
    assert await maintenance.check_backup_freshness() == 1
    async with backup_patches() as session:
        row = (await session.scalars(select(NotificationOutbox))).one()
        assert row.channel_key == "backup:stale:env:feishu"
        assert row.payload_json["event_type"] == "backup_stale"
        assert "radar_20260902_020000.dump" in row.payload_json["message"]
    assert await maintenance.check_backup_freshness() == 0


@pytest.mark.asyncio
async def test_backup_missing_alert(backup_patches) -> None:
    assert await maintenance.check_backup_freshness() == 1
    async with backup_patches() as session:
        row = (await session.scalars(select(NotificationOutbox))).one()
        assert "无备份" in row.payload_json["message"]


@pytest.mark.asyncio
async def test_backup_alert_covers_enabled_db_channels_only(backup_patches, monkeypatch) -> None:
    monkeypatch.setattr(
        maintenance,
        "get_settings",
        lambda: Settings(_env_file=None, dashboard_base_url="http://radar.test"),
    )
    enabled_ws, enabled_channel = await insert_backup_channel(
        backup_patches, name="ntfy-prod", channel_type=ChannelType.NTFY, is_enabled=True
    )
    await insert_backup_channel(
        backup_patches, name="feishu-off", channel_type=ChannelType.FEISHU, is_enabled=False
    )
    assert await maintenance.check_backup_freshness() == 1
    async with backup_patches() as session:
        rows = (await session.scalars(select(NotificationOutbox))).all()
        assert len(rows) == 1
        row = rows[0]
        assert row.channel_key == f"backup:stale:db:{enabled_channel}"
        assert row.workspace_id == enabled_ws
        assert row.channel_id == enabled_channel
        assert row.channel == "ntfy"
