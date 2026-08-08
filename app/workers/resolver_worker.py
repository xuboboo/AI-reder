from __future__ import annotations

import asyncio
import logging

from app.config import get_settings
from app.monitoring import process_monitor_task
from app.workers.runtime import run_subject_worker

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

if __name__ == "__main__":
    settings = get_settings()
    asyncio.run(
        run_subject_worker(
            "radar.task.monitor.default",
            "monitor-default-v1",
            process_monitor_task,
            name="monitor-default-worker",
            concurrency=settings.resolver_worker_concurrency,
        )
    )
