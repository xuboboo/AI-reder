"""Bulk populate catalog from Tencent public API (fastest path, 36K+ items)."""
from __future__ import annotations

import asyncio
from pathlib import Path

from sqlalchemy import select
from app.db import SessionLocal
from app.models import StoreListing
from app.algorithms.evidence import SOURCE_TRUST  # noqa: F401
from app.services.normalization import clean_text


async def main() -> None:
    import httpx
    ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    total_fetched = 0
    total_new = 0

    async with httpx.AsyncClient(timeout=25, follow_redirects=True, headers={"User-Agent": ua, "Accept-Language": "zh-CN,zh;q=0.9", "Origin": "https://pc.qq.com", "Referer": "https://pc.qq.com/"}) as client:
        # Fetch all categories from Tencent softReportApi
        # We pass an empty keyword to get all; or paginate through c0-c18
        # The API: GET https://luban.m.qq.com/api/public/softReportApi/getSoftList
        # Returns: {"code":0,"total":36438,"offset":0,"limit":28,"list":[...]}
        # We need to paginate through offset=N to get all

        limit = 200  # API seems to accept this or similar
        total = 0
        offset = 0
        all_items = []

        for attempt in range(500):  # safety cap
            r = await client.get(
                "https://luban.m.qq.com/api/public/softReportApi/getSoftList",
                params={"keyword": "", "pageNumber": (offset // limit) + 1, "pageSize": min(limit, 500), "sort": "-pubtime"},
            )
            if r.status_code != 200:
                print(f"API error {r.status_code} at offset {offset}")
                break
            try:
                data = r.json()
            except Exception:
                print(f"JSON decode fail at offset {offset}")
                break
            if data.get("code") != 0:
                print(f"API code {data.get('code')} at offset {offset}")
                break
            items = data.get("list") or data.get("data", {}).get("list") or []
            if not items:
                break
            all_items.extend(items)
            total = data.get("total", len(all_items))
            new_offset = offset + len(items)
            if new_offset <= offset:
                break
            offset = new_offset
            if offset >= total:
                break
            if attempt % 20 == 0:
                print(f"  progress {offset}/{total}")
            # be nice
            await asyncio.sleep(0.15)

        print(f"Fetched {len(all_items)} items from Tencent API")

        # Now upsert into StoreListing
        async with SessionLocal() as session:
            for idx, item in enumerate(all_items):
                name = clean_text(str(item.get("sn") or item.get("softname") or "")) or ""
                if not name:
                    continue
                package_id = str(item.get("s") or item.get("softid") or item.get("id") or "")
                if not package_id:
                    continue
                version = clean_text(str(item.get("ver") or item.get("version") or "")) or None
                if version and version.casefold() in {"unknown", "未知", "不明"}:
                    version = None
                detail_url = item.get("detail_url") or ""
                if not detail_url and package_id:
                    detail_url = f"https://pc.qq.com/detail/17/detail_{package_id}.html"
                icon_url = item.get("lg") or item.get("logo") or ""
                if isinstance(icon_url, str) and icon_url.startswith("//"):
                    icon_url = "https:" + icon_url
                publisher = clean_text(str(item.get("publisher") or item.get("author") or "")) or None

                store_item_id = f"tencent_{package_id}" if package_id else f"tencent_{name}"
                listing = await session.scalar(
                    select(StoreListing).where(
                        StoreListing.source == "tencent",
                        StoreListing.store_item_id == store_item_id,
                        StoreListing.name == name,
                    )
                )
                if listing:
                    if version and not listing.version_claimed:
                        listing.version_claimed = version
                        listing.content_fingerprint = f"updated-{idx}"
                    continue

                from datetime import datetime, timezone
                now = datetime.now(timezone.utc)
                listing = StoreListing(
                    source="tencent",
                    store_item_id=store_item_id,
                    name=name,
                    normalized_name=__import__("app.services.normalization", fromlist=["normalize_name"]).normalize_name(name),
                    version_claimed=version,
                    publisher_claimed=publisher,
                    detail_url=detail_url,
                    icon_url=icon_url or None,
                    first_seen_at=now,
                    last_seen_at=now,
                    is_active=True,
                    content_fingerprint=f"bulk-{idx}",
                )
                session.add(listing)
                total_new += 1
                total_fetched += 1
                if idx % 200 == 0:
                    await session.commit()
                    print(f"  committed {idx}/{len(all_items)} (new={total_new})")
            await session.commit()
            print(f"Final: total_fetched={total_fetched} new={total_new}")


if __name__ == "__main__":
    asyncio.run(main())