"""Sample check: are the remaining 2-segment entries truly coarse-only on the
detail page (i.e. nothing was missed by the backfill)?"""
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

N = 8


async def main() -> None:
    con = sqlite3.connect(str(ROOT / "data" / "radar.db"), timeout=30)
    rows = con.execute(
        "SELECT store_item_id, name, version_claimed, detail_url FROM store_listings "
        "WHERE source='tencent' AND detail_url IS NOT NULL AND detail_url != '' "
        "AND version_claimed IS NOT NULL AND version_claimed != '' "
        "AND (length(version_claimed)-length(replace(version_claimed,'.',''))+1) <= 2 "
        "ORDER BY RANDOM() LIMIT ?",
        (N,),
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
    print(f"抽查 {N} 条仍为简写的条目, 看详情页是否有更完整版本:\n")
    try:
        for sid, name, db_ver, url in rows:
            try:
                resp = await client.get(url)
                base = CollectedItem(source="tencent", store_item_id=sid, name=name, version_claimed=db_ver)
                parsed = collector.parse_detail_page(resp.text, str(resp.url), base)
                page_ver = clean_version(parsed.version_claimed)
            except Exception as exc:
                page_ver = f"FETCH_FAIL: {exc}"
            status = "一致(源确实只有简写)" if page_ver == db_ver else f"详情页={page_ver} <- 可恢复但未恢复?!!"
            print(f"  sid={sid} {name[:22]:<22} 库={db_ver} 详情页={page_ver}  [{status}]")
    finally:
        await client.aclose()


asyncio.run(main())