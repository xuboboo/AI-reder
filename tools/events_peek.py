import asyncio, asyncpg, json, re
from pathlib import Path
from urllib.parse import unquote, urlparse

def _db_params():
    env = Path(__file__).resolve().parent.parent / ".env"
    m = re.search(r"^DATABASE_URL=(.+)$", env.read_text(encoding="utf-8"), re.M)
    if not m:
        raise SystemExit("DATABASE_URL not found in .env")
    url = urlparse(m.group(1).strip())
    return dict(
        user=unquote(url.username or ""), password=unquote(url.password or ""),
        database=url.path.lstrip("/"), host=url.hostname or "127.0.0.1", port=url.port or 5432,
    )

async def main():
    conn = await asyncpg.connect(**_db_params())
    print("== pending_version_bump 队列存量（按候选） ==")
    rows = await conn.fetch(
        "SELECT pending_version_bump->>'candidate' cand, count(*) "
        "FROM store_listings WHERE pending_version_bump IS NOT NULL AND is_active "
        "GROUP BY 1 ORDER BY 2 DESC LIMIT 5"
    )
    for r in rows:
        print(f"  {r['cand']:18s} {r['count']}")
    print("  total pending:", await conn.fetchval(
        "SELECT count(*) FROM store_listings WHERE pending_version_bump IS NOT NULL AND is_active"
    ))

    print("== 15:40 之后创建的 version 事件（确认应在此窗口） ==")
    rows = await conn.fetch(
        "SELECT to_char(d.created_at,'HH24:MI') t, s.source, left(s.name,18) nm, d.old_version, d.new_version "
        "FROM discovery_events d JOIN store_listings s ON s.id=d.listing_id "
        "WHERE d.event_type='STORE_VERSION_CHANGED' AND d.created_at >= '2026-09-02 15:30' "
        "ORDER BY d.created_at"
    )
    for r in rows:
        print(f"  {r['t']} {r['source']:8s} {str(r['nm']):22s} {r['old_version']} -> {r['new_version']}")
    print("  count:", len(rows))

    print("== 样例 pending（微信输入法 等） ==")
    rows = await conn.fetch(
        "SELECT name, store_item_id, version_claimed, pending_version_bump FROM store_listings "
        "WHERE pending_version_bump IS NOT NULL ORDER BY last_seen_at DESC LIMIT 5"
    )
    for r in rows:
        print(f"  {str(r['name'])[:20]:22s} sid={r['store_item_id']} current={r['version_claimed']} pending={json.dumps(r['pending_version_bump'], ensure_ascii=False)[:120]}")

    rows = await conn.fetch(
        "SELECT name, version_claimed, pending_version_bump FROM store_listings "
        "WHERE name LIKE '%微信输入法%' AND source='tencent'"
    )
    for r in rows:
        print(f"  [微信输入法] current={r['version_claimed']} pending={json.dumps(r['pending_version_bump'], ensure_ascii=False)[:160]}")
    await conn.close()

asyncio.run(main())
