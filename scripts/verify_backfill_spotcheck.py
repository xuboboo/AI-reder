"""Spot check for specific apps (WeChat / Baidu Netdisk)."""
import asyncio
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import httpx

from app.algorithms.versions import clean_version
from app.collectors.base import CollectedItem
from app.collectors.tencent import TencentCollector

NAMES = ["微信", "百度网盘"]


async def main() -> None:
    con = sqlite3.connect(str(ROOT / "data" / "radar.db"), timeout=30)
    rows = []
    for name in NAMES:
        rows += con.execute(
            "SELECT id, store_item_id, name, version_claimed, detail_url FROM store_listings "
            "WHERE source='tencent' AND name = ? LIMIT 2",
            (name,),
        ).fetchall()
    con.close()
    if not rows:
        print("未找到精确名称匹配，尝试模糊:")
        con = sqlite3.connect(str(ROOT / "data" / "radar.db"), timeout=30)
        for name in NAMES:
            rows += con.execute(
                "SELECT id, store_item_id, name, version_claimed, detail_url FROM store_listings "
                "WHERE source='tencent' AND name LIKE ? LIMIT 2",
                (f"%{name}%",),
            ).fetchall()
        con.close()

    collector = TencentCollector()
    client = httpx.AsyncClient(
        follow_redirects=True,
        timeout=30,
        headers={
            "User-Agent": collector.settings.user_agent,
            "From": collector.settings.contact_email,
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
        },
    )
    seen = set()
    try:
        for listing_id, sid, name, db_version, url in rows:
            if sid in seen:
                continue
            seen.add(sid)
            print(f"--- {name} sid={sid} ---")
            print(f"  库中版本: {db_version}")
            print(f"  详情页:   {url}")
            try:
                resp = await client.get(url)
                if resp.status_code != 200:
                    print(f"  [HTTP {resp.status_code}]")
                    continue
                base = CollectedItem(source="tencent", store_item_id=sid, name=name, version_claimed=db_version)
                parsed = collector.parse_detail_page(resp.text, str(resp.url), base)
                print(f"  详情页解析版本: {clean_version(parsed.version_claimed)}")
                print(f"  一致性: {'MATCH' if clean_version(parsed.version_claimed) == db_version else 'DIFF'}")
            except Exception as exc:
                print(f"  [ERROR] {exc}")
            print()
    finally:
        await client.aclose()


asyncio.run(main())