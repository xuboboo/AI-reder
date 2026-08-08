"""Reclassify false-positive version events (new version not newer than old)
from STORE_VERSION_CHANGED to STORE_METADATA_CHANGED. Reversible."""
import sys

sys.path.insert(0, ".")

import sqlite3

from app.algorithms.versions import version_is_newer

con = sqlite3.connect("data/radar.db")
rows = con.execute(
    "SELECT id, old_version, new_version FROM discovery_events WHERE event_type = 'STORE_VERSION_CHANGED'"
).fetchall()

false_ids = []
for eid, old, new in rows:
    if new and old and not version_is_newer(new, old):
        false_ids.append(eid)

print("reclassifying:", len(false_ids), "of", len(rows), "version events")
con.executemany(
    "UPDATE discovery_events SET event_type = 'STORE_METADATA_CHANGED' WHERE id = ?",
    [(eid,) for eid in false_ids],
)
con.commit()
print("remaining STORE_VERSION_CHANGED:", con.execute(
    "SELECT COUNT(*) FROM discovery_events WHERE event_type = 'STORE_VERSION_CHANGED'"
).fetchone()[0])
con.close()