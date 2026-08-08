from __future__ import annotations

import asyncio
import logging

from app.config import get_settings
from app.db import SessionLocal, init_db
from app.messaging import connect_nats, ensure_streams
from app.tasks import dispatch_once
from app.services.heartbeat import heartbeat_context

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger(__name__)


async def main() -> None:
    settings = get_settings()
    await init_db()
    nc = await connect_nats(settings, name="task-dispatcher")
    await ensure_streams(nc, settings)
    logger.info("task dispatcher started")
    try:
        async with heartbeat_context("task-dispatcher", lane="control"):
            while True:
                try:
                    async with SessionLocal() as session:
                        count = await dispatch_once(session, nc, settings)
                    if count:
                        logger.info("dispatched tasks=%s", count)
                except Exception:
                    logger.exception("dispatcher iteration failed")
                await asyncio.sleep(settings.dispatcher_poll_seconds)
    finally:
        await nc.drain()


if __name__ == "__main__":
    asyncio.run(main())
