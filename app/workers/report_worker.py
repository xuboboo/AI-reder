from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, or_, select, update

from app.config import get_settings
from app.db import SessionLocal, init_db
from app.models import EmailReportSettings
from app.services.email_report import run_report_and_record
from app.services.heartbeat import heartbeat_context

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger(__name__)

# A claimed report must finish well within 10 minutes; anything older is an
# abandoned claim from a crashed worker and can be safely retried.
CLAIM_STALE_MINUTES = 10


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def ensure_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


async def maybe_run_reports() -> dict[str, int]:
    settings = get_settings()
    now = utcnow()
    stats = {"checked": 0, "sent": 0, "failed": 0}
    async with SessionLocal() as session:
        rows = list(
            (
                await session.scalars(
                    select(EmailReportSettings).where(EmailReportSettings.is_enabled.is_(True))
                )
            ).all()
        )

    for row in rows:
        interval = timedelta(hours=max(row.interval_hours, 1))
        last = ensure_utc(row.last_report_at)
        if row.last_report_status == "sending":
            due = last is not None and (now - last) >= timedelta(minutes=CLAIM_STALE_MINUTES)
        elif last is None or (now - last) >= interval:
            due = True
        else:
            due = False
        # 退避闸：失败后 last_report_at 不推进（保留失败窗口语义），行会立即
        # 再到期；next_retry_at 单独承担"最早重试时间"，两者正交。NULL 表示
        # 无退避（旧行/首跑），不受闸门影响。
        retry_at = ensure_utc(row.next_retry_at)
        if due and retry_at is not None and retry_at > now:
            due = False
        if not due:
            continue
        stats["checked"] += 1
        prev_last = row.last_report_at
        window_start = prev_last if prev_last is not None else now - interval

        async with SessionLocal() as session:
            claimed = await session.execute(
                update(EmailReportSettings)
                .where(
                    EmailReportSettings.id == row.id,
                    or_(
                        EmailReportSettings.last_report_at.is_(None),
                        EmailReportSettings.last_report_at <= now - interval,
                        and_(
                            EmailReportSettings.last_report_status == "sending",
                            EmailReportSettings.last_report_at <= now - timedelta(minutes=CLAIM_STALE_MINUTES),
                        ),
                    ),
                    # 与预检同源的退避闸；并发 worker 之间靠 WHERE 原子判定。
                    or_(
                        EmailReportSettings.next_retry_at.is_(None),
                        EmailReportSettings.next_retry_at <= now,
                    ),
                )
                # 领取即清除退避：若 worker 在发送中途崩溃，stale-claim 重试
                # 不会被上一次失败留下的旧退避时间卡住。
                .values(last_report_at=now, last_report_status="sending", next_retry_at=None)
            )
            await session.commit()
            if claimed.rowcount != 1:
                # Another worker claimed this report; skip.
                continue
            current = await session.get(EmailReportSettings, row.id)
            if current is None:
                continue
            result = await run_report_and_record(
                session,
                current,
                settings,
                window_start=window_start,
                window_end=now,
            )
            if result["status"] == "failed":
                # Keep the failed window so the next cycle retries it.
                current.last_report_at = prev_last
                stats["failed"] += 1
            else:
                stats["sent"] += 1
            await session.commit()
    return stats


async def main() -> None:
    settings = get_settings()
    await init_db()
    logger.info("email report worker started; poll=%ss", settings.email_report_poll_seconds)
    async with heartbeat_context("report-worker", lane="delivery"):
        while True:
            try:
                stats = await maybe_run_reports()
                if stats["sent"] or stats["failed"]:
                    logger.info("email report worker stats=%s", stats)
            except Exception:
                logger.exception("email report worker iteration failed")
            await asyncio.sleep(max(settings.email_report_poll_seconds, 30))


if __name__ == "__main__":
    asyncio.run(main())
