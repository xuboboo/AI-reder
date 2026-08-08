from __future__ import annotations

import asyncio
import logging

from app.importer import process_import_task
from app.config import get_settings
from app.workers.runtime import run_subject_worker

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

if __name__ == "__main__":
    settings = get_settings()
    asyncio.run(run_subject_worker("radar.task.import", "import-workers-v1", process_import_task, name="import-worker", concurrency=settings.import_worker_concurrency))
