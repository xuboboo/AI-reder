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
    StoreListing,
    Workspace,
)

NOW = datetime(2026, 9, 3, 12, 0, 0, tzinfo=timezone.utc)


async def test_observation_cleanup_runs_after_duplicate_cleanup(monkeypatch):
    import contextlib
    from unittest.mock import AsyncMock
    monkeypatch.setattr(maintenance, "get_settings", lambda: Settings(_env_file=None, quality_report_enabled=False))
    monkeypatch.setattr(maintenance, "utcnow", lambda: NOW)
    calls = {}
    for name in ["init_db", "recover_stale_tasks", "recover_stale_monitor_checks", "recover_source_leases", "verify_source_detail_links", "recover_dead_detail_links", "deactivate_duplicate_copies", "check_backup_freshness", "alert_dead_letters", "prune_version_observations", "prune_snapshot_files", "reconcile_targeted_watch"]:
        calls[name] = AsyncMock(return_value=0)
        monkeypatch.setattr(maintenance, name, calls[name])
    monkeypatch.setattr(maintenance, "cleanup_history", AsyncMock(return_value={}))
    monkeypatch.setattr(maintenance, "rotate_logs", lambda: 0)
    @contextlib.asynccontextmanager
    async def heartbeat(*args, **kwargs):
        yield
    monkeypatch.setattr(maintenance, "heartbeat_context", heartbeat)
    sleeps = 0
    async def sleep(delay):
        nonlocal sleeps
        sleeps += 1
        if sleeps == 2:
            raise maintenance.asyncio.CancelledError
    monkeypatch.setattr(maintenance.asyncio, "sleep", sleep)
    with pytest.raises(maintenance.asyncio.CancelledError):
        await maintenance.main()
    calls["deactivate_duplicate_copies"].assert_awaited_once()
    calls["prune_version_observations"].assert_awaited_once()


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


async def insert_state_and_run_with_run_owner(
    db_factory, *, source: str, state_owner: str, run_owner: str,
    expires: datetime, run_started: datetime,
) -> None:
    """租约由一个活 owner 持有、RUNNING 行属于另一个（已死）owner 的组合：
    调度器重启后新进程接管租约、死进程运行行滞留的真实形态。"""
    async with db_factory() as session:
        session.add(SourceState(source=source, lease_owner=state_owner, lease_expires_at=expires))
        session.add(
            CrawlRun(
                source=source,
                status=CrawlStatus.RUNNING,
                started_at=run_started,
                metadata_json={"lease_owner": run_owner},
            )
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


class _FakeResponse:
    def __init__(self, status_code: int, final_url: str) -> None:
        self.status_code = status_code
        self.url = final_url


class _FakeProbeClient:
    """Records every probed URL; replies per-sid from the mapping."""

    probed: list[str]

    def __init__(self, replies: dict[str, _FakeResponse], **_: object) -> None:
        self._replies = replies
        self.probed = []

    async def get(self, url: str) -> _FakeResponse:
        self.probed.append(url)
        sid = url.rstrip(".html").rsplit("/", 1)[-1]
        return self._replies.get(sid, _FakeResponse(200, "https://baoku.360.cn/404.html"))

    async def aclose(self) -> None:
        return None


def _recover_patches(db_factory, monkeypatch, replies: dict[str, _FakeResponse]) -> list[str]:
    client = _FakeProbeClient(replies)
    monkeypatch.setattr(maintenance.httpx, "AsyncClient", lambda **_: client)
    monkeypatch.setattr(maintenance, "SessionLocal", db_factory)
    monkeypatch.setattr(
        maintenance,
        "get_settings",
        lambda: Settings(_env_file=None),
    )
    return client.probed


async def _insert_qihoo_listing(db_factory, sid: str, detail_url: str | None) -> None:
    async with db_factory() as session:
        session.add(
            StoreListing(
                source="qihoo360",
                store_item_id=sid,
                name=f"演示软件 {sid}",
                normalized_name=f"演示软件 {sid}",
                content_fingerprint=f"fp-{sid}",
                detail_url=detail_url,
                last_seen_at=NOW,
            )
        )
        await session.commit()


async def _fetch_detail_url(db_factory, sid: str) -> str | None:
    async with db_factory() as session:
        row = (await session.scalars(select(StoreListing).where(StoreListing.store_item_id == sid))).one()
        return row.detail_url


class _SequenceProbeClient:
    """Per-URL scripted probe replies; the last reply repeats forever."""

    def __init__(self, sequences: dict[str, list[_FakeResponse]], **_: object) -> None:
        self._sequences = {url: list(replies) for url, replies in sequences.items()}
        self.probed: list[str] = []

    async def get(self, url: str) -> _FakeResponse:
        self.probed.append(url)
        replies = self._sequences[url]
        return replies.pop(0) if len(replies) > 1 else replies[0]

    async def aclose(self) -> None:
        return None


def _verify_patches(db_factory, monkeypatch, client) -> None:
    monkeypatch.setattr(maintenance.httpx, "AsyncClient", lambda **_: client)
    monkeypatch.setattr(maintenance, "SessionLocal", db_factory)
    monkeypatch.setattr(
        maintenance,
        "get_settings",
        lambda: Settings(_env_file=None, source_link_verify_confirm_delay_seconds=0),
    )


@pytest.mark.asyncio
async def test_verify_detail_links_single_transient_404_does_not_clear(db_factory, fixed_now, monkeypatch) -> None:
    """The 2026-12-16 sweep cleared live 360 links on a single 404 read.
    One transient 404.html redirect followed by a healthy second read must
    keep detail_url intact."""
    await _insert_qihoo_listing(db_factory, "600000268", "https://baoku.360.cn/xtgj/600000268.html")
    url = "https://baoku.360.cn/xtgj/600000268.html"
    client = _SequenceProbeClient({
        url: [
            _FakeResponse(200, "https://baoku.360.cn/404.html"),
            _FakeResponse(200, url),
        ]
    })
    _verify_patches(db_factory, monkeypatch, client)
    cleared = await maintenance.verify_source_detail_links()
    assert cleared == 0
    assert client.probed == [url, url]
    assert await _fetch_detail_url(db_factory, "600000268") == url


@pytest.mark.asyncio
async def test_verify_detail_links_needs_two_dead_reads_before_clearing(db_factory, fixed_now, monkeypatch) -> None:
    await _insert_qihoo_listing(db_factory, "104699011", "https://baoku.360.cn/xtgj/104699011.html")
    url = "https://baoku.360.cn/xtgj/104699011.html"
    client = _SequenceProbeClient({
        url: [_FakeResponse(200, "https://baoku.360.cn/404.html")]
    })
    _verify_patches(db_factory, monkeypatch, client)
    cleared = await maintenance.verify_source_detail_links()
    assert cleared == 1
    assert client.probed == [url, url]
    assert await _fetch_detail_url(db_factory, "104699011") is None


@pytest.mark.asyncio
async def test_recover_dead_detail_links_uses_live_xtgj_route(db_factory, fixed_now, monkeypatch) -> None:
    """recover_dead_detail_links must probe the live /xtgj route, not the
    retired /soft/show/appid route, and restore the xtgj URL on 200.

    fixed_now pins utcnow(): the 7-day recovery window is computed against
    the inserted row's last_seen_at (2026-09-03), so a real clock drifts the
    row out of the window a week after this test was written."""
    await _insert_qihoo_listing(db_factory, "2000000168", None)
    probed = _recover_patches(
        db_factory,
        monkeypatch,
        {"2000000168": _FakeResponse(200, "https://baoku.360.cn/xtgj/2000000168.html")},
    )
    restored = await maintenance.recover_dead_detail_links()
    assert restored == 1
    assert probed == ["https://baoku.360.cn/xtgj/2000000168.html"]
    assert await _fetch_detail_url(db_factory, "2000000168") == "https://baoku.360.cn/xtgj/2000000168.html"


@pytest.mark.asyncio
async def test_recover_dead_detail_links_skips_404_redirect(db_factory, monkeypatch) -> None:
    """A page that lands on 404.html (delisted product) stays cleared."""
    await _insert_qihoo_listing(db_factory, "104939", None)
    _recover_patches(
        db_factory,
        monkeypatch,
        {"104939": _FakeResponse(200, "https://baoku.360.cn/404.html")},
    )
    restored = await maintenance.recover_dead_detail_links()
    assert restored == 0
    assert await _fetch_detail_url(db_factory, "104939") is None


@pytest.mark.asyncio
async def test_dead_run_owner_reclaimed_even_when_lease_taken_over(
    db_factory, monkeypatch, fixed_now
) -> None:
    """运行行自己的 owner 已死、但源租约被新活进程接管：行立即回收，
    新持有者的租约分毫不动（2026-09-26 重启实测滞留 160min 的缺口）。"""
    monkeypatch.setattr(maintenance, "SessionLocal", db_factory)
    monkeypatch.setattr(maintenance, "_lease_owner_alive", lambda owner: owner == "live-owner")
    await insert_state_and_run_with_run_owner(
        db_factory,
        source="lenovo",
        state_owner="live-owner",
        run_owner="DESKTOP-X:999:1790431323.5:deadbeef",
        expires=NOW + timedelta(minutes=120),
        run_started=NOW - timedelta(minutes=30),
    )
    recovered = await maintenance.recover_source_leases()
    assert recovered == 1
    owner, expires = await fetch_lease(db_factory, "lenovo")
    assert owner == "live-owner"
    assert expires == NOW + timedelta(minutes=120)
    assert await fetch_run_status(db_factory, "lenovo") == "failed"


@pytest.mark.asyncio
async def test_live_run_owner_row_untouched(db_factory, monkeypatch, fixed_now) -> None:
    """运行行 owner 存活且未超兜底：不动。"""
    monkeypatch.setattr(maintenance, "SessionLocal", db_factory)
    monkeypatch.setattr(maintenance, "_lease_owner_alive", lambda owner: owner == "live-owner")
    await insert_state_and_run_with_run_owner(
        db_factory,
        source="lenovo",
        state_owner="live-owner",
        run_owner="live-owner",
        expires=NOW + timedelta(minutes=120),
        run_started=NOW - timedelta(minutes=5),
    )
    recovered = await maintenance.recover_source_leases()
    assert recovered == 0
    assert await fetch_run_status(db_factory, "lenovo") == "running"
