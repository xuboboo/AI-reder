from __future__ import annotations

import asyncio
import logging

from app.config import get_settings
from app.monitoring import process_monitor_task, process_search_task
from app.services.artifacts import process_artifact_task
from app.workers.runtime import run_subject_worker

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")


async def main() -> None:
    settings = get_settings()
    await asyncio.gather(
        run_subject_worker(
            "radar.task.monitor.windows",
            "monitor-windows-v1",
            process_monitor_task,
            name="monitor-windows-worker",
            concurrency=settings.windows_worker_concurrency,
        ),
        run_subject_worker(
            "radar.task.search.windows",
            "search-windows-v1",
            process_search_task,
            name="search-windows-worker",
            concurrency=max(2, settings.windows_worker_concurrency // 2),
        ),
        run_subject_worker(
            "radar.task.artifact.windows",
            "artifact-windows-v1",
            process_artifact_task,
            name="artifact-windows-worker",
            concurrency=max(1, settings.artifact_worker_concurrency),
        ),
    )


if __name__ == "__main__":
    asyncio.run(main())
