"""Dig into the qihoo360 FAILED run and the 2419 metadata events."""
import json
import sqlite3

DB = "data/radar.db"
RESTART_UTC = "2026-08-08 13:00:00"

con = sqlite3.connect(DB)

print("== 1. crawl_runs detail after restart ==")
rows = con.execute(
    """SELECT id, source, status, message, error_count, metadata_json, started_at, finished_at
       FROM crawl_runs WHERE started_at > ? ORDER BY started_at""",
    (RESTART_UTC,),
).fetchall()
for rid, src, status, msg, err, meta, start, fin in rows:
    m = json.loads(meta) if meta else {}
    print(f"  {start[:19]} {src:9} {status:9} err={err} msg={msg!r}")
    if m.get("lease_owner"):
        print(f"     lease={m.get('lease_owner')} health={m.get('health_status')}")

print("\n== 2. metadata events after restart: how many carry version_claimed changes? ==")
n_ver = con.execute(
    """SELECT COUNT(*) FROM discovery_events
       WHERE event_type='STORE_METADATA_CHANGED' AND created_at > ?
         AND changed_fields LIKE '%version_claimed%'""",
    (RESTART_UTC,),
).fetchone()[0]
n_all = con.execute(
    """SELECT COUNT(*) FROM discovery_events WHERE event_type='STORE_METADATA_CHANGED' AND created_at > ?""",
    (RESTART_UTC,),
).fetchone()[0]
print(f"  version-carrying: {n_ver} / {n_all}")

print("\n== 3. samples of version-carrying metadata events (intercepted oscillation?) ==")
rows = con.execute(
    """SELECT e.old_version, e.new_version, s.name, s.source, e.created_at
       FROM discovery_events e LEFT JOIN store_listings s ON e.listing_id=s.id
       WHERE e.event_type='STORE_METADATA_CHANGED' AND e.created_at > ?
         AND e.changed_fields LIKE '%version_claimed%'
       ORDER BY e.created_at DESC LIMIT 15""",
    (RESTART_UTC,),
).fetchall()
for old, new, name, src, ts in rows:
    print(f"  {ts[:19]} {src} {(name or '')[:16]} {old} -> {new}")

print("\n== 4. what else changed in those 2419 metadata events (field histogram) ==")
from collections import Counter
hist = Counter()
for (cf,) in con.execute(
    """SELECT changed_fields FROM discovery_events
       WHERE event_type='STORE_METADATA_CHANGED' AND created_at > ?""",
    (RESTART_UTC,),
).fetchall():
    try:
        for f in json.loads(cf):
            hist[f] += 1
    except Exception:
        pass
for f, c in hist.most_common():
    print(f"  {f}: {c}")

con.close()