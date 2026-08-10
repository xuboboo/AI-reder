"""雷达状态探测：供 radar-console.ps1 调用，输出纯文本状态。"""

import datetime
import sqlite3
import sys
from pathlib import Path

# 与 PowerShell 控制台的 UTF-8 输出对齐，避免中文乱码
sys.stdout.reconfigure(encoding="utf-8")

DB = Path(__file__).resolve().parent.parent / "data" / "radar.db"
SOURCE_NAMES = {"tencent": "腾讯软件中心", "qihoo360": "360软件开放平台"}


def _parse(ts: str) -> datetime.datetime | None:
    try:
        t = datetime.datetime.fromisoformat(ts)
        return t if t.tzinfo else t.replace(tzinfo=datetime.timezone.utc)
    except Exception:
        return None


def _since(ts: str) -> str:
    t = _parse(ts)
    if not t:
        return "?"
    mins = int((datetime.datetime.now(datetime.timezone.utc) - t).total_seconds() // 60)
    return f"{mins}分钟前" if mins < 60 else f"{mins // 60}小时前"


def main() -> None:
    con = sqlite3.connect(DB, timeout=10)
    now = datetime.datetime.now(datetime.timezone.utc)

    print("== 采集状态 ==")
    # 每个来源只显示最新一条记录
    rows = con.execute(
        "select source,status,started_at,fetched_count,new_count,changed_count "
        "from crawl_runs where rowid in (select max(rowid) from crawl_runs group by source) "
        "order by started_at desc"
    ).fetchall()
    if not rows:
        print("（尚无采集记录）")
    for src, status, started, fetched, newc, chgc in rows:
        print(
            f"{SOURCE_NAMES.get(src, src)} | {status} | 开始 {_since(started)} "
            f"| 抓取 {fetched} | 新增 {newc} | 变化 {chgc}"
        )

    print("== 服务心跳 ==")
    rows = con.execute(
        "select service_name, count(*), max(last_seen_at) from service_heartbeats group by service_name"
    ).fetchall()
    alive = stale = 0
    for _name, _cnt, last in rows:
        t = _parse(last) if last else None
        if t and (now - t).total_seconds() <= 60:
            alive += 1
        else:
            stale += 1
    print(f"{alive} 个服务健康 / {stale} 个过期（共 {len(rows)} 类服务）")

    print("== 最近完成 ==")
    row = con.execute(
        "select max(started_at) from crawl_runs where status in ('SUCCEEDED','FAILED')"
    ).fetchone()
    if row and row[0]:
        print(f"最近一轮采集完成于 {_since(row[0])}")
    else:
        print("尚无完成的采集")


if __name__ == "__main__":
    main()