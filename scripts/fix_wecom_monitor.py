"""Configure 企业微信 library item and run one monitor check with current code."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone

from sqlalchemy import select

from app.config import get_settings
from app.db import SessionLocal
from app.models import (
    CheckTrigger,
    MonitorSourceType,
    SoftwareLibraryItem,
    TaskRecord,
    TaskStatus,
)
from app.monitoring import process_monitor_task
from app.resolvers.engine import resolve_latest_version

ITEM_ID = "4e8d6928-6648-49bd-8564-336654201cba"


async def main() -> None:
    settings = get_settings()
    async with SessionLocal() as session:
        item = await session.scalar(select(SoftwareLibraryItem).where(SoftwareLibraryItem.id == ITEM_ID))
        if item is None:
            # fallback by name
            item = await session.scalar(
                select(SoftwareLibraryItem).where(SoftwareLibraryItem.name == "企业微信")
            )
        if item is None:
            raise SystemExit("library item not found")

        item.source_type = MonitorSourceType.WINGET
        item.source_ref = "Tencent.WeCom"
        item.publisher = item.publisher or "腾讯科技(深圳)有限公司"
        item.official_url = item.official_url or "https://work.weixin.qq.com/"
        item.aliases = list({*(item.aliases or []), "WeCom", "WXWork", "Tencent WeCom"})
        item.is_enabled = True
        # clear failure backoff so UI no longer shows "4 weeks later"
        item.consecutive_failures = 0
        item.last_error = None
        item.next_check_at = datetime.now(timezone.utc)
        await session.commit()
        await session.refresh(item)
        print(
            "configured:",
            json.dumps(
                {
                    "id": item.id,
                    "name": item.name,
                    "source_type": item.source_type.value,
                    "source_ref": item.source_ref,
                    "publisher": item.publisher,
                    "official_url": item.official_url,
                },
                ensure_ascii=False,
            ),
        )

        fusion, diagnostics = await resolve_latest_version(session, settings, item)
        print(
            "resolve dry-run:",
            json.dumps(
                {
                    "selected": fusion.selected.observation.version if fusion.selected else None,
                    "confidence": fusion.confidence,
                    "observations": len(fusion.observations),
                    "diagnostics": diagnostics,
                },
                ensure_ascii=False,
                default=str,
            ),
        )
        if fusion.selected is None:
            raise SystemExit("resolve still returned no evidence")

        task = TaskRecord(
            workspace_id=item.workspace_id,
            task_type="monitor.check",
            subject="monitor.check.manual",
            dedupe_key=f"monitor.check.manual:{item.id}:{datetime.now(timezone.utc).timestamp()}",
            status=TaskStatus.RUNNING,
            priority=100,
            payload_json={"library_item_id": item.id, "trigger": CheckTrigger.MANUAL.value},
            max_attempts=1,
            attempt_count=1,
            started_at=datetime.now(timezone.utc),
        )
        session.add(task)
        await session.commit()
        await session.refresh(task)

        result = await process_monitor_task(session, task, settings)
        await session.commit()
        print("monitor result:", json.dumps(result, ensure_ascii=False, default=str))

        await session.refresh(item)
        print(
            "item after check:",
            json.dumps(
                {
                    "current_version": item.current_version,
                    "status": item.status.value if item.status else None,
                    "confidence": item.confidence,
                    "evidence_count": item.evidence_count,
                    "last_success_at": str(item.last_success_at),
                    "last_error": item.last_error,
                    "next_check_at": str(item.next_check_at),
                    "source_type": item.source_type.value,
                    "source_ref": item.source_ref,
                    "publisher": item.publisher,
                },
                ensure_ascii=False,
                default=str,
            ),
        )


if __name__ == "__main__":
    asyncio.run(main())