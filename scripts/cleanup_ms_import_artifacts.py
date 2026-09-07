# One-off cleanup for artifacts left by the 2026-09-05 microsoft workbook import.
#
# 1. 52 store_listings rows carry detail_verified_at = 1970 epoch-zero stamps
#    (never really verified). NULL re-enters them into the normal rotation.
# 2. 737 pending_version_bump windows are import noise:
#      - 613 have no candidate and no first_seen_at: a dead state that can
#        neither expire (expiry keys on first_seen_at) nor confirm
#        (candidate never matches an observed version).
#      - 124 have candidate "2026.8.28.283" stamped within the 13-second
#        import burst; the workbook itself carries that value on 1832 rows,
#        so it is filler data, not a real per-app version.
#    Real windows observed by live polling (e.g. the 2026-09-07 07:30 batch)
#    do not match either predicate and are left untouched.
#
# Usage: .venv/Scripts/python.exe scripts/cleanup_ms_import_artifacts.py
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from sqlalchemy import text

from app.db import SessionLocal

EPOCH_CUTOFF = datetime(2000, 1, 1, tzinfo=timezone.utc)
FILLER_VERSION = "2026.8.28.283"
IMPORT_DAY = "2026-09-05"

FAKE_BUMP_SQL = text(
    """
    update store_listings
       set pending_version_bump = null
     where source = 'microsoft'
       and pending_version_bump is not null
       and (
             pending_version_bump->>'candidate' is null
          or (
               pending_version_bump->>'candidate' = :filler
           and pending_version_bump->>'first_seen_at' like :day || '%'
             )
           )
    """
)

EPOCH_SQL = text(
    """
    update store_listings
       set detail_verified_at = null
     where source = 'microsoft'
       and detail_verified_at < :cutoff
    """
)

# version_claimed still carrying the workbook filler (mostly XP ids that
# cannot be re-observed while the detail host is 403-blocked). NULL is safe:
# with old_version None the next real observation goes down the
# first-verification path (metadata event, no announcement), whereas keeping
# the filler would announce a fake "update" for every app whose true
# date-shaped version exceeds the filler date.
FILLER_VERSION_SQL = text(
    """
    update store_listings
       set version_claimed = null
     where source = 'microsoft'
       and version_claimed = :filler
    """
)

COUNT_PENDING = text(
    "select count(*) from store_listings where source='microsoft' and pending_version_bump is not null"
)
COUNT_EPOCH = text(
    "select count(*) from store_listings where source='microsoft' and detail_verified_at < :cutoff"
)


async def main() -> None:
    async with SessionLocal() as session:
        before_pending = (await session.execute(COUNT_PENDING)).scalar_one()
        before_epoch = (await session.execute(COUNT_EPOCH, {"cutoff": EPOCH_CUTOFF})).scalar_one()
        print(f"before: pending_bumps={before_pending}  epoch_verified={before_epoch}")

        fake = (await session.execute(FAKE_BUMP_SQL, {"filler": FILLER_VERSION, "day": IMPORT_DAY})).rowcount
        epoch = (await session.execute(EPOCH_SQL, {"cutoff": EPOCH_CUTOFF})).rowcount
        filler_versions = (
            await session.execute(FILLER_VERSION_SQL, {"filler": FILLER_VERSION})
        ).rowcount
        await session.commit()
        print(f"cleared: fake_pending_bumps={fake}  epoch_verified_rows={epoch}  filler_versions={filler_versions}")

        after_pending = (await session.execute(COUNT_PENDING)).scalar_one()
        after_epoch = (await session.execute(COUNT_EPOCH, {"cutoff": EPOCH_CUTOFF})).scalar_one()
        print(f"after:  pending_bumps={after_pending}  epoch_verified={after_epoch}")
        leftovers = (
            await session.execute(
                text(
                    "select coalesce(pending_version_bump->>'candidate','<NULL>'), count(*) "
                    "from store_listings where source='microsoft' and pending_version_bump is not null "
                    "group by 1 having count(*) > 1"
                )
            )
        ).all()
        print(f"remaining multi-row candidates (expect only real sightings): {leftovers}")


if __name__ == "__main__":
    asyncio.run(main())
