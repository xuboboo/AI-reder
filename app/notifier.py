from __future__ import annotations

import asyncio
import logging

from app.services.notifications import notification_worker_loop


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    asyncio.run(notification_worker_loop())
