"""Direct tencent collector run with progress."""
import asyncio
import logging
from datetime import datetime, timezone
from sqlalchemy import func, select

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger()

from app.config import get_settings
from app.db import SessionLocal, init_db
from app.models import StoreListing
from app.services.collector_runner import run_collector
from app.services.source_health import ensure_source_state

async def count():
    async with SessionLocal() as s:
        t = await s.scalar(select(func.count()).select_from(StoreListing))
        tc = await s.scalar(select(func.count()).select_from(StoreListing).where(StoreListing.source == "tencent"))
        return t, tc

async def main():
    settings = get_settings()
    await init_db()

    async with SessionLocal() as s:
        st = await ensure_source_state(s, "tencent", settings)
        st.lease_owner = None
        st.lease_expires_at = None
        st.cooldown_until = None
        st.health_score = 100.0
        logger.info("tencent state=%s", getattr(st.health_status, "value", st.health_status))

    before, before_tc = await count()
    logger.info("before: total=%d tencent=%d", before, before_tc)

    logger.info("Running tencent collector...")
    t1 = datetime.now(timezone.utc)
    r = await run_collector("tencent")
    elapsed = (datetime.now(timezone.utc) - t1).total_seconds()
    logger.info("tencent result: status=%s fetched=%d new=%d changed=%d elapsed=%.0fs",
        getattr(r.status, "value", r.status), r.fetched_count, r.new_count, r.changed_count, elapsed)

    after, after_tc = await count()
    logger.info("after: total=%d tencent=%d (+%d)", after, after_tc, after_tc - before_tc)

if __name__ == "__main__":
    asyncio.run(main())