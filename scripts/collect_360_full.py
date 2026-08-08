"""Comprehensive 360 catalog collector via bapi search API."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from dateutil import parser as dt_parser
from sqlalchemy import func, select

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("360_full")

from app.config import get_settings
from app.db import SessionLocal, init_db
from app.models import StoreListing
from app.services.normalization import clean_text, normalize_name, stable_fingerprint, stable_item_id

SEARCH_QUERIES = (
    list("abcdefghijklmnopqrstuvwxyz0123456789")
    + list("安全办公聊天视频音乐输入法下载系统工具游戏图像影音文字阅读教学行业")
    + [
        "soft", "app", "win", "pc", "tool", "manager", "player", "viewer",
        "editor", "maker", "studio", "code", "pro", "free", "install",
        "中文", "免费", "下载", "电脑", "手机", "系统",
    ]
)


async def main() -> None:
    settings = get_settings()
    await init_db()
    logger.info("360 full catalog search start, %d queries", len(SEARCH_QUERIES))

    async with SessionLocal() as s:
        before = await s.scalar(
            select(func.count()).select_from(StoreListing).where(StoreListing.source == "qihoo360")
        )
        logger.info("360 current in catalog: %d", before)

    import httpx
    headers = {
        "User-Agent": settings.user_agent,
        "Accept": "application/json",
        "Referer": "https://baoku.360.cn/",
    }
    seen: dict[str, dict] = {}
    skipped = 0

    async with httpx.AsyncClient(timeout=15, headers=headers) as client:
        for idx, kw in enumerate(SEARCH_QUERIES):
            try:
                resp = await client.get(
                    "https://bapi.safe.360.cn/soft/search",
                    params={"keyword": kw, "size": 50},
                )
                resp.raise_for_status()
                payload = resp.json()
                items = (((payload or {}).get("data") or {}).get("list")) or []
                if not items:
                    skipped += 1
                    continue
                for item in items:
                    sid = item.get("softid")
                    key = f"360_{sid}" if sid is not None else normalize_name(str(item.get("softname") or ""))
                    if key not in seen:
                        seen[key] = item
            except Exception as exc:
                logger.warning("query %s failed: %s", kw, exc)
            if (idx + 1) % 10 == 0:
                logger.info("  %d/%d unique=%d empty=%d", idx + 1, len(SEARCH_QUERIES), len(seen), skipped)

    logger.info("360 API done: %d unique items", len(seen))

    now = datetime.now(timezone.utc)
    new_count = 0
    changed_count = 0

    async with SessionLocal() as s:
        for sid_str, item in seen.items():
            name = clean_text(str(item.get("softname") or "")) or ""
            version = clean_text(str(item.get("version") or "")) or ""
            if not name or not version:
                continue
            store_item_id = str(item.get("softid")) or stable_item_id("360", None, name)
            logo = item.get("logo") or ""
            if isinstance(logo, str) and logo.startswith("//"):
                logo = "https:" + logo
            desc = clean_text(str(item.get("desc") or ""))
            pub_date = None
            raw_date = str(item.get("date") or "")
            if raw_date:
                try:
                    pub_date = dt_parser.parse(raw_date)
                    if pub_date.tzinfo is None:
                        pub_date = pub_date.replace(tzinfo=timezone.utc)
                except (ValueError, OverflowError):
                    pass

            existing = await s.scalar(
                select(StoreListing).where(
                    StoreListing.source == "qihoo360",
                    StoreListing.store_item_id == store_item_id,
                )
            )
            fp = stable_fingerprint({
                "source": "qihoo360",
                "store_item_id": store_item_id,
                "name": name,
                "version_claimed": version,
            })
            if existing:
                existing.last_seen_at = now
                existing.is_active = True
                existing.version_claimed = version
                changed_count += 1
            else:
                s.add(StoreListing(
                    source="qihoo360",
                    store_item_id=store_item_id,
                    name=name,
                    normalized_name=normalize_name(name),
                    version_claimed=version,
                    description=desc,
                    icon_url=logo,
                    store_date=pub_date,
                    content_fingerprint=fp,
                    is_active=True,
                    first_seen_at=now,
                    last_seen_at=now,
                    raw_metadata={"source": "360_api_full_collect", "search_queries": len(SEARCH_QUERIES)},
                ))
                new_count += 1
            if (new_count + changed_count) % 200 == 0:
                await s.flush()
        await s.commit()

    async with SessionLocal() as s:
        total = await s.scalar(
            select(func.count()).select_from(StoreListing).where(StoreListing.source == "qihoo360")
        )
        logger.info("360 catalog done: total=%d new=%d changed=%d", total, new_count, changed_count)


if __name__ == "__main__":
    asyncio.run(main())