"""Export backfill review tables for manual checking.

- data/backfill_tencent_review_updated.csv     : rows restored (old -> new)
- data/backfill_tencent_review_unresolved.csv  : rows NOT restored (check manually)

UTF-8 with BOM so Excel opens it without mojibake.
"""
import csv
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

BACKUP_DIR = ROOT / "data" / "backups"
DB = ROOT / "data" / "radar.db"
OUT_UPDATED = ROOT / "data" / "backfill_tencent_review_updated.csv"
OUT_UNRESOLVED = ROOT / "data" / "backfill_tencent_review_unresolved.csv"


def load_backup_rows() -> dict[str, dict]:
    """sid -> {old_version, new_version} from all backfill JSONL files."""
    rows: dict[str, dict] = {}
    for f in sorted(BACKUP_DIR.glob("backfill_tencent_versions_*.jsonl")):
        for line in f.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            sid = str(row.get("sid", ""))
            # later runs win; old->new pairs are identical anyway
            rows[sid] = {"old": row.get("old_version"), "new": row.get("new_version")}
    return rows


def main() -> None:
    backup = load_backup_rows()
    con = sqlite3.connect(str(DB), timeout=30)
    rows = con.execute(
        "SELECT store_item_id, name, version_claimed, detail_url, first_seen_at, last_seen_at "
        "FROM store_listings WHERE source='tencent' ORDER BY last_seen_at DESC"
    ).fetchall()
    con.close()

    updated_rows = []
    unresolved_rows = []
    already_full = 0
    for sid, name, version, url, first_seen, last_seen in rows:
        if sid in backup:
            updated_rows.append(
                {
                    "sid": sid,
                    "名称": name,
                    "旧版本(回填前)": backup[sid]["old"],
                    "新版本(回填后)": backup[sid]["new"],
                    "详情页": url or "",
                    "首次发现": first_seen,
                }
            )
            continue
        seg = version.count(".") + 1 if version else 0
        if seg >= 3:
            already_full += 1  # was already a full version before backfill; nothing to check
            continue
        unresolved_rows.append(
            {
                "sid": sid,
                "名称": name,
                "当前版本": version or "(无版本)",
                "段数": seg if version else 0,
                "详情页": url or "",
                "未恢复原因": (
                    "库中无版本" if not version
                    else "详情页无更完整版本(需人工核对)"
                ),
                "首次发现": first_seen,
            }
        )

    def write(path: Path, fieldnames: list[str], data: list[dict]) -> None:
        with open(path, "w", newline="", encoding="utf-8-sig") as fh:
            writer = csv.DictWriter(fh, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(data)
        print(f"{path.name}: {len(data)} 行")

    write(OUT_UPDATED, ["sid", "名称", "旧版本(回填前)", "新版本(回填后)", "详情页", "首次发现"], updated_rows)
    write(OUT_UNRESOLVED, ["sid", "名称", "当前版本", "段数", "详情页", "未恢复原因", "首次发现"], unresolved_rows)
    print(f"本来就完整(3+段, 无需核查): {already_full}")
    print("导出完成 (utf-8-sig, Excel 直接打开不乱码)")


if __name__ == "__main__":
    main()