"""盘点 dev SQLite 库里的孤儿行（子表引用了不存在的父行）。

SQLite 的 PRAGMA foreign_keys 默认 OFF，app.db 现已在连接时开启
（见 app/db.py `_sqlite_pragmas`）；开启前积累的孤儿行不会因为开启而被
清理，反而可能在后续 UPDATE/DELETE 时触发新的约束错误。本脚本默认只读
报告；--fix 仅把 nullable 子列的悬挂值置 NULL（与生产 PG 的 ondelete=
SET NULL 语义对齐），绝不删除行。

用法:
    .venv/Scripts/python.exe scripts/check_sqlite_orphans.py --db data/radar.db
    .venv/Scripts/python.exe scripts/check_sqlite_orphans.py --db data/radar.db --fix
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

# (child_table, child_column, parent_table, parent_column) —— 与 app/models.py
# 里的声明式 FK 一一对应；全部子列可空，--fix 的置 NULL 才有落点。
# 注意：这里刻意不含 software_heat_snapshots.software_id——它有意不建 FK，
# 属于决策而非缺陷（见 tests/test_heat_fk_decision_v11.py）。
ORPHAN_PAIRS: list[tuple[str, str, str, str]] = [
    ("monitoring_checks", "task_id", "task_records", "id"),
    ("artifact_verifications", "task_id", "task_records", "id"),
    ("notification_outbox", "event_id", "discovery_events", "id"),
    ("notification_outbox", "channel_id", "notification_channels", "id"),
    ("store_listings", "software_id", "software_entities", "id"),
    ("watched_items", "listing_id", "store_listings", "id"),
]


def _connect_readonly(db_path: Path) -> sqlite3.Connection:
    # mode=ro：报表路径绝不写库；同时避免 sqlite3 把不存在的路径静默建成
    # 空库、然后报告“0 孤儿”误导巡检结论。
    return sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)


def _existing_tables(connection: sqlite3.Connection) -> set[str]:
    rows = connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {row[0] for row in rows}


def _count_orphans(connection: sqlite3.Connection, child_table: str, child_column: str, parent_table: str, parent_column: str) -> int:
    sql = (
        f"SELECT count(*) FROM {child_table} AS c "
        f"LEFT JOIN {parent_table} AS p ON p.{parent_column} = c.{child_column} "
        f"WHERE c.{child_column} IS NOT NULL AND p.{parent_column} IS NULL"
    )
    return int(connection.execute(sql).fetchone()[0])


def _fix_orphans(connection: sqlite3.Connection, child_table: str, child_column: str, parent_table: str, parent_column: str) -> int:
    # NOT EXISTS 而非 NOT IN：语义对 NULL 稳健，且大表上走同样的反连接路径。
    sql = (
        f"UPDATE {child_table} SET {child_column} = NULL "
        f"WHERE {child_column} IS NOT NULL AND NOT EXISTS ("
        f"SELECT 1 FROM {parent_table} WHERE {parent_column} = {child_table}.{child_column})"
    )
    cursor = connection.execute(sql)
    return cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", required=True, help="SQLite 数据库文件路径（必填）")
    parser.add_argument("--fix", action="store_true", help="把 nullable 子列的悬挂值置 NULL（默认只报告）")
    args = parser.parse_args()

    db_path = Path(args.db)
    if not db_path.is_file():
        print(f"错误：数据库文件不存在：{db_path}", file=sys.stderr)
        return 2

    if args.fix:
        connection = sqlite3.connect(str(db_path))
    else:
        connection = _connect_readonly(db_path)
    try:
        tables = _existing_tables(connection)
        total = 0
        for child_table, child_column, parent_table, parent_column in ORPHAN_PAIRS:
            if child_table not in tables or parent_table not in tables:
                print(f"[跳过] {child_table}.{child_column} -> {parent_table}.{parent_column}（表不存在）")
                continue
            orphans = _count_orphans(connection, child_table, child_column, parent_table, parent_column)
            total += orphans
            label = f"{child_table}.{child_column} -> {parent_table}.{parent_column}"
            if orphans == 0:
                print(f"[OK] {label}: 0")
                continue
            if not args.fix:
                print(f"[孤儿] {label}: {orphans}")
                continue
            fixed = _fix_orphans(connection, child_table, child_column, parent_table, parent_column)
            connection.commit()
            remaining = _count_orphans(connection, child_table, child_column, parent_table, parent_column)
            print(f"[修复] {label}: 置 NULL {fixed} 行，剩余孤儿 {remaining}")
        print(f"合计孤儿引用：{total}" + ("（已修复）" if args.fix else ""))
        return 0
    finally:
        connection.close()


if __name__ == "__main__":
    raise SystemExit(main())
