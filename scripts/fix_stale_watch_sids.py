"""Fix watch entries pointing at dead/migrated 360 sids.

Some watched items carry listing detail_urls that render as the 6,944-byte
soft-404 shell (the store migrated the software to a new appid). This script
re-queries baoku SSR search for each stale item, takes the first same-name hit
whose detail page is a real one, and repoints the WatchedItem to that listing
(creating the listing from bapi info if absent). The old watch row is retired
(is_active=False) preserving history.

Usage: python scripts/fix_stale_watch_sids.py
"""
from __future__ import annotations

import asyncio
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx

from sqlalchemy import select

from app.db import SessionLocal
from app.models import StoreListing, WatchedItem, utcnow
from app.services.entity_resolution import resolve_or_create_software
from app.services.normalization import normalize_name, stable_fingerprint

UA = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0",
    "Accept-Language": "zh-CN,zh;q=0.9",
}
MIN_REAL_PAGE = 12000


def parse_search(html: str) -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    for m in re.finditer(r'<li sid="(\d+)"[^>]*>', html):
        sid = m.group(1)
        name_m = re.search(r'alt="([^"]+)"', html[m.end():m.end() + 2000])
        items.append((sid, name_m.group(1) if name_m else ""))
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for it in items:
        if it[0] not in seen:
            seen.add(it[0])
            out.append(it)
    return out


async def is_real_page(c: httpx.AsyncClient, sid: str) -> bool:
    url = f"https://baoku.360.cn/soft/show/appid/{sid}"
    try:
        r = await c.get(url)
        return len(r.text) >= MIN_REAL_PAGE and "版本" in r.text
    except Exception:
        return False


async def fetch_bapi_info(c: httpx.AsyncClient, sid: str) -> dict | None:
    try:
        r = await c.get("https://bapi.safe.360.cn/soft/info", params={"softid": sid})
        info = ((r.json() or {}).get("data") or {}).get("info") or {}
        if not info.get("softname"):
            return None
        return {
            "sid": sid,
            "name": str(info.get("softname"))[:500],
            "version": str(info.get("version") or "")[:200],
            "desc": str(info.get("desc") or "")[:4000],
            "logo": str(info.get("logo") or ""),
        }
    except Exception:
        return None


async def main() -> None:
    # 候选: qihoo360 且 (never checked 或 >24h) 的活跃 watch
    cutoff = utcnow()
    try:
        from datetime import timedelta
        cutoff = utcnow() - timedelta(hours=24)
    except Exception:
        pass
    async with SessionLocal() as session:
        stale = (
            await session.execute(
                select(WatchedItem, StoreListing)
                .join(StoreListing, StoreListing.id == WatchedItem.listing_id)
                .where(
                    WatchedItem.is_active.is_(True),
                    WatchedItem.source == "qihoo360",
                    (WatchedItem.last_checked_at.is_(None)) | (WatchedItem.last_checked_at < cutoff),
                )
            )
        ).all()
    print(f"待修复 stale watch 条目(qihoo360 ≥24h 未核验): {len(stale)}")

    fixed = skipped = 0
    async with httpx.AsyncClient(headers=UA, timeout=20, follow_redirects=True) as c:
        async with SessionLocal() as session:
            for watcher, listing in stale:
                name = watcher.name
                try:
                    r = await c.get("https://baoku.360.cn/search", params={"kw": name})
                    hits = parse_search(r.text)
                except Exception:
                    hits = []
                target = None
                for sid, sid_name in hits:
                    if await is_real_page(c, sid):
                        target = sid
                        break
                if target is None:
                    skipped += 1
                    continue

                existing = await session.scalar(
                    select(StoreListing).where(
                        StoreListing.source == "qihoo360",
                        StoreListing.store_item_id == target,
                    )
                )
                if existing is None:
                    info = await fetch_bapi_info(c, target)
                    if not info:
                        skipped += 1
                        continue
                    software = await resolve_or_create_software(session, name=info["name"], publisher=None)
                    existing = StoreListing(
                        source="qihoo360", store_item_id=target, name=info["name"],
                        normalized_name=normalize_name(info["name"]),
                        software_id=software.id,
                        version_claimed=info["version"] or None,
                        description=info["desc"] or None,
                        icon_url=info["logo"] or None,
                        detail_url=f"https://baoku.360.cn/soft/show/appid/{target}",
                        content_fingerprint=stable_fingerprint({
                            "name": info["name"], "publisher": None,
                            "version": info["version"] or None,
                            "description": info["desc"] or None,
                        }),
                        first_seen_at=utcnow(), last_seen_at=utcnow(),
                        raw_metadata={"sid_fix": True, "from_stale": watcher.store_item_id},
                    )
                    session.add(existing)
                    await session.flush()
                    print(f"[新建 listing] {target} {info['name']}")

                dup = await session.scalar(
                    select(WatchedItem).where(
                        WatchedItem.source == "qihoo360",
                        WatchedItem.store_item_id == target,
                    )
                )
                if dup is None:
                    session.add(WatchedItem(
                        source="qihoo360", store_item_id=target, name=name, listing_id=existing.id,
                    ))
                else:
                    dup.is_active = True
                    dup.name = name
                    dup.listing_id = existing.id
                watcher.is_active = False
                try:
                    await session.commit()
                    fixed += 1
                    print(f"OK {name}: {watcher.store_item_id} -> {target}")
                except Exception as e:
                    await session.rollback()
                    skipped += 1
                    print(f"SKIP {name}: {str(e)[:60]}")
                await asyncio.sleep(0.15)
        print(f"\n完成: 修复={fixed} 跳过={skipped}")


asyncio.run(main())
