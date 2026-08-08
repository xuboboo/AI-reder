from __future__ import annotations

import asyncio
import logging

from app.config import get_settings
from app.monitoring import process_search_task
from app.workers.runtime import run_subject_worker

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

if __name__ == "__main__":
    settings = get_settings()
    asyncio.run(
        run_subject_worker(
            "radar.task.search.default",
            "search-default-v1",
            process_search_task,
            name="search-default-worker",
            concurrency=settings.search_worker_concurrency,
        )
    )
