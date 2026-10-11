from __future__ import annotations

import asyncio
import logging
import re
import smtplib
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import format_datetime, formataddr
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models import (
    DiscoveryEvent,
    EmailReportLog,
    EmailReportSettings,
    EventType,
    EvidenceSnapshot,
    NotificationChannel,
    NotificationOutbox,
    StoreListing,
    WatchRule,
)
from app.security import decrypt_secret
from app.source_registry import ACTIVE_SOURCE_KEYS, active_source_names
from app.timeutil import ensure_utc, utcnow

logger = logging.getLogger(__name__)

SHANGHAI_TZ = timezone(timedelta(hours=8))
SOURCE_NAMES = active_source_names()

HEADER_FILL = PatternFill("solid", fgColor="1F4E79")
MAJOR_FILL = PatternFill("solid", fgColor="FFF2CC")
HEADER_FONT = Font(bold=True, color="FFFFFF")
LINK_FONT = Font(color="0563C1", underline="single")


def fmt_shanghai(value: datetime) -> str:
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M")


def detect_major_jump(old_version: str | None, new_version: str | None) -> bool:
    """A version change is "major" when the leading numeric segment rises,
    e.g. 1.0 -> 10.0 or 2.5 -> 3.0, but not 1.0 -> 1.1 (or date-style years
    like 2026.08.30 -> 2026.09.01)."""
    if not old_version or not new_version:
        return False

    def parts(value: str) -> list[int] | None:
        match = re.search(r"\d+(?:\.\d+)*", value)
        if not match:
            return None
        return [int(part) for part in match.group().split(".")]

    old_parts = parts(old_version)
    new_parts = parts(new_version)
    if not old_parts or not new_parts:
        return False
    return new_parts[0] > old_parts[0]


async def collect_report_events(session: AsyncSession, start: datetime, end: datetime) -> list[dict]:
    rows = list(
        (
            await session.execute(
                select(
                    DiscoveryEvent.id,
                    DiscoveryEvent.event_type,
                    DiscoveryEvent.old_version,
                    DiscoveryEvent.new_version,
                    DiscoveryEvent.created_at,
                    StoreListing.name,
                    StoreListing.publisher_claimed,
                    StoreListing.category,
                    StoreListing.source,
                    StoreListing.detail_url,
                    StoreListing.store_item_id,
                    EvidenceSnapshot.sha256,
                )
                .join(StoreListing, StoreListing.id == DiscoveryEvent.listing_id)
                .outerjoin(EvidenceSnapshot, EvidenceSnapshot.id == DiscoveryEvent.evidence_snapshot_id)
                .where(
                    DiscoveryEvent.created_at >= start,
                    StoreListing.source.in_(ACTIVE_SOURCE_KEYS),
                    DiscoveryEvent.created_at < end,
                    DiscoveryEvent.event_type.in_(
                        [
                            EventType.STORE_FIRST_SEEN,
                            EventType.STORE_VERSION_CHANGED,
                            EventType.STORE_DISAPPEARED,
                        ]
                    ),
                )
                .order_by(DiscoveryEvent.created_at)
            )
        ).all()
    )
    return [
        {
            "event_id": row.id,
            "event_type": row.event_type.value,
            "old_version": row.old_version,
            "new_version": row.new_version,
            "created_at": row.created_at,
            "evidence_sha256": row.sha256,
            "name": row.name,
            "publisher": row.publisher_claimed,
            "category": row.category,
            "source": row.source,
            "source_name": SOURCE_NAMES.get(row.source, row.source),
            "detail_url": row.detail_url,
            "store_item_id": row.store_item_id,
            "is_major": detect_major_jump(row.old_version, row.new_version),
        }
        for row in rows
    ]


def _report_stats(rows: list[dict]) -> dict:
    stats = {
        "new_count": 0,
        "version_count": 0,
        "disappeared_count": 0,
        "major_count": 0,
        "by_source": {},
        "by_category": {},
    }
    for row in rows:
        event_type = row["event_type"]
        if event_type == EventType.STORE_FIRST_SEEN.value:
            stats["new_count"] += 1
        elif event_type == EventType.STORE_VERSION_CHANGED.value:
            stats["version_count"] += 1
            if row["is_major"]:
                stats["major_count"] += 1
        elif event_type == EventType.STORE_DISAPPEARED.value:
            stats["disappeared_count"] += 1
        source = row["source"]
        bucket = stats["by_source"].setdefault(source, {"new": 0, "version": 0, "disappeared": 0})
        bucket[{"store_first_seen": "new", "store_version_changed": "version", "store_disappeared": "disappeared"}.get(event_type, "new")] += 1
        category = (row["category"] or "未分类").strip() or "未分类"
        cat = stats["by_category"].setdefault(category, {"new": 0, "version": 0})
        if event_type in {EventType.STORE_FIRST_SEEN.value, EventType.STORE_VERSION_CHANGED.value}:
            cat["version" if event_type == EventType.STORE_VERSION_CHANGED.value else "new"] += 1
    return stats


def _write_header(ws, headers: list[str]) -> None:
    ws.append(headers)
    for cell in ws[1]:
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center")
    ws.freeze_panes = "A2"


def _safe_cell(value: object) -> object:
    """Neutralize spreadsheet formula injection.

    Store-fed strings (names, publishers, categories, versions) are third-party
    data; a value starting with =, +, - or @ would otherwise be evaluated as a
    formula when the report is opened in Excel. Prefixing with a single quote
    renders it as literal text (the quote is not visible in Excel).
    """
    if not isinstance(value, str):
        return value
    text = value.strip()
    if text and text[0] in "=+-@":
        return "'" + value
    return value


def _write_link(ws, row_idx: int, col: int, url: str | None) -> None:
    # Only http(s) targets become clickable links; anything else (javascript:,
    # file:, data:, vbscript:) is rendered as inert text to protect report
    # consumers from malicious store-supplied URLs.
    safe = _safe_cell(url)
    cell = ws.cell(row=row_idx, column=col, value=safe)
    if url and url.lower().startswith(("http://", "https://")):
        cell.hyperlink = url
        cell.font = LINK_FONT


def _set_widths(ws, widths: list[int]) -> None:
    for idx, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = width


def _dashboard_url(app_settings: Settings, event_id: str) -> str:
    return app_settings.dashboard_base_url.rstrip("/") + f"/?event={event_id}"


def build_report_xlsx(rows: list[dict], window_start: datetime, window_end: datetime, app_settings: Settings) -> bytes:
    from io import BytesIO

    wb = Workbook()
    first_rows = [r for r in rows if r["event_type"] == EventType.STORE_FIRST_SEEN.value]
    version_rows = [r for r in rows if r["event_type"] == EventType.STORE_VERSION_CHANGED.value]
    disappeared_rows = [r for r in rows if r["event_type"] == EventType.STORE_DISAPPEARED.value]
    stats = _report_stats(rows)

    # Sheet 1: new software.
    ws = wb.active
    ws.title = "新软件发现"
    _write_header(ws, ["序号", "软件名称", "开发商", "分类", "来源", "检测时间(上海)", "检测时间(UTC)", "来源详情链接", "雷达后台链接", "事件ID", "证据SHA256"])
    for idx, row in enumerate(first_rows, start=1):
        created = row["created_at"]
        ws.append([
            idx,
            _safe_cell(row["name"]),
            _safe_cell(row["publisher"]),
            _safe_cell(row["category"]),
            _safe_cell(row["source_name"]),
            fmt_shanghai(created),
            created.strftime("%Y-%m-%d %H:%M:%S") + "Z",
            None,
            None,
            row["event_id"],
            _safe_cell(row["evidence_sha256"]),
        ])
        _write_link(ws, idx + 1, 8, row["detail_url"])
        _write_link(ws, idx + 1, 9, _dashboard_url(app_settings, row["event_id"]))
    _set_widths(ws, [6, 34, 22, 18, 18, 19, 20, 44, 40, 40, 68])
    ws.auto_filter.ref = ws.dimensions

    # Sheet 2: version changes with major-update highlight.
    ws = wb.create_sheet("版本更新")
    _write_header(ws, ["序号", "软件名称", "开发商", "分类", "来源", "旧版本", "新版本", "重大更新", "检测时间(上海)", "检测时间(UTC)", "来源详情链接", "雷达后台链接", "事件ID", "证据SHA256"])
    for idx, row in enumerate(version_rows, start=1):
        ws.append([
            idx,
            _safe_cell(row["name"]),
            _safe_cell(row["publisher"]),
            _safe_cell(row["category"]),
            _safe_cell(row["source_name"]),
            _safe_cell(row["old_version"]),
            _safe_cell(row["new_version"]),
            "是" if row["is_major"] else "",
            fmt_shanghai(row["created_at"]),
            row["created_at"].strftime("%Y-%m-%d %H:%M:%S") + "Z",
            None,
            None,
            row["event_id"],
            _safe_cell(row["evidence_sha256"]),
        ])
        row_idx = idx + 1
        if row["is_major"]:
            for col in range(1, ws.max_column + 1):
                ws.cell(row=row_idx, column=col).fill = MAJOR_FILL
        _write_link(ws, row_idx, 11, row["detail_url"])
        _write_link(ws, row_idx, 12, _dashboard_url(app_settings, row["event_id"]))
    _set_widths(ws, [6, 34, 22, 18, 18, 18, 18, 10, 19, 20, 44, 40, 40, 68])
    ws.auto_filter.ref = ws.dimensions

    # Sheet 3: statistics overview.
    ws = wb.create_sheet("统计概览")
    summary = [
        ["统计窗口", f"{fmt_shanghai(window_start)} ~ {fmt_shanghai(window_end)}"],
        ["新软件发现", stats["new_count"]],
        ["版本更新", f'{stats["version_count"]}（其中重大更新 {stats["major_count"]} 项）'],
        ["疑似下架", stats["disappeared_count"]],
        ["报表生成时间", fmt_shanghai(utcnow())],
    ]
    for row in summary:
        ws.append(row)
    ws.append([])
    ws.append(["来源统计"])
    for cell in ws[ws.max_row]:
        cell.font = Font(bold=True)
    ws.append(["来源", "新软件", "版本更新", "疑似下架"])
    for cell in ws[ws.max_row]:
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
    for source, bucket in sorted(stats["by_source"].items(), key=lambda item: -sum(item[1].values())):
        ws.append([_safe_cell(SOURCE_NAMES.get(source, source)), bucket["new"], bucket["version"], bucket["disappeared"]])
    ws.append([])
    ws.append(["分类统计"])
    for cell in ws[ws.max_row]:
        cell.font = Font(bold=True)
    ws.append(["分类", "新软件", "版本更新"])
    for cell in ws[ws.max_row]:
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
    for category, bucket in sorted(stats["by_category"].items(), key=lambda item: -sum(item[1].values()))[:15]:
        ws.append([_safe_cell(category), bucket["new"], bucket["version"]])
    _set_widths(ws, [16, 40, 24, 20, 20])

    # Sheet 4: possibly delisted software.
    ws = wb.create_sheet("疑似下架")
    _write_header(ws, ["序号", "软件名称", "来源", "最后检测时间(上海)", "来源详情链接", "雷达后台链接", "事件ID"])
    for idx, row in enumerate(disappeared_rows, start=1):
        ws.append([
            idx,
            _safe_cell(row["name"]),
            _safe_cell(row["source_name"]),
            fmt_shanghai(row["created_at"]),
            None,
            None,
            row["event_id"],
        ])
        _write_link(ws, idx + 1, 5, row["detail_url"])
        _write_link(ws, idx + 1, 6, _dashboard_url(app_settings, row["event_id"]))
    _set_widths(ws, [6, 34, 18, 19, 44, 40, 40])

    buffer = BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def build_email_body(stats: dict, window_start: datetime, window_end: datetime) -> str:
    lines = [
        "PC 软件雷达 · 软件更新汇总",
        "",
        f"统计窗口：{fmt_shanghai(window_start)} ~ {fmt_shanghai(window_end)}",
        "",
        f"🆕 新软件发现 {stats['new_count']} 款",
        f"⬆️ 版本更新 {stats['version_count']} 项（其中重大更新 {stats['major_count']} 项）",
        f"⚠️ 疑似下架 {stats['disappeared_count']} 款",
        "",
    ]
    if stats["new_count"] or stats["version_count"]:
        lines.append("本期更新对象：")
        for row in stats.get("preview", []):
            if row["event_type"] == EventType.STORE_VERSION_CHANGED.value:
                lines.append(f"  · {row['name']}：{row['old_version']} → {row['new_version']}")
            else:
                lines.append(f"  · {row['name']}（新发现）")
        lines.append("")
    lines.append("完整明细（含来源链接、雷达后台与证据哈希）见附件 Excel。")
    return "\n".join(lines)


async def send_report_email(
    settings_row: EmailReportSettings,
    subject: str,
    body: str,
    attachment: bytes | None,
    attachment_name: str | None,
    app_settings: Settings,
) -> None:
    username = settings_row.smtp_username.strip()
    password = decrypt_secret(settings_row.smtp_password_encrypted, app_settings) if settings_row.smtp_password_encrypted else ""
    recipients = [recipient.strip() for recipient in settings_row.recipients if recipient and recipient.strip()]
    if not username or not password:
        raise ValueError("SMTP 账号或客户端授权码未配置")
    if not recipients:
        raise ValueError("未配置收件人")
    # Header-injection guard: CR/LF in any header value would let a crafted
    # value smuggle extra headers (Bcc, Reply-To, ...) into the message.
    def _header_safe(value: str, label: str) -> str:
        if "\r" in value or "\n" in value:
            raise ValueError(f"{label} 包含非法换行符")
        return value

    username = _header_safe(username, "发件邮箱")
    sender_name = _header_safe((settings_row.sender or "").strip() or username, "发件显示名")
    safe_recipients = [_header_safe(r, "收件人") for r in recipients]
    subject = _header_safe(subject, "邮件主题")
    message = EmailMessage()
    message["From"] = formataddr((sender_name, username))
    message["To"] = ", ".join(safe_recipients)
    message["Subject"] = subject
    message["Date"] = format_datetime(utcnow())
    message.set_content(body)
    if attachment is not None:
        message.add_attachment(
            attachment,
            maintype="application",
            subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            filename=attachment_name or "software_update_report.xlsx",
        )

    def _send_blocking() -> None:
        timeout = app_settings.request_timeout_seconds
        if settings_row.smtp_use_ssl:
            with smtplib.SMTP_SSL(settings_row.smtp_host, settings_row.smtp_port, timeout=timeout) as server:
                server.login(username, password)
                server.send_message(message)
            return
        with smtplib.SMTP(settings_row.smtp_host, settings_row.smtp_port, timeout=timeout) as server:
            server.ehlo()
            try:
                server.starttls()
                server.ehlo()
            except smtplib.SMTPException as exc:
                # Never silently fall back to plaintext: SMTP credentials
                # (app-specific passwords) would cross the network in clear.
                raise RuntimeError(f"SMTP STARTTLS 失败（{settings_row.smtp_host}），拒绝以明文模式发送") from exc
            server.login(username, password)
            server.send_message(message)

    await asyncio.to_thread(_send_blocking)


def archive_report(settings_row: EmailReportSettings, xlsx_bytes: bytes, app_settings: Settings) -> Path:
    directory = app_settings.report_dir
    directory.mkdir(parents=True, exist_ok=True)
    # Microsecond suffix prevents same-second collisions (manual send-now can
    # race the scheduled worker).
    name = f"software_update_report_{utcnow().strftime('%Y%m%d_%H%M%S_%f')}.xlsx"
    path = directory / name
    path.write_bytes(xlsx_bytes)
    return path


def cleanup_archive(settings_row: EmailReportSettings, app_settings: Settings) -> int:
    if settings_row.archive_days <= 0:
        return 0
    cutoff = utcnow() - timedelta(days=settings_row.archive_days)
    removed = 0
    for path in app_settings.report_dir.glob("software_update_report_*.xlsx"):
        try:
            if datetime.fromtimestamp(path.stat().st_mtime, timezone.utc) < cutoff:
                path.unlink(missing_ok=True)
                removed += 1
        except OSError:
            continue
    return removed


async def enqueue_report_alert(session: AsyncSession, settings_row: EmailReportSettings, error: str, app_settings: Settings) -> int:
    """Cross-channel alert when the digest keeps failing: goes through the same
    outbox as every other notification so Feishu/Telegram/ntfy/webhook receive it."""
    payload = {
        "event_id": f"email-report:{settings_row.id}",
        "event_type": "report_failed",
        "name": "邮件汇总报表",
        "source": "email_report",
        "source_name": "邮件汇总报表",
        "detected_at": utcnow().isoformat(),
        "error": error,
        "consecutive_failures": settings_row.consecutive_failures,
        "dashboard_url": app_settings.dashboard_base_url.rstrip("/") + "/#notifications",
    }
    created = 0
    bucket = int(time.time() // 300)
    for channel_type in app_settings.enabled_notification_channels():
        key = f"email-report:{settings_row.id}:env:{channel_type}:{bucket}"
        if await session.scalar(select(NotificationOutbox.id).where(NotificationOutbox.channel_key == key)):
            continue
        session.add(NotificationOutbox(channel_key=key, channel=channel_type, payload_json=payload))
        created += 1

    channels = list((await session.scalars(select(NotificationChannel).where(NotificationChannel.is_enabled.is_(True)))).all())
    rules = list((await session.scalars(select(WatchRule).where(WatchRule.is_enabled.is_(True)))).all())
    by_workspace: dict[str, list[NotificationChannel]] = {}
    by_id = {channel.id: channel for channel in channels}
    for channel in channels:
        by_workspace.setdefault(channel.workspace_id, []).append(channel)
    queued: set[str] = set()
    for rule in rules:
        if rule.event_types and "report_failed" not in rule.event_types:
            continue
        selected = [by_id[cid] for cid in rule.channel_ids if cid in by_id] if rule.channel_ids else by_workspace.get(rule.workspace_id, [])
        for channel in selected:
            if channel.id in queued:
                continue
            queued.add(channel.id)
            key = f"email-report:{settings_row.id}:db:{channel.id}:{bucket}"
            if await session.scalar(select(NotificationOutbox.id).where(NotificationOutbox.channel_key == key)):
                continue
            session.add(
                NotificationOutbox(
                    workspace_id=rule.workspace_id,
                    channel_id=channel.id,
                    channel_key=key,
                    channel=channel.channel_type.value,
                    payload_json={**payload, "watch_rule": rule.name},
                )
            )
            created += 1
    return created


def _window_for(settings_row: EmailReportSettings, now: datetime, window_hours: float | None) -> tuple[datetime, datetime]:
    if window_hours is not None:
        return now - timedelta(hours=float(window_hours)), now
    if settings_row.last_report_at is not None:
        return settings_row.last_report_at, now
    return now - timedelta(hours=settings_row.interval_hours), now


async def run_report_and_record(
    session: AsyncSession,
    settings_row: EmailReportSettings,
    app_settings: Settings,
    *,
    window_hours: float | None = None,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
) -> dict:
    """Generate, archive and send one digest; updates the settings row and
    appends an EmailReportLog. Does NOT commit (caller owns the transaction)."""
    now = utcnow()
    if window_start is not None:
        window_start = window_start
        window_end = window_end or now
    else:
        window_start, window_end = _window_for(settings_row, now, window_hours)
    rows = await collect_report_events(session, window_start, window_end)
    stats = _report_stats(rows)
    stats["preview"] = rows
    subject = (
        f"{(settings_row.subject_prefix or '').strip() or 'PC软件雷达'} 软件更新汇总 "
        f"{fmt_shanghai(window_start)} ~ {fmt_shanghai(window_end)}"
    )
    body = build_email_body(stats, window_start, window_end)
    try:
        xlsx = await asyncio.to_thread(build_report_xlsx, rows, window_start, window_end, app_settings)
        archive_path = await asyncio.to_thread(archive_report, settings_row, xlsx, app_settings)
        await send_report_email(settings_row, subject, body, xlsx, archive_path.name, app_settings)
        settings_row.last_report_at = now
        settings_row.last_report_status = "sent"
        settings_row.last_report_error = None
        settings_row.last_report_new_count = stats["new_count"]
        settings_row.last_report_version_count = stats["version_count"]
        settings_row.last_report_disappeared_count = stats["disappeared_count"]
        settings_row.last_report_path = str(archive_path)
        settings_row.consecutive_failures = 0
        # 成功即清掉退避闸：下次到期间隔回到正常的 interval_hours 语义。
        settings_row.next_retry_at = None
        session.add(
            EmailReportLog(
                workspace_id=settings_row.workspace_id,
                status="sent",
                window_start=window_start,
                window_end=window_end,
                new_count=stats["new_count"],
                version_count=stats["version_count"],
                disappeared_count=stats["disappeared_count"],
                major_count=stats["major_count"],
                recipients=list(settings_row.recipients),
                storage_path=str(archive_path),
            )
        )
        removed = cleanup_archive(settings_row, app_settings)
        if removed:
            logger.info("email report archive cleanup removed %d old files", removed)
        return {"status": "sent", **stats, "storage_path": str(archive_path)}
    except Exception as exc:
        logger.exception("email report generation/delivery failed")
        settings_row.last_report_status = "failed"
        settings_row.last_report_error = str(exc)[:4000]
        settings_row.consecutive_failures += 1
        # 指数退避：失败后 last_report_at 不推进（窗口语义，见 report_worker），
        # 行会立即再次到期；用 next_retry_at 单独承载"最早重试时间"，避免每
        # 个 poll 周期都打一遍 SMTP、EmailReportLog 无限增长。
        failures = settings_row.consecutive_failures
        delay = min(
            app_settings.email_report_retry_base_seconds * (2 ** (failures - 1)),
            app_settings.email_report_retry_max_seconds,
        )
        settings_row.next_retry_at = now + timedelta(seconds=delay)
        session.add(
            EmailReportLog(
                workspace_id=settings_row.workspace_id,
                status="failed",
                window_start=window_start,
                window_end=window_end,
                recipients=list(settings_row.recipients),
                error=str(exc)[:4000],
            )
        )
        n = settings_row.consecutive_failures
        # 分级告警：第 2 次必告警，之后每再失败 alert_every 次再告警一次，
        # 持续故障既不永久静默（旧 ==2 写法）也不每个周期刷屏。
        if n == 2 or (n > 2 and n % max(app_settings.email_report_alert_every_failures, 1) == 0):
            alerted = await enqueue_report_alert(session, settings_row, str(exc)[:1000], app_settings)
            logger.warning("email report failed %d times in a row; alerted %d notification targets", n, alerted)
        return {"status": "failed", "error": str(exc)}
