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
    for i in range(120):
        await asyncio.sleep(90)
        row = await conn.fetchrow(
            "SELECT id, status, fetched_count, changed_count, error_count, "
            "(EXTRACT(EPOCH FROM (coalesce(finished_at,now())-started_at))/60)::int AS run_min "
            "FROM crawl_runs WHERE source='tencent' ORDER BY started_at DESC LIMIT 1"
        )
        print(
            f"[{i}] {row['status']:10s} fetched={row['fetched_count']:6.0f} changed={row['changed_count']:5.0f} "
            f"err={row['error_count']:.0f} run_min={row['run_min']:3d}"
        )
        if row["status"] not in ("RUNNING",) and row["run_min"] > 10:
            dur = await conn.fetchval(
                "SELECT EXTRACT(EPOCH FROM (finished_at-started_at))/60 FROM crawl_runs "
                "WHERE source='tencent' ORDER BY started_at DESC LIMIT 1"
            )
            print("FINAL DURATION:", round(float(dur), 1), "min")
            break
    await conn.close()

asyncio.run(main())
