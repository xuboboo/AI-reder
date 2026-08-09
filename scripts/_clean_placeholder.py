"""Clean the 3 true-placeholder listings (verified 404 detail pages)."""
import io
import json
import sqlite3
from datetime import datetime, timezone
from uuid import uuid4

con = sqlite3.connect("data/radar.db")
con.row_factory = sqlite3.Row

rows = con.execute(
    "SELECT * FROM store_listings WHERE source='qihoo360' AND (detail_url IS NULL OR detail_url='') AND length(store_item_id) < 6"
).fetchall()
print("placeholders:", len(rows))
for r in rows:
    print(" ", dict(r)["store_item_id"], dict(r)["name"], dict(r)["version_claimed"])

with io.open("data/backups/placeholder_cleanup.json", "w", encoding="utf-8") as f:
    json.dump(
        {"exported_at": datetime.now().isoformat(), "listings": [dict(r) for r in rows]},
        f, ensure_ascii=False, indent=1, default=str,
    )

cur = con.cursor()
for r in rows:
    sid = dict(r)["store_item_id"]
    exists = cur.execute(
        "SELECT 1 FROM source_exclusions WHERE source='qihoo360' AND store_item_id=?", (sid,)
    ).fetchone()
    if not exists:
        cur.execute(
            "INSERT INTO source_exclusions (id, source, store_item_id, reason, created_at) VALUES (?,?,?,?,?)",
            (uuid4().hex, "qihoo360", sid, "verified 404 placeholder cleanup", datetime.now(timezone.utc).isoformat()),
        )
    cur.execute("DELETE FROM store_listings WHERE id=?", (dict(r)["id"],))
con.commit()

print("remaining placeholders:", con.execute(
    "SELECT COUNT(*) FROM store_listings WHERE source='qihoo360' AND (detail_url IS NULL OR detail_url='') AND length(store_item_id) < 6"
).fetchone()[0])
print("total listings:", con.execute("SELECT COUNT(*) FROM store_listings").fetchone()[0])
con.close()