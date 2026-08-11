"""One-shot status summary: crawl, detail-poll, short-version digestion, events.

Usage:
  .venv\\Scripts\\python scripts\\status_summary.py
"""
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
con = sqlite3.connect(str(ROOT / "data" / "radar.db"), timeout=30)
cur = con.cursor()

print(f"时间: {datetime.now().strftime('%H:%M:%S')} (本地)\n")

print("=== 1. 采集运行(最近3轮) ===")
for row in cur.execute(
    "SELECT source, status, fetched_count, changed_count, error_count, "
    "datetime(started_at,'localtime'), datetime(finished_at,'localtime') "
    "FROM crawl_runs ORDER BY started_at DESC LIMIT 4"
):
    print("  %-9s %-9s 抓取=%-6s 变化=%-6s 错误=%s  %s → %s" % (row[0], row[1], row[2] or 0, row[3] or 0, row[4] or 0, row[5] or "进行中", row[6] or "—"))

print()
print("=== 2. 详情页轮询进度 ===")
total = list(cur.execute(
    "SELECT count(*) FROM store_listings WHERE source='tencent' AND detail_url IS NOT NULL AND detail_url != ''"
))[0][0]
verified = list(cur.execute(
    "SELECT count(*) FROM store_listings WHERE detail_verified_at IS NOT NULL"
))[0][0]
print(f"  已轮询验证: {verified} / {total}  (每轮 1200 条, 全库约 30 小时轮转一遍)")

print()
print("=== 3. 腾讯源版本完整性 ===")
segs = {}
for (seg, n) in cur.execute(
    "SELECT (length(version_claimed)-length(replace(version_claimed,'.',''))+1) AS seg, count(*) "
    "FROM store_listings WHERE source='tencent' AND version_claimed IS NOT NULL AND version_claimed != '' "
    "GROUP BY seg"
):
    segs[seg] = n
short = sum(n for seg, n in segs.items() if seg <= 2)
full = sum(n for seg, n in segs.items() if seg >= 3)
print(f"  完整版(3+段): {full} | 简写(<=2段): {short}  ← 简写会随轮询逐步减少")

print()
print("=== 4. 近24小时事件 ===")
for row in cur.execute(
    "SELECT event_type, count(*) FROM discovery_events "
    "WHERE created_at >= datetime('now','-24 hours') GROUP BY event_type ORDER BY 2 DESC"
):
    print("  %-28s %s" % (row[0], row[1]))
print("  (版本更新事件 = 软件真升级; 信息变化 = 其他字段变动)")

print()
print("=== 5. 源健康 ===")
for row in cur.execute(
    "SELECT source, health_status, health_score, datetime(last_success_at,'localtime') FROM source_states"
):
    print("  %-9s %-9s 分数=%-5s 上次成功=%s" % (row[0], row[1], row[2], row[3]))

con.close()