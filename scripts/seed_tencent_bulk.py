"""Bulk seed catalog from Tencent API, fixing pagination & dedup."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from sqlalchemy import select
from app.db import SessionLocal
from app.models import StoreListing
from app.services.normalization import clean_text, normalize_name


async def main() -> None:
    import httpx

    ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    limit = 200
    all_items = []
    offset = 0

    async with httpx.AsyncClient(
        timeout=30,
        follow_redirects=True,
        headers={"User-Agent": ua, "Accept-Language": "zh-CN,zh;q=0.9", "Origin": "https://pc.qq.com", "Referer": "https://pc.qq.com/"},
    ) as client:
        for attempt in range(500):
            r = await client.get(
                "https://luban.m.qq.com/api/public/softReportApi/getSoftList",
                params={"pageNumber": (offset // limit) + 1, "pageSize": limit},
            )
            if r.status_code != 200:
                print(f"status {r.status_code} at offset {offset}")
                break
            data = r.json()
            items = data.get("list") or []
            if not items:
                print(f"empty items at offset {offset}")
                break
            all_items.extend(items)
            total = data.get("total", 0) or data.get("data", {}).get("total", 0)
            fetched = offset + len(items)
            if fetched >= total:
                break
            offset = fetched
            if attempt % 20 == 0:
                print(f"  progress {offset}/{total}")
            await asyncio.sleep(0.1)

        item_count = len(all_items)
        print(f"Fetched {item_count} items from Tencent API")

    # Bulk dedup by (source, store_item_id)
    existing_keys: set[tuple[str, str]] = set()
    async with SessionLocal() as s:
        rows = list((await s.execute(select(StoreListing.source, StoreListing.store_item_id)).all()))
        for source, sid in rows:
            existing_keys.add((str(source), str(sid)))

    inserted = 0
    now = datetime.now(timezone.utc)
    async with SessionLocal() as session:
        for idx, item in enumerate(all_items):
            sid = str(item.get("s") or item.get("softid") or item.get("id") or "")
            if not sid or sid == "0":
                continue
            key = ("tencent", sid)
            if key in existing_keys:
                continue
            name = clean_text(str(item.get("sn") or item.get("softname") or "")) or ""
            if not name:
                continue
            version = clean_text(str(item.get("ver") or item.get("version") or "")) or None
            if version and version.casefold() in {"unknown", "未知", "不明"}:
                version = None
            detail_url = f"https://pc.qq.com/detail/17/detail_{sid}.html"
            icon_url = str(item.get("lg") or item.get("logo") or "")
            if icon_url.startswith("//"):
                icon_url = "https:" + icon_url
            publisher = clean_text(str(item.get("publisher") or item.get("author") or "")) or None
            category_code = str(item.get("c") or "")
            # map category code to name if possible
            category = None
            if category_code:
                category_map = {
                    "1": "聊天", "2": "输入法", "3": "浏览器", "4": "下载", "5": "视频",
                    "6": "音乐", "7": "图像", "8": "安全", "9": "压缩刻录", "10": "系统",
                    "11": "网络", "12": "办公", "13": "编程", "14": "股票基金",
                    "15": "游戏", "16": "游戏", "17": "网络", "18": "娱乐", "99": "腾讯专区",
                }
                category = category_map.get(category_code)
            listing = StoreListing(
                source="tencent",
                store_item_id=sid,
                name=name,
                normalized_name=normalize_name(name),
                version_claimed=version,
                publisher_claimed=publisher,
                category=category,
                detail_url=detail_url,
                icon_url=icon_url or None,
                first_seen_at=now,
                last_seen_at=now,
                is_active=True,
                content_fingerprint=f"tencent-bulk-{idx}",
            )
            session.add(listing)
            inserted += 1
            existing_keys.add(key)
            if inserted % 500 == 0:
                await session.commit()
                print(f"  committed {inserted}/{item_count}")

        await session.commit()
        print(f"Inserted {inserted} new tencent entries (skipped {item_count - inserted} existing)")


asyncio.run(main())