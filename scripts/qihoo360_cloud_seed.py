import asyncio
import sys
from pathlib import Path

sys.path.insert(0, ".")

import httpx

from sqlalchemy import select

from app.db import SessionLocal
from app.models import SourceExclusion, StoreListing, WatchedItem, utcnow
from app.services.entity_resolution import resolve_or_create_software
from app.services.normalization import normalize_name, stable_fingerprint

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)", "Referer": "https://baoku.360.cn/"}

# bapi 推荐榜发现的 360 云库 sid (baoku 网页未收录, 用户手工在商店可搜到)
CLOUD_SIDS = [
    "11", "600002696", "600004661", "600011671", "600013446", "600024153", "600024224",
    "600024459", "600024476", "600024498", "600024530", "600024749", "600024927",
    "600024934", "600024968", "600024982", "600024987", "600025042", "600025044",
    "600025116", "600025117", "600025118", "600025119", "600025127", "600025128",
    "600025129", "600025130", "600025131", "600025132", "600025177", "600025178",
    "600025179", "600025180", "600025183", "600025184", "600025186", "600025308",
    "600025309", "600025317", "600025318", "600025320", "600025321", "600025323",
    "600025324",
]


async def fetch_one(client: httpx.AsyncClient, sid: str) -> dict | None:
    try:
        r = await client.get("https://bapi.safe.360.cn/soft/info", params={"softid": sid})
        info = ((r.json() or {}).get("data") or {}).get("info") or {}
        if not info.get("softname"):
            return None
        return {
            "sid": sid,
            "name": str(info.get("softname"))[:500],
            "version": str(info.get("version") or "")[:200],
            "desc": str(info.get("desc") or "")[:4000],
            "date": str(info.get("date") or ""),
            "logo": str(info.get("logo") or ""),
            "os": str(info.get("soft_os") or ""),
        }
    except Exception:
        return None


async def main():
    async with httpx.AsyncClient(headers=UA, timeout=15) as c:
        async with SessionLocal() as session:
            added = watchers = 0
            for sid in CLOUD_SIDS:
                info = await fetch_one(c, sid)
                if not info:
                    continue
                existing = await session.scalar(
                    select(StoreListing).where(
                        StoreListing.source == "qihoo360",
                        StoreListing.store_item_id == sid,
                    )
                )
                now = utcnow()
                if existing is None:
                    software = await resolve_or_create_software(
                        session, name=info["name"], publisher=None
                    )
                    listing = StoreListing(
                        source="qihoo360",
                        store_item_id=sid,
                        name=info["name"],
                        normalized_name=normalize_name(info["name"]),
                        software_id=software.id,
                        version_claimed=info["version"] or None,
                        description=info["desc"] or None,
                        store_date=None,
                        icon_url=info["logo"] or None,
                        os_claimed=info["os"] or None,
                        detail_url=f"https://baoku.360.cn/soft/show/appid/{sid}",
                        content_fingerprint=stable_fingerprint({
                            "name": info["name"], "publisher": None,
                            "version": info["version"] or None, "description": info["desc"] or None,
                        }),
                        first_seen_at=now,
                        last_seen_at=now,
                        raw_metadata={"cloud_seeded": True, "bapi": True},
                    )
                    session.add(listing)
                    await session.flush()
                    print(f"[新增 listing] {sid} {info['name']} ({info['version']})")
                    added += 1
                # 无论新增与否, 挂 watch (已存在但被停用的也重新激活)
                watch = await session.scalar(
                    select(WatchedItem).where(
                        WatchedItem.source == "qihoo360",
                        WatchedItem.store_item_id == sid,
                    )
                )
                if watch is None:
                    session.add(WatchedItem(
                        source="qihoo360",
                        store_item_id=sid,
                        name=info["name"],
                        listing_id=(existing or listing).id,
                    ))
                    watchers += 1
                elif watch.is_active is False:
                    watch.is_active = True
                    watchers += 1
                if watch is not None:
                    watch.listing_id = (existing or listing).id
                await session.commit()
                await asyncio.sleep(0.25)
            print(f"\n完成: 新增 listings={added}, 新增 watch={watchers}")


asyncio.run(main())
