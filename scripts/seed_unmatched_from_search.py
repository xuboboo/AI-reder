"""Seed unmatched watch names from the 360 baoku SSR search page.

`baoku.360.cn/search?kw=<name>` is a server-rendered search returning real
results (unlike bapi `soft/search` which only serves a static recommend list).
This tool walks the latest unmatched report, searches each name, extracts the
first sid and its bapi info, then inserts a qihoo360 StoreListing (if missing)
and links/re-activates a WatchedItem.

Usage: python scripts/seed_unmatched_from_search.py
"""
import re
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, ".")

import httpx

from sqlalchemy import select

from app.db import SessionLocal
from app.models import StoreListing, WatchedItem, utcnow
from app.services.entity_resolution import resolve_or_create_software
from app.services.normalization import normalize_name, stable_fingerprint

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0",
      "Accept-Language": "zh-CN,zh;q=0.9"}


def parse_search(html: str) -> list[tuple[str, str, str]]:
    items = []
    for m in re.finditer(r'<li sid="(\d+)"[^>]*>', html):
        sid = m.group(1)
        name_m = re.search(r'alt="([^"]+)"', html[m.end():m.end() + 2000])
        name = name_m.group(1) if name_m else ""
        dl_m = re.search(r'safe_url="([^"]+)"', html[m.end():m.end() + 3000])
        dl = dl_m.group(1) if dl_m else ""
        items.append((sid, name, dl))
    seen = set()
    out = []
    for it in items:
        if it[0] not in seen:
            seen.add(it[0])
            out.append(it)
    return out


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
            "os": str(info.get("soft_os") or ""),
            "download": str(info.get("safe_download") or info.get("soft_download") or ""),
        }
    except Exception:
        return None


async def main():
    report = sorted(Path(r"C:\Users\YDSD\Desktop").glob("watch-import报告_*.txt"))[-1]
    text = report.read_text(encoding="utf-8-sig")
    seg = text.split("【未匹配名单】")[-1]
    unmatched = [m.group(1) for m in re.finditer(r"\s*(.+?)\s*<-\s", seg)]
    print(f"待搜索: {len(unmatched)} 个未匹配")

    found = []
    async with httpx.AsyncClient(headers=UA, timeout=20, follow_redirects=True) as c:
        for name in unmatched:
            try:
                r = await c.get("https://baoku.360.cn/search", params={"kw": name})
                items = parse_search(r.text)
                if items:
                    found.append((name, items[0]))
                    await asyncio.sleep(0.12)
            except Exception as e:
                print(f"  ERR {name}: {str(e)[:40]}")
        print(f"\n搜索有结果: {len(found)}")

        added_l = added_w = 0
        async with SessionLocal() as session:
            for name, (sid, sname, dl) in found:
                info = await fetch_bapi_info(c, sid)
                if not info:
                    await asyncio.sleep(0.1)
                    continue
                existing = await session.scalar(
                    select(StoreListing).where(
                        StoreListing.source == "qihoo360",
                        StoreListing.store_item_id == sid,
                    )
                )
                now = utcnow()
                if existing is None:
                    software = await resolve_or_create_software(session, name=info["name"], publisher=None)
                    listing = StoreListing(
                        source="qihoo360", store_item_id=sid, name=info["name"],
                        normalized_name=normalize_name(info["name"]),
                        software_id=software.id, version_claimed=info["version"] or None,
                        description=info["desc"] or None, icon_url=info["logo"] or None,
                        os_claimed=info["os"] or None,
                        detail_url=f"https://baoku.360.cn/soft/show/appid/{sid}",
                        download_reference=dl or None,
                        content_fingerprint=stable_fingerprint({
                            "name": info["name"], "publisher": None,
                            "version": info["version"] or None, "description": info["desc"] or None,
                        }),
                        first_seen_at=now, last_seen_at=now,
                        raw_metadata={"search_seeded": True, "bapi": True},
                    )
                    session.add(listing)
                    await session.flush()
                    added_l += 1
                    print(f"[listing] {sid} {info['name']} ({info['version']})")
                watch = await session.scalar(
                    select(WatchedItem).where(
                        WatchedItem.source == "qihoo360", WatchedItem.store_item_id == sid
                    )
                )
                if watch is None:
                    session.add(WatchedItem(
                        source="qihoo360", store_item_id=sid, name=info["name"],
                        listing_id=(existing or listing).id,
                    ))
                    added_w += 1
                elif watch.is_active is False:
                    watch.is_active = True
                    added_w += 1
                if watch is not None:
                    watch.listing_id = (existing or listing).id
                await session.commit()
                await asyncio.sleep(0.1)
        print(f"\n完成: 新增 listings={added_l}, watch={added_w}")


asyncio.run(main())
