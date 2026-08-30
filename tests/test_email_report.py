from __future__ import annotations

import smtplib
from datetime import datetime, timedelta, timezone
from io import BytesIO
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from openpyxl import load_workbook
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api import _valid_email_address
from app.config import Settings
from app.models import (
    Base,
    DiscoveryEvent,
    EmailReportLog,
    EmailReportSettings,
    EventType,
    StoreListing,
    Workspace,
)
from app.security import encrypt_secret
from app.services.email_report import (
    _safe_cell,
    build_email_body,
    build_report_xlsx,
    cleanup_archive,
    collect_report_events,
    detect_major_jump,
    fmt_shanghai,
    run_report_and_record,
    send_report_email,
)


def make_settings(tmp_path) -> Settings:
    return Settings(
        _env_file=None,
        report_dir=tmp_path / "reports",
        dashboard_base_url="http://radar.test",
        app_secret_key="x" * 48,
        field_encryption_key="",
    )


def make_listing(**overrides) -> StoreListing:
    now = datetime.now(timezone.utc)
    values = {
        "source": "tencent",
        "store_item_id": "123",
        "name": "Example App",
        "normalized_name": "example app",
        "publisher_claimed": "Example Inc.",
        "version_claimed": "2.0.0",
        "category": "办公",
        "content_fingerprint": "a" * 64,
        "first_seen_at": now,
        "last_seen_at": now,
        "is_active": True,
        "detail_url": "https://pc.qq.com/detail/123",
        "raw_metadata": {},
    }
    values.update(overrides)
    return StoreListing(**values)


def make_event(listing: StoreListing, event_type: EventType, created_at: datetime, **overrides) -> DiscoveryEvent:
    values = {"event_type": event_type, "old_version": None, "new_version": None, "changed_fields": []}
    values.update(overrides)
    return DiscoveryEvent(listing=listing, listing_id=listing.id, created_at=created_at, **values)


@pytest.fixture
async def db_engine(tmp_path):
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
async def db_session(db_engine):
    factory = async_sessionmaker(db_engine, expire_on_commit=False, class_=AsyncSession)
    async with factory() as session:
        yield session


def test_detect_major_jump() -> None:
    assert detect_major_jump("1.0", "10.0") is True
    assert detect_major_jump("2.5", "3.0") is True
    assert detect_major_jump("v1.2.3", "v2.0.0") is True
    assert detect_major_jump("1.0", "1.1") is False
    assert detect_major_jump("1.0.5", "1.0.6") is False
    assert detect_major_jump("2026.08.30", "2026.09.01") is False
    assert detect_major_jump("1.0", None) is False
    assert detect_major_jump("", "2.0") is False


def test_fmt_shanghai() -> None:
    value = datetime(2026, 8, 30, 2, 0, 0, tzinfo=timezone.utc)
    assert fmt_shanghai(value) == "2026-08-30 10:00"
    naive = datetime(2026, 8, 30, 2, 0, 0)
    assert fmt_shanghai(naive) == "2026-08-30 10:00"


def test_safe_cell_neutralizes_formula_injection() -> None:
    assert _safe_cell("=HYPERLINK(\"http://evil\")") == "'=HYPERLINK(\"http://evil\")"
    assert _safe_cell("+SUM(A1:A9)") == "'+SUM(A1:A9)"
    assert _safe_cell("-2+3") == "'-2+3"
    assert _safe_cell("@cmd") == "'@cmd"
    assert _safe_cell("=1") == "'=1"
    assert _safe_cell("正常名称") == "正常名称"
    assert _safe_cell("QQ浏览器") == "QQ浏览器"
    assert _safe_cell(42) == 42
    assert _safe_cell(None) is None


def test_valid_email_address() -> None:
    assert _valid_email_address("a@example.com") is True
    assert _valid_email_address("a.b+c@example.co.uk") is True
    assert _valid_email_address("admin@localhost") is True  # internal mailbox
    assert _valid_email_address("a@corp") is True
    assert _valid_email_address("a@example.com\r\nbcc:evil@x.com") is False
    assert _valid_email_address("a b@example.com") is False
    assert _valid_email_address("@example.com") is False
    assert _valid_email_address("a@@example.com") is False
    assert _valid_email_address("a@") is False
    assert _valid_email_address("a@-x.com") is False
    assert _valid_email_address("a@x.com-") is False


def test_xlsx_formula_injection_neutralized(tmp_path) -> None:
    settings = make_settings(tmp_path)
    now = datetime(2026, 8, 30, 12, 0, 0, tzinfo=timezone.utc)
    rows = [
        {
            "event_id": "evt-x-1",
            "event_type": EventType.STORE_FIRST_SEEN.value,
            "old_version": None,
            "new_version": "=1+1",
            "created_at": now,
            "evidence_sha256": None,
            "name": '=HYPERLINK("http://evil","x")',
            "publisher": "+CONCAT(A1)",
            "category": "@SUM(1)",
            "source": "tencent",
            "source_name": "腾讯软件中心",
            "detail_url": "javascript:alert(1)",
            "store_item_id": "s-x",
            "is_major": False,
        }
    ]
    payload = build_report_xlsx(rows, now - timedelta(days=2), now, settings)
    wb = load_workbook(BytesIO(payload))
    ws = wb["新软件发现"]
    assert ws["B2"].value.startswith("'=")
    assert ws["C2"].value.startswith("'+")
    assert ws["D2"].value.startswith("'@")
    # Non-http detail URL is inert text, NOT a clickable hyperlink.
    assert ws["H2"].value == "javascript:alert(1)"
    assert ws["H2"].hyperlink is None
    ws_ver = wb["版本更新"]
    assert ws_ver.max_row == 1  # formula-injected "new_version" row is not a version change


async def test_email_header_injection_rejected(tmp_path) -> None:
    settings = make_settings(tmp_path)
    row = EmailReportSettings(
        workspace_id="w",
        smtp_username="sender@example.com",
        smtp_password_encrypted=encrypt_secret("auth-code", settings),
        recipients=["a@example.com"],
    )
    with patch("app.services.email_report.smtplib.SMTP_SSL") as ssl_mock:
        with pytest.raises(ValueError, match="非法换行符"):
            await send_report_email(row, "正常主题\r\nBcc: evil@example.com", "正文", None, None, settings)
    ssl_mock.assert_not_called()


def test_build_report_xlsx(tmp_path) -> None:
    settings = make_settings(tmp_path)
    now = datetime(2026, 8, 30, 12, 0, 0, tzinfo=timezone.utc)
    rows = [
        {
            "event_id": "evt-new-1",
            "event_type": EventType.STORE_FIRST_SEEN.value,
            "old_version": None,
            "new_version": "1.0.0",
            "created_at": now,
            "evidence_sha256": "abc123",
            "name": "New App",
            "publisher": "New Corp",
            "category": "工具",
            "source": "tencent",
            "source_name": "腾讯软件中心",
            "detail_url": "https://pc.qq.com/detail/new1",
            "store_item_id": "s1",
            "is_major": False,
        },
        {
            "event_id": "evt-ver-1",
            "event_type": EventType.STORE_VERSION_CHANGED.value,
            "old_version": "1.0.0",
            "new_version": "10.0.0",
            "created_at": now,
            "evidence_sha256": "def456",
            "name": "Big Jump",
            "publisher": "Jump Corp",
            "category": "办公",
            "source": "qihoo360",
            "source_name": "360 软件开放平台",
            "detail_url": "https://baoku.360.cn/show/1",
            "store_item_id": "s2",
            "is_major": True,
        },
        {
            "event_id": "evt-gone-1",
            "event_type": EventType.STORE_DISAPPEARED.value,
            "old_version": None,
            "new_version": None,
            "created_at": now,
            "evidence_sha256": None,
            "name": "Gone App",
            "publisher": None,
            "category": "游戏",
            "source": "tencent",
            "source_name": "腾讯软件中心",
            "detail_url": None,
            "store_item_id": "s3",
            "is_major": False,
        },
    ]
    payload = build_report_xlsx(rows, now - timedelta(days=2), now, settings)
    assert payload.startswith(b"PK")  # valid zip/xlsx container
    wb = load_workbook(BytesIO(payload))
    assert wb.sheetnames == ["新软件发现", "版本更新", "统计概览", "疑似下架"]

    ws_new = wb["新软件发现"]
    assert ws_new["A1"].value == "序号"
    assert ws_new["B2"].value == "New App"
    assert ws_new["C2"].value == "New Corp"
    assert ws_new["H2"].hyperlink.target == "https://pc.qq.com/detail/new1"
    assert ws_new["I2"].hyperlink.target == "http://radar.test/?event=evt-new-1"
    assert ws_new["K2"].value == "abc123"
    assert ws_new["F2"].value == fmt_shanghai(now)

    ws_ver = wb["版本更新"]
    assert ws_ver["B2"].value == "Big Jump"
    assert ws_ver["F2"].value == "1.0.0"
    assert ws_ver["G2"].value == "10.0.0"
    assert ws_ver["H2"].value == "是"
    assert ws_ver["N2"].value == "def456"

    ws_stats = wb["统计概览"]
    values = [cell.value for row in ws_stats.iter_rows() for cell in row if cell.value is not None]
    assert "新软件发现" in values
    assert "版本更新" in values
    assert "疑似下架" in values
    assert "腾讯软件中心" in values

    ws_gone = wb["疑似下架"]
    assert ws_gone["B2"].value == "Gone App"


def test_build_email_body() -> None:
    start = datetime(2026, 8, 28, 12, 0, 0, tzinfo=timezone.utc)
    end = datetime(2026, 8, 30, 12, 0, 0, tzinfo=timezone.utc)
    body = build_email_body(
        {
            "new_count": 1,
            "version_count": 2,
            "major_count": 1,
            "disappeared_count": 0,
            "preview": [
                {"event_type": EventType.STORE_FIRST_SEEN.value, "name": "New App", "old_version": None, "new_version": "1.0"},
                {"event_type": EventType.STORE_VERSION_CHANGED.value, "name": "Big Jump", "old_version": "1.0", "new_version": "10.0"},
            ],
        },
        start,
        end,
    )
    assert "新软件发现 1 款" in body
    assert "版本更新 2 项" in body
    assert "Big Jump：1.0 → 10.0" in body
    assert "附件 Excel" in body


async def test_collect_report_events_filters(db_session: AsyncSession) -> None:
    now = datetime(2026, 8, 30, 12, 0, 0, tzinfo=timezone.utc)
    listing = make_listing()
    db_session.add(listing)
    await db_session.flush()
    db_session.add_all(
        [
            make_event(listing, EventType.STORE_FIRST_SEEN, now - timedelta(hours=10), new_version="1.0.0"),
            make_event(listing, EventType.STORE_VERSION_CHANGED, now - timedelta(hours=5), old_version="1.0.0", new_version="2.0.0"),
            make_event(listing, EventType.STORE_METADATA_CHANGED, now - timedelta(hours=4), changed_fields=["category"]),
            make_event(listing, EventType.STORE_DISAPPEARED, now - timedelta(hours=1)),
        ]
    )
    await db_session.commit()

    rows = await collect_report_events(db_session, now - timedelta(days=2), now)
    types = [row["event_type"] for row in rows]
    assert types.count(EventType.STORE_FIRST_SEEN.value) == 1
    assert types.count(EventType.STORE_VERSION_CHANGED.value) == 1
    assert types.count(EventType.STORE_DISAPPEARED.value) == 1
    assert EventType.STORE_METADATA_CHANGED.value not in types
    assert rows[0]["name"] == "Example App"
    assert rows[0]["detail_url"] == "https://pc.qq.com/detail/123"


async def test_run_report_success(db_session: AsyncSession, tmp_path) -> None:
    settings = make_settings(tmp_path)
    workspace = Workspace(name="ws", slug="ws")
    db_session.add(workspace)
    await db_session.flush()
    row = EmailReportSettings(
        workspace_id=workspace.id,
        smtp_username="sender@example.com",
        smtp_password_encrypted=encrypt_secret("auth-code", settings),
        recipients=["a@example.com", "b@example.com"],
        interval_hours=48,
        is_enabled=True,
    )
    db_session.add(row)
    await db_session.commit()

    with patch("app.services.email_report.send_report_email", new=AsyncMock()) as send_mock:
        result = await run_report_and_record(db_session, row, settings)
    await db_session.commit()

    assert result["status"] == "sent"
    assert result["new_count"] == 0
    send_mock.assert_awaited_once()
    sent_args = send_mock.await_args
    assert sent_args.args[3] is not None  # attachment bytes
    assert sent_args.args[4].endswith(".xlsx")  # attachment filename
    assert row.last_report_status == "sent"
    assert row.consecutive_failures == 0
    assert row.last_report_at is not None
    logs = list((await db_session.execute(select(EmailReportLog))).scalars().all())
    assert len(logs) == 1
    assert logs[0].status == "sent"
    assert logs[0].recipients == ["a@example.com", "b@example.com"]
    assert (settings.report_dir / logs[0].storage_path.split("/")[-1]).exists()


async def test_run_report_failure_retries_window(db_session: AsyncSession, tmp_path) -> None:
    settings = make_settings(tmp_path)
    workspace = Workspace(name="ws2", slug="ws2")
    db_session.add(workspace)
    await db_session.flush()
    row = EmailReportSettings(
        workspace_id=workspace.id,
        smtp_username="sender@example.com",
        smtp_password_encrypted=encrypt_secret("auth-code", settings),
        recipients=["a@example.com"],
        interval_hours=48,
        is_enabled=True,
    )
    db_session.add(row)
    await db_session.commit()

    with patch("app.services.email_report.send_report_email", new=AsyncMock(side_effect=RuntimeError("smtp down"))):
        result = await run_report_and_record(db_session, row, settings)
    await db_session.commit()

    assert result["status"] == "failed"
    assert "smtp down" in str(result["error"])
    assert row.last_report_status == "failed"
    assert row.consecutive_failures == 1
    assert row.last_report_at is None  # failed window kept for retry
    logs = list((await db_session.execute(select(EmailReportLog))).scalars().all())
    assert len(logs) == 1
    assert logs[0].status == "failed"


async def test_send_report_email_smtp(db_session: AsyncSession, tmp_path) -> None:
    settings = make_settings(tmp_path)
    workspace = Workspace(name="ws3", slug="ws3")
    db_session.add(workspace)
    await db_session.flush()
    row = EmailReportSettings(
        workspace_id=workspace.id,
        smtp_host="smtp.qiye.aliyun.com",
        smtp_port=465,
        smtp_use_ssl=True,
        smtp_username="sender@example.com",
        smtp_password_encrypted=encrypt_secret("auth-code", settings),
        sender="PC 软件雷达",
        recipients=["a@example.com"],
        subject_prefix="[PC软件雷达]",
    )
    server = MagicMock()
    server.__enter__.return_value = server
    with patch("app.services.email_report.smtplib.SMTP_SSL", return_value=server) as ssl_mock:
        from app.services.email_report import send_report_email

        await send_report_email(row, "主题", "正文", b"PKfake", "r.xlsx", settings)
    ssl_mock.assert_called_once_with("smtp.qiye.aliyun.com", 465, timeout=settings.request_timeout_seconds)
    server.login.assert_called_once_with("sender@example.com", "auth-code")
    server.send_message.assert_called_once()
    sent = server.send_message.call_args.args[0]
    assert sent["Subject"] == "主题"
    assert sent["To"] == "a@example.com"
    assert "sender@example.com" in str(sent["From"])


def test_cleanup_archive(tmp_path) -> None:
    settings = make_settings(tmp_path)
    settings.report_dir.mkdir(parents=True, exist_ok=True)
    old = settings.report_dir / "software_update_report_20260101_000000.xlsx"
    new = settings.report_dir / "software_update_report_20260830_000000.xlsx"
    old.write_bytes(b"old")
    new.write_bytes(b"new")
    row = EmailReportSettings(workspace_id="w", archive_days=7)
    import time

    old_time = time.time() - 30 * 86400
    new_time = time.time() - 1 * 86400
    import os

    os.utime(old, (old_time, old_time))
    os.utime(new, (new_time, new_time))
    removed = cleanup_archive(row, settings)
    assert removed == 1
    assert not old.exists()
    assert new.exists()


async def test_worker_runs_due_report_and_restores_on_failure(db_engine, tmp_path, monkeypatch) -> None:
    from app.workers import report_worker

    factory = async_sessionmaker(db_engine, expire_on_commit=False, class_=AsyncSession)
    monkeypatch.setattr(report_worker, "SessionLocal", factory)
    settings = make_settings(tmp_path)
    monkeypatch.setattr(report_worker, "get_settings", lambda: settings)
    now = datetime.now(timezone.utc)

    async with factory() as session:
        workspace = Workspace(name="w4", slug="w4")
        session.add(workspace)
        await session.flush()
        row = EmailReportSettings(
            workspace_id=workspace.id,
            is_enabled=True,
            interval_hours=48,
            last_report_at=now - timedelta(hours=49),
            last_report_status="sent",
        )
        session.add(row)
        await session.commit()

    windows: list[datetime] = []

    async def fake_run(session, settings_row, app_settings, **kwargs):
        settings_row.last_report_at = datetime.now(timezone.utc)
        settings_row.last_report_status = "sent"
        session.add(
            EmailReportLog(
                workspace_id=settings_row.workspace_id,
                status="sent",
                window_start=kwargs["window_start"],
                window_end=kwargs["window_end"],
            )
        )
        windows.append(kwargs["window_start"])
        return {"status": "sent"}

    monkeypatch.setattr(report_worker, "run_report_and_record", fake_run)
    stats = await report_worker.maybe_run_reports()
    assert stats["sent"] == 1
    assert len(windows) == 1
    expected = report_worker.ensure_utc(now - timedelta(hours=49))
    assert abs((report_worker.ensure_utc(windows[0]) - expected).total_seconds()) < 60

    # A second pass immediately afterwards must not double-send.
    stats = await report_worker.maybe_run_reports()
    assert stats["sent"] == 0

    # Failure keeps the failed window for the next cycle.
    async with factory() as session:
        row = await session.get(EmailReportSettings, row.id)
        row.last_report_at = now - timedelta(hours=50)
        row.last_report_status = "sent"
        await session.commit()
    previous = row.last_report_at

    async def fake_fail(session, settings_row, app_settings, **kwargs):
        settings_row.last_report_status = "failed"
        settings_row.last_report_error = "boom"
        settings_row.consecutive_failures = 1
        session.add(
            EmailReportLog(
                workspace_id=settings_row.workspace_id,
                status="failed",
                window_start=kwargs["window_start"],
                window_end=kwargs["window_end"],
                error="boom",
            )
        )
        return {"status": "failed", "error": "boom"}

    monkeypatch.setattr(report_worker, "run_report_and_record", fake_fail)
    stats = await report_worker.maybe_run_reports()
    assert stats["failed"] == 1
    async with factory() as session:
        restored = await session.get(EmailReportSettings, row.id)
        assert report_worker.ensure_utc(restored.last_report_at) == report_worker.ensure_utc(previous)
        assert restored.last_report_status == "failed"
        assert restored.consecutive_failures == 1
