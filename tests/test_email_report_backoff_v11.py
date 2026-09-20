"""邮件报表指数退避 + 分级告警（v11）。

覆盖：
- run_report_and_record 失败分支的 next_retry_at 指数退避与封顶；
- 告警分级（第 2 次必告警，之后每 alert_every 次再告警）与成功清零；
- report_worker 的退避闸（未到期不 claim、到期后 claim 并清除退避）；
- next_retry_at 为 NULL 的旧行不受闸门影响。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.config import Settings
from app.models import (
    Base,
    EmailReportLog,
    EmailReportSettings,
    NotificationOutbox,
    Workspace,
)
from app.security import encrypt_secret
from app.services import email_report as email_report_module

T0 = datetime(2026, 9, 20, 12, 0, 0, tzinfo=timezone.utc)


def _as_utc(value: datetime | None) -> datetime | None:
    """sqlite 往返可能丢 tzinfo；统一到 aware UTC 再比较。"""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def make_settings(tmp_path, **overrides) -> Settings:
    values = {
        "_env_file": None,
        "report_dir": tmp_path / "reports",
        "dashboard_base_url": "http://radar.test",
        "app_secret_key": "x" * 48,
        "field_encryption_key": "",
    }
    values.update(overrides)
    return Settings(**values)


def _make_report_row(workspace_id: str, settings: Settings) -> EmailReportSettings:
    return EmailReportSettings(
        workspace_id=workspace_id,
        smtp_username="sender@example.com",
        smtp_password_encrypted=encrypt_secret("auth-code", settings),
        recipients=["a@example.com"],
        interval_hours=48,
        is_enabled=True,
    )


async def _make_workspace_row(session: AsyncSession, slug: str) -> Workspace:
    workspace = Workspace(name=slug, slug=slug)
    session.add(workspace)
    await session.flush()
    return workspace


async def _outbox_count(session: AsyncSession) -> int:
    return int(
        await session.scalar(
            select(func.count())
            .select_from(NotificationOutbox)
            .where(NotificationOutbox.channel_key.like("email-report:%"))
        )
    )


async def _run(session: AsyncSession, row: EmailReportSettings, settings: Settings) -> dict:
    return await email_report_module.run_report_and_record(session, row, settings)


async def test_failure_backoff_sequence_and_cap(db_session: AsyncSession, tmp_path, monkeypatch) -> None:
    """连续失败 4 次：退避依次为 base、2*base、4*base、min(8*base, cap)。"""
    settings = make_settings(tmp_path, email_report_retry_base_seconds=100, email_report_retry_max_seconds=600)
    workspace = await _make_workspace_row(db_session, "backoff-seq")
    row = _make_report_row(workspace.id, settings)
    db_session.add(row)
    await db_session.commit()

    # 固定入口 utcnow，让每次失败的退避计算可精确断言。
    monkeypatch.setattr(email_report_module, "utcnow", lambda: T0)
    expected = [100, 200, 400, 600]  # 第 4 次 8*base=800 被 cap=600 封顶
    with patch(
        "app.services.email_report.send_report_email",
        new=AsyncMock(side_effect=RuntimeError("smtp down")),
    ):
        for n, delay in enumerate(expected, start=1):
            result = await _run(db_session, row, settings)
            assert result["status"] == "failed"
            await db_session.commit()
            assert row.consecutive_failures == n
            assert _as_utc(row.next_retry_at) == T0 + timedelta(seconds=delay)
            # 失败不推进 last_report_at：窗口保留语义原样保留
            assert row.last_report_at is None

    logs = list((await db_session.execute(select(EmailReportLog))).scalars().all())
    assert len(logs) == 4
    assert all(log.status == "failed" for log in logs)

    # 新会话读回，验证退避时间确实持久化（sqlite 往返）。
    factory = async_sessionmaker(db_session.bind, expire_on_commit=False, class_=AsyncSession)
    async with factory() as fresh:
        persisted = await fresh.get(EmailReportSettings, row.id)
        assert persisted.consecutive_failures == 4
        assert _as_utc(persisted.next_retry_at) == T0 + timedelta(seconds=600)


async def test_alert_tiering_and_success_reset(db_session: AsyncSession, tmp_path, monkeypatch) -> None:
    """every=5：第 2 次告警，3/4 次静默，第 5 次再告警；成功后计数与退避清零。"""
    settings = make_settings(
        tmp_path,
        ntfy_topic="radar-test-topic",  # 让 enabled_notification_channels() 返回 ["ntfy"]
        email_report_alert_every_failures=5,
    )
    workspace = await _make_workspace_row(db_session, "alert-tier")
    row = _make_report_row(workspace.id, settings)
    db_session.add(row)
    await db_session.commit()

    # enqueue_report_alert 用 wall-clock 5 分钟桶去重；测试全程 <5min，桶不变，
    # 第 5 次告警会被去重吞掉。换成每次调用 +600s 的假 time 模块，让每次告警
    # 落在不同桶（该服务模块的 time 仅用于此桶计算）。
    class _FakeTime:
        def __init__(self) -> None:
            self.now = 1_000_000_000.0

        def time(self) -> float:
            self.now += 600
            return self.now

    monkeypatch.setattr(email_report_module, "time", _FakeTime())

    with patch(
        "app.services.email_report.send_report_email",
        new=AsyncMock(side_effect=RuntimeError("smtp down")),
    ):
        counts: dict[int, int] = {}
        for n in (1, 2, 3, 4, 5):
            await _run(db_session, row, settings)
            await db_session.commit()
            counts[n] = await _outbox_count(db_session)
            assert row.consecutive_failures == n

    assert counts[1] == 0  # 第 1 次失败：不告警
    assert counts[2] == 1  # 第 2 次：首次告警
    assert counts[3] == 1  # 3/4 次：静默
    assert counts[4] == 1
    assert counts[5] == 2  # 第 5 次（2+every）：再告警

    outbox_rows = list((await db_session.execute(select(NotificationOutbox))).scalars().all())
    assert sorted(r.payload_json["consecutive_failures"] for r in outbox_rows) == [2, 5]
    assert all(r.payload_json["event_type"] == "report_failed" for r in outbox_rows)

    # 成功一次：计数清零、退避闸解除。
    with patch("app.services.email_report.send_report_email", new=AsyncMock()):
        result = await _run(db_session, row, settings)
    await db_session.commit()
    assert result["status"] == "sent"
    assert row.consecutive_failures == 0
    assert row.next_retry_at is None
    assert row.last_report_status == "sent"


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


async def _seed_worker_row(factory, *, next_retry_at, status="failed", failures=1):
    """建一条按 interval 早已到期的报表行，返回 (id, seed 时的 last_report_at)。"""
    async with factory() as session:
        workspace = Workspace(name="worker-backoff", slug=f"worker-backoff-{next_retry_at is None}")
        session.add(workspace)
        await session.flush()
        now = datetime.now(timezone.utc)
        row = EmailReportSettings(
            workspace_id=workspace.id,
            is_enabled=True,
            interval_hours=48,
            last_report_at=now - timedelta(hours=49),  # 按 interval 早已到期
            last_report_status=status,
            consecutive_failures=failures,
            next_retry_at=next_retry_at(now),
        )
        session.add(row)
        await session.commit()
        return row.id, row.last_report_at


async def test_worker_backoff_gate_blocks_then_releases(db_engine, tmp_path, monkeypatch) -> None:
    """退避未到期不 claim；拨到过去后执行且 claim 清除退避。"""
    from app.workers import report_worker

    factory = async_sessionmaker(db_engine, expire_on_commit=False, class_=AsyncSession)
    monkeypatch.setattr(report_worker, "SessionLocal", factory)
    monkeypatch.setattr(report_worker, "get_settings", lambda: make_settings(tmp_path))

    row_id, seeded_last = await _seed_worker_row(
        factory, next_retry_at=lambda now: now + timedelta(minutes=10)
    )

    calls: list[str] = []

    async def fake_sent(session, settings_row, app_settings, **kwargs):
        calls.append(settings_row.id)
        settings_row.last_report_status = "sent"
        return {"status": "sent"}

    monkeypatch.setattr(report_worker, "run_report_and_record", fake_sent)

    # 未到期：闸门拦下，不 claim（last_report_at / status 不被改写）。
    stats = await report_worker.maybe_run_reports()
    assert stats == {"checked": 0, "sent": 0, "failed": 0}
    assert calls == []
    async with factory() as session:
        blocked = await session.get(EmailReportSettings, row_id)
        assert _as_utc(blocked.last_report_at) == _as_utc(seeded_last)
        assert blocked.last_report_status == "failed"
        assert _as_utc(blocked.next_retry_at) > datetime.now(timezone.utc)

    # 拨到过去：放行；claim 把 next_retry_at 清空（领取即清除）。
    async with factory() as session:
        row = await session.get(EmailReportSettings, row_id)
        row.next_retry_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        await session.commit()

    stats = await report_worker.maybe_run_reports()
    assert stats["sent"] == 1
    assert calls == [row_id]
    async with factory() as session:
        released = await session.get(EmailReportSettings, row_id)
        assert released.next_retry_at is None
        assert released.last_report_status == "sent"
        assert _as_utc(released.last_report_at) != _as_utc(seeded_last)


async def test_worker_null_next_retry_at_unaffected(db_engine, tmp_path, monkeypatch) -> None:
    """next_retry_at IS NULL 的旧行为不受闸门影响：到期即执行。"""
    from app.workers import report_worker

    factory = async_sessionmaker(db_engine, expire_on_commit=False, class_=AsyncSession)
    monkeypatch.setattr(report_worker, "SessionLocal", factory)
    monkeypatch.setattr(report_worker, "get_settings", lambda: make_settings(tmp_path))

    row_id, _ = await _seed_worker_row(factory, next_retry_at=lambda now: None, status="sent", failures=0)

    calls: list[str] = []

    async def fake_sent(session, settings_row, app_settings, **kwargs):
        calls.append(settings_row.id)
        settings_row.last_report_status = "sent"
        return {"status": "sent"}

    monkeypatch.setattr(report_worker, "run_report_and_record", fake_sent)
    stats = await report_worker.maybe_run_reports()
    assert stats["sent"] == 1
    assert calls == [row_id]
    async with factory() as session:
        row = await session.get(EmailReportSettings, row_id)
        assert row.next_retry_at is None
