from __future__ import annotations

import asyncio
import logging

from app.config import get_settings
from app.services.artifacts import process_artifact_task
from app.workers.runtime import run_subject_worker

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

if __name__ == "__main__":
    settings = get_settings()
    asyncio.run(run_subject_worker("radar.task.artifact.default", "artifact-default-v1", process_artifact_task, name="artifact-worker", concurrency=settings.artifact_worker_concurrency))
