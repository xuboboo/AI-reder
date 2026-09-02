"""雷达状态探测：供 radar-console.ps1 调用，输出纯文本状态。

数据源为 PostgreSQL（主库）。SQLite data/radar.db 是旧版残留，仅含历史
快照（如已移除的 huawei 源），直接读取会向控制台展示陈旧状态。
"""
import datetime as _dt
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# 与 PowerShell 控制台的 UTF-8 输出对齐，避免中文乱码
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

SOURCE_NAMES = {"tencent": "腾讯软件中心", "qihoo360": "360软件开放平台"}


def _load_env_dsn() -> str | None:
    """.env 中的 DATABASE_URL（PostgreSQL）。缺省时回退本地状态库。"""
    env_path = ROOT / ".env"
    if not env_path.exists():
        return None
    for line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if line.startswith("DATABASE_URL="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return None


def _dsn_ok(dsn: str) -> bool:
    return ":" in dsn and "//" in dsn


def _fmt(dt) -> str:
    return dt.strftime("%Y-%m-%d %H:%M") if dt else "—"


def _since(ts) -> str:
    if not ts:
        return "?"
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=_dt.timezone.utc)
    mins = int((_dt.datetime.now(_dt.timezone.utc) - ts).total_seconds() // 60)
    if mins < 0:
        mins = 0
    return f"{mins}分钟前" if mins < 60 else f"{mins // 60}小时前"


def _pg_report(rows) -> str:
    """PostgreSQL 采集状态文本。"""
    src_rows = rows["runs"]
    hb_rows = rows["heartbeats"]
    print("-- 采集运行（最近 3 轮，本地时间） --")
    for r in src_rows[:3]:
        print(f"  {SOURCE_NAMES.get(r['source'], r['source'])} | {r['status']} | 开始 {_since(r['started_at'])}"
              f" | 抓取 {r['fetched_count']} | 新增 {r['new_count']} | 变化 {r['changed_count']}"
              f" | 结束 {_fmt(r['finished_at'])}")
    print("")
    print("-- 服务心跳（PG，30 秒窗口） --")
    alive = sum(1 for r in hb_rows if r["age_seconds"] <= 30)
    total = len(hb_rows)
    print(f"  {alive} 个服务心跳新鲜 / 总计 {total}")


def _sqlite_report_sqlite_row(con) -> None:
    rows = con.execute(
        "select source,status,started_at,fetched_count,new_count,changed_count "
        "from crawl_runs where rowid in (select max(rowid) from crawl_runs group by source) "
        "order by started_at desc"
    ).fetchall()
    if not rows:
        print("（本地状态库无数据）")
        return
    for src, status, started, fetched, newc, chgc in rows:
        print(f"  {SOURCE_NAMES.get(src, src)} | {status} | 开始 {_since(started)} "
              f"| 抓取 {fetched} | 新增 {newc} | 变化 {chgc}")
    print("  （注意：以上为本地 radar.db 残留快照，已不代表线上真实状态）")


def main() -> None:
    dsn = _load_env_dsn()
    if dsn and _dsn_ok(dsn):
        import asyncio
        import asyncpg

        dsn_pg = dsn.replace("postgresql+asyncpg://", "postgresql://", 1)
        try:

            async def query() -> tuple[list[dict], list[dict]]:
                con = await asyncpg.connect(dsn_pg)
                try:
                    runs = await con.fetch(
                        "select source,status,started_at,finished_at,fetched_count,new_count,changed_count "
                        "from crawl_runs order by started_at desc limit 6"
                    )
                    hb = await con.fetch(
                        "select service_name,lane,last_seen_at, (extract(epoch from now() - last_seen_at))::float as age_seconds "
                        "from service_heartbeats where last_seen_at >= now() - interval '2 minutes'"
                    )
                    return [dict(r) for r in runs], [dict(r) for r in hb]
                finally:
                    await con.close()

            runs, hb = asyncio.run(query())
            _pg_report({"runs": runs, "heartbeats": hb})
            return
        except Exception as exc:
            print(f"（连接主库失败：{type(exc).__name__}；回退本地状态库）")

    con = sqlite3.connect(ROOT / "data" / "radar.db", timeout=10)
    try:
        _sqlite_report_sqlite_row(con)
    finally:
        con.close()


if __name__ == "__main__":
    main()
