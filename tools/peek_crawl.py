import asyncio, asyncpg, re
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
    print("== crawl_runs 最近8 ==")
    rows = await conn.fetch(
        "SELECT to_char(started_at,'HH24:MI:SS') st, status, fetched_count, changed_count, "
        "left(message,60) msg FROM crawl_runs WHERE source='tencent' "
        "ORDER BY started_at DESC LIMIT 8"
    )
    for r in rows:
        print(" ", dict(r))
    print("== source_states tencent 租约 ==")
    row = await conn.fetchrow(
        "SELECT lease_owner, lease_expires_at, last_success_at, health_status, current_rpm_limit "
        "FROM source_states WHERE source='tencent'"
    )
    print(" ", dict(row))
    print("== 采集进程状态 ==")
    await conn.close()

asyncio.run(main())
