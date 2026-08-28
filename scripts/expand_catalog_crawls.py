"""Expand catalog coverage: configure all sources and trigger immediate crawls."""
from __future__ import annotations

import asyncio
import json
from typing import Any

from sqlalchemy import select

from app.db import SessionLocal
from app.models import SourceHealthStatus, SourceState
from app.services.collector_runner import run_collector

TENCENT_ALL_CATS = [
    f"https://pc.qq.com/category/c{i}.html" for i in range(0, 19)
]
# Additional 360 endpoints
QIHAO360_URLS = [
    "https://open.soft.360.cn/newest.php",
    "https://open.soft.360.cn/rank.php",
]


async def main() -> None:
    # 1) Reset MS Store source state from disabled -> healthy
    async with SessionLocal() as session:
        ms = await session.scalar(
            select(SourceState).where(SourceState.source == "msstore")
        )
        if ms and ms.health_status != SourceHealthStatus.DISABLED:
            pass  # already healthy
        elif ms:
            ms.health_status = SourceHealthStatus.HEALTHY
            ms.health_score = 100.0
            ms.cooldown_until = None
            ms.consecutive_failures = 0
            ms.base_rpm_limit = 10
            ms.base_concurrency = 1
            ms.manually_overridden = True
            print("reset msstore source state to healthy")
        else:
            print("msstore source state not found - create")

        # 2) Override tencent config: add all categories & more pages
        import os
        os.environ.setdefault("TENCENT_LIST_URLS", json.dumps(TENCENT_ALL_CATS))
        os.environ.setdefault("TENCENT_MAX_LIST_PAGES", "50")
        os.environ.setdefault("QIHOO360_LIST_URLS", json.dumps(QIHAO360_URLS))
        os.environ.setdefault("QIHOO360_MAX_LIST_PAGES", "10")
        os.environ.setdefault("MSSTORE_ENABLED", "true")
        # Force re-read
        from app.config import get_settings
        s = get_settings(force_reload=True)
        print("new tencent_list_urls count:", len(s.tencent_list_urls))
        print("new qihoo360_list_urls:", s.qihoo360_list_urls)
        print("new tencent_max_list_pages:", s.tencent_max_list_pages)
        print("msstore_enabled:", s.msstore_enabled)
        # Write to .env so scheduler picks up
        with open(".env", encoding="utf-8") as f:
            env = f.read()
        updates = {
            "TENCENT_LIST_URLS": json.dumps(TENCENT_ALL_CATS),
            "TENCENT_MAX_LIST_PAGES": "50",
            "QIHOO360_MAX_LIST_PAGES": "10",
            "MSSTORE_ENABLED": "true",
        }
        for k, v in updates.items():
            if f"{k}=" in env:
                env = env.replace(f"{k}={os.environ.get(k, '')}", f"{k}={v}")
            else:
                env += f"\n{k}={v}"
        with open(".env", "w", encoding="utf-8") as f:
            f.write(env)
        print(".env updated")

        await session.commit()

    # 3) Trigger tencent and qihoo360 crawls
    print("triggering tencent crawl...")
    try:
        result = await run_collector("tencent")
        print(f"tencent: fetched {result.fetched_count} new {result.new_count} changed {result.changed_count} errors {result.error_count}")
    except Exception as exc:
        print(f"tencent failed: {exc}")

    print("triggering qihoo360 crawl...")
    try:
        result = await run_collector("qihoo360")
        print(f"qihoo360: fetched {result.fetched_count} new {result.new_count} changed {result.changed_count} errors {result.error_count}")
    except Exception as exc:
        print(f"qihoo360 failed: {exc}")


if __name__ == "__main__":
    asyncio.run(main())