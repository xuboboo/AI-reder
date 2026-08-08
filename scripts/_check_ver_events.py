import sys

sys.path.insert(0, ".")

import sqlite3

from app.algorithms.versions import version_is_newer

con = sqlite3.connect("data/radar.db")
rows = con.execute(
    """SELECT e.old_version, e.new_version, e.created_at, s.name
       FROM discovery_events e JOIN store_listings s ON e.listing_id = s.id
       WHERE e.event_type = 'STORE_VERSION_CHANGED'"""
).fetchall()

false_positives = []
for old, new, created, name in rows:
    if new and old and not version_is_newer(new, old):
        false_positives.append((old, new, name))

print("total STORE_VERSION_CHANGED:", len(rows))
print("would-be false positives under fixed comparator:", len(false_positives))
for old, new, name in false_positives[:12]:
    print(f"  {name}: {old} -> {new}")
con.close()