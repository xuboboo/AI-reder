"""Rigorous verification: did collection actually run after the fix, and did the
online oscillation guard see real input?"""
import json
import sqlite3

from app.algorithms.versions import clean_version

DB = "data/radar.db"
RESTART_UTC = "2026-08-08 13:00:00"

con = sqlite3.connect(DB)

print("== A. crawl runs since last restart ==")
rows = con.execute(
    """SELECT source, status, fetched_count, new_count, changed_count, metadata_json, started_at, finished_at
       FROM crawl_runs WHERE started_at > ? ORDER BY started_at""",
    (RESTART_UTC,),
).fetchall()
if not rows:
    print("  NONE — collection has NOT run since restart (fix unproven at runtime)")
for r in rows:
    meta = json.loads(r[5]) if r[5] else {}
    print(f"  {r[6][:19]} {r[0]:9} {r[1]:9} fetched={r[2]} new={r[3]} changed={r[4]} excluded={meta.get('excluded_count')}")

print("\n== B. events created since restart ==")
rows = con.execute(
    """SELECT event_type, COUNT(*) FROM discovery_events
       WHERE created_at > ? GROUP BY event_type""",
    (RESTART_UTC,),
).fetchall()
print("  ", rows if rows else "none")

print("\n== C. the 13 kept version events vs current listing version ==")
rows = con.execute(
    """SELECT e.old_version, e.new_version, s.version_claimed, s.name, s.source, e.created_at
       FROM discovery_events e LEFT JOIN store_listings s ON e.listing_id=s.id
       WHERE e.event_type='STORE_VERSION_CHANGED' ORDER BY e.created_at"""
).fetchall()
for old, new, cur, name, source, ts in rows:
    match = "SAME" if new == cur else f"DIFF(current={cur})"
    print(f"  {ts[:19]} {old} -> {new} | now: {match} | {source} {name}")

print("\n== D. notifications sent for bogus version updates (historical impact) ==")
n = con.execute(
    """SELECT COUNT(*) FROM notification_outbox o
       JOIN discovery_events e ON o.event_id = e.id
       WHERE e.event_type IN ('STORE_VERSION_CHANGED')"""
).fetchone()[0]
print(f"  notification rows referencing STORE_VERSION_CHANGED events: {n}")

print("\n== E. any version event where new < old numerically (hidden downgrades) ==")
bad = 0
for old, new in con.execute(
    "SELECT old_version, new_version FROM discovery_events WHERE event_type='STORE_VERSION_CHANGED'"
).fetchall():
    try:
        from packaging.version import Version
        if old and new and Version(new) < Version(old):
            bad += 1
            print(f"  !! downgrade-flagged: {old} -> {new}")
    except Exception:
        pass
print(f"  flagged: {bad}")

con.close()