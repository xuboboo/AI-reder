from __future__ import annotations

import asyncio
import logging

from app.bulk import process_check_all_task
from app.workers.runtime import run_subject_worker

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

if __name__ == "__main__":
    asyncio.run(run_subject_worker("radar.task.bulk", "bulk-workers-v1", process_check_all_task, name="bulk-worker", concurrency=2))
