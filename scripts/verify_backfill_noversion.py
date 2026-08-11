"""Inspect the no_version rows: what do their detail pages actually contain?"""
import asyncio
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import httpx

from app.collectors.base import CollectedItem
from app.collectors.tencent import TencentCollector

N = 5


async def main() -> None:
    con = sqlite3.connect(str(ROOT / "data" / "radar.db"), timeout=30)
    rows = con.execute(
        "SELECT store_item_id, name, version_claimed, detail_url, first_seen_at FROM store_listings "
        "WHERE source='tencent' AND detail_url IS NOT NULL AND detail_url != '' "
        "AND version_claimed IS NOT NULL AND version_claimed != '' "
        "AND (length(version_claimed)-length(replace(version_claimed,'.',''))+1) <= 2 "
        "ORDER BY RANDOM() LIMIT ?",
        (N,),
    ).fetchall()
    con.close()
    print(f"抽查 {len(rows)} 条仍为简写的条目:\n")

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
    try:
        for sid, name, db_ver, url, first_seen in rows:
            print(f"--- sid={sid} {name} 库中={db_ver} first_seen={first_seen} ---")
            try:
                resp = await client.get(url)
                print(f"  HTTP {resp.status_code}, 长度 {len(resp.text)}")
                if resp.status_code != 200 or len(resp.text) < 500:
                    print(f"  [异常页] {resp.text[:120]!r}")
                    continue
                # 检查页面里有没有版本字样
                text = resp.text
                for pat in ("版本", "version", "Version"):
                    idx = text.find(pat)
                    if idx >= 0:
                        print(f"  含'{pat}'片段: {re.sub(r'<[^>]+>', ' ', text[max(0,idx-60):idx+80]).strip()[:120]!r}")
                        break
                else:
                    print("  页面中未找到版本字样")
                base = CollectedItem(source="tencent", store_item_id=sid, name=name, version_claimed=db_ver)
                parsed = collector.parse_detail_page(resp.text, str(resp.url), base)
                print(f"  解析结果: version={parsed.version_claimed!r} publisher={parsed.publisher_claimed!r}")
                # 页面标题
                m = re.search(r"<title>(.*?)</title>", text, re.S)
                print(f"  页面标题: {m.group(1).strip()[:80] if m else 'N/A'}")
            except Exception as exc:
                print(f"  [ERROR] {exc}")
            print()
    finally:
        await client.aclose()


asyncio.run(main())