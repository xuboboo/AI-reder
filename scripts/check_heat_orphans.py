"""盘点 software_heat_snapshots 中 software_id 已无主的“史实”快照。

software_heat_snapshots.software_id 有意不建 FK（决策守卫见
tests/test_heat_fk_decision_v11.py）：热榜是史实时间序列，software_entities
的身份合并/清理不应级联清除快照；且生产 PG 存量孤儿行会让未来的
ADD CONSTRAINT 直接失败。本脚本只读统计这些无主快照的规模与分布
（按 workspace / status 细分），供评估清理或归档策略。

用法:
    .venv/Scripts/python.exe scripts/check_heat_orphans.py --db data/radar.db
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", required=True, help="SQLite 数据库文件路径（必填）")
    args = parser.parse_args()

    db_path = Path(args.db)
    if not db_path.is_file():
        print(f"错误：数据库文件不存在：{db_path}", file=sys.stderr)
        return 2

    # mode=ro：巡检脚本绝不写库。
    connection = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "software_heat_snapshots" not in tables:
            print("[跳过] software_heat_snapshots 表不存在")
            return 0

        # e.id IS NULL 且 s.workspace_id 非空列仍成立 ⇒ 是 LEFT JOIN 未命中
        # （无主软件），而不是快照本身的空值。
        total = connection.execute(
            "SELECT count(*) FROM software_heat_snapshots AS s "
            "LEFT JOIN software_entities AS e ON e.id = s.software_id "
            "WHERE e.id IS NULL"
        ).fetchone()[0]
        print(f"无主热榜快照合计：{total}")
        if total == 0:
            return 0

        if "software_entities" not in tables:
            print("[跳过] software_entities 表不存在，无法细分")
            return 0

        rows = connection.execute(
            "SELECT s.workspace_id, s.status, count(*) AS n "
            "FROM software_heat_snapshots AS s "
            "LEFT JOIN software_entities AS e ON e.id = s.software_id "
            "WHERE e.id IS NULL "
            "GROUP BY s.workspace_id, s.status "
            "ORDER BY n DESC"
        ).fetchall()
        print("workspace_id\tstatus\t数量")
        for workspace_id, status, count in rows:
            print(f"{workspace_id}\t{status}\t{count}")
        return 0
    finally:
        connection.close()


if __name__ == "__main__":
    raise SystemExit(main())
