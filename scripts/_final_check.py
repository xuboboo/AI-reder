"""Final verification after the in-flight collection completes."""
import sqlite3

DB = "data/radar.db"
RESTART_UTC = "2026-08-08 13:00:00"

con = sqlite3.connect(DB)
rows = con.execute(
    """SELECT source, status, fetched_count, new_count, changed_count, error_count, started_at
       FROM crawl_runs WHERE started_at > ? ORDER BY started_at""",
    (RESTART_UTC,),
).fetchall()
print("== crawl runs ==")
for r in rows:
    print(f"  {r[6][:19]} {r[0]:9} {r[1]:9} fetched={r[2]} new={r[3]} changed={r[4]} err={r[5]}")

print("\n== events since restart ==")
for r in con.execute(
    """SELECT event_type, COUNT(*) FROM discovery_events
       WHERE created_at > ? GROUP BY event_type""",
    (RESTART_UTC,),
).fetchall():
    print(f"  {r[0]}: {r[1]}")

ver_meta = con.execute(
    """SELECT COUNT(*) FROM discovery_events
       WHERE event_type='STORE_METADATA_CHANGED' AND created_at > ?
         AND changed_fields LIKE '%version_claimed%'""",
    (RESTART_UTC,),
).fetchone()[0]
print("metadata events carrying version changes:", ver_meta)

print("\n== still only 13 real version events? ==")
print("  STORE_VERSION_CHANGED total:", con.execute(
    "SELECT COUNT(*) FROM discovery_events WHERE event_type='STORE_VERSION_CHANGED'"
).fetchone()[0])
con.close()