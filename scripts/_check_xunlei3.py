import sqlite3

con = sqlite3.connect("data/radar.db")
con.row_factory = sqlite3.Row

print("== all 迅雷 store listings NOW ==")
for r in con.execute(
    """SELECT store_item_id, name, source, version_claimed, last_seen_at
       FROM store_listings WHERE name LIKE '%迅雷%' ORDER BY source, store_item_id"""
).fetchall():
    print(dict(r))

print("\n== 迅雷 in monitor library ==")
for r in con.execute(
    "SELECT id, name, current_version, normalized_version, status, source_type, last_checked_at, last_error FROM software_library_items WHERE name LIKE '%迅雷%'"
).fetchall():
    print(dict(r))

print("\n== 59515 version history (events) ==")
for r in con.execute(
    """SELECT e.event_type, e.old_version, e.new_version, e.created_at
       FROM discovery_events e JOIN store_listings s ON e.listing_id=s.id
       WHERE s.store_item_id='59515' AND s.source='tencent' ORDER BY e.created_at DESC LIMIT 6"""
).fetchall():
    print(dict(r))
con.close()