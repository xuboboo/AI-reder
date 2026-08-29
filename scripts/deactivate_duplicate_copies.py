"""Deactivate pure duplicate sid copies (same source+name+version).

Pure copies are rows sharing (source, name, version) with another row whose
store_item_id is kept. These are historical catalog dupes (multi-sid entries):
they re-render as duplicates only in raw exports, since the UI merges by
normalized name.

Usage:
  python scripts/deactivate_duplicate_copies.py           # dry-run report
  python scripts/deactivate_duplicate_copies.py --apply   # deactivate copies

NOTE: deactivation is NOT permanent by design. The collector upsert sets
is_active=True whenever the sid reappears in a store listing, so copies on
live store pages will re-activate on the next crawl. Main purpose is
triage/accounting, not a permanent purge.
"""

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import text  # noqa: E402

from app.db import engine  # noqa: E402

PARTITION_SQL = """
SELECT id FROM (
  SELECT id, ROW_NUMBER() OVER (
    PARTITION BY source, name, COALESCE(version_claimed, '')
    ORDER BY last_seen_at DESC, store_item_id
  ) AS rn
  FROM store_listings
) t WHERE rn > 1
"""


async def main(apply: bool) -> None:
    async with engine.begin() as conn:
        rows = (await conn.execute(text(PARTITION_SQL))).scalars().all()
        print(f"检测到重复副本: {len(rows)} 行")
        if not apply:
            print("dry-run: 未执行任何修改; 加 --apply 会将这些行 is_active=false")
            return
        await conn.execute(
            text("UPDATE store_listings SET is_active=FALSE WHERE id = ANY(:ids)"),
            {"ids": list(rows)},
        )
        print(f"已停用 {len(rows)} 行 (下次采集若 sid 仍在商店榜单会重新激活)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    asyncio.run(main(args.apply))
