"""Opt-in persistent offline soak: no real database, bus, sources or delivery.

RADAR_MEMORY_SOAK_SECONDS=1800 python -m pytest validation/test_memory_soak.py -s
Use a separate sanitized checkout for this test, never the live service folder.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys
from pathlib import Path
import statistics
import time
from datetime import datetime, timezone

import pytest
import httpx
from sqlalchemy import delete

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from app.config import Settings
Settings.model_config = {**Settings.model_config, "env_file": None}
from test_open_api_v2 import harness  # isolated, seeded ASGI app and SQLite

SECONDS = float(os.environ.get("RADAR_MEMORY_SOAK_SECONDS", "0"))
pytestmark = pytest.mark.skipif(SECONDS <= 0, reason="explicit-duration offline soak only")


@pytest.mark.asyncio
async def test_persistent_mixed_memory_soak(harness, tmp_path, monkeypatch):
    from app import config
    from app.importer import iter_tabular_rows, process_import_task
    from app.models import TaskRecord, ImportBatch
    from app.services.notifications import send_channel_config
    from app.services import url_safety
    from app.services.watchlist import ListingHit, match_names
    from app.tasks import claim_task, complete_task, create_task
    from app.timeutil import ensure_utc
    prefix = os.environ.get("RADAR_MEMORY_SOAK_PREFIX", "")
    if prefix:
        from fastapi import FastAPI
        parent = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
        parent.mount(prefix, harness.application)
        harness.application = parent
    tool = Path(os.environ.get("RADAR_MEMORY_BENCHMARK", "scripts/benchmark-memory.py")).resolve()
    spec = importlib.util.spec_from_file_location("memory_benchmark", tool)
    benchmark = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(benchmark)
    output = Path(os.environ.get("RADAR_MEMORY_SOAK_REPORT", str(tmp_path / "soak.jsonl")))
    output.parent.mkdir(parents=True, exist_ok=True)
    harness.settings.open_api_rate_limit_per_hour = 1000000
    config.get_settings().open_api_rate_limit_per_hour = 1000000
    # Only a MockTransport is used below: no packets, DNS or external delivery.
    async def no_network_probe(*args, **kwargs):
        return None
    monkeypatch.setattr(url_safety, "ensure_safe_source_url", no_network_probe)
    monkeypatch.setattr(url_safety, "assert_post_connect_safe", no_network_probe)
    key = await harness.seed_key(scopes=["catalog:read"])
    csv = tmp_path / "import.csv"
    csv.write_text("软件名称,来源类型,来源地址\n离线测试,manual,1.0.0\n", encoding="utf-8-sig")
    hits = [ListingHit(("tencent", "qihoo360", "lenovo")[i % 3], str(i), str(i),
                       f"Business application {i:08d} desktop", True, True) for i in range(156000)]
    started = time.monotonic()
    cadence = float(os.environ.get("RADAR_MEMORY_SOAK_INTERVAL_SECONDS", "8"))
    iteration = 0
    async with harness.client() as client:
        while time.monotonic() - started < SECONDS:
            iteration += 1
            iteration_started = time.monotonic()
            size = 78000 if iteration % 2 else 156000
            phase = time.perf_counter()
            matched, unmatched = await asyncio.to_thread(match_names, ["Business application 00000123 desktopz"], hits[:size], {})
            assert matched and not unmatched and [hit.listing_id for hit in matched[0].hits] == ["123"]
            match_seconds = time.perf_counter() - phase
            assert list(iter_tabular_rows(csv))[0]["name"] == "离线测试"
            assert await benchmark.enrichment(1000, 8192, 4) == str(1000 * 8192)
            async def request(path):
                stamp = time.perf_counter()
                response = await client.get(prefix + path, headers={"X-API-Key": key})
                assert response.status_code == 200, response.text[:300]
                return (time.perf_counter() - stamp) * 1000
            latencies = []
            for _ in range(4):
                latencies.extend(await asyncio.gather(*(request(path) for path in (
                    "/api/v1/open/sources", "/api/v1/open/listings?limit=50",
                    "/api/v1/open/events?limit=50"))))
            phase = time.perf_counter()
            async with harness.maker() as session:
                batch = ImportBatch(workspace_id=harness.workspace_id, filename="import.csv",
                    storage_path=str(csv), sha256="a"*64, options_json={"check_after_import": False})
                session.add(batch)
                await session.commit()
                task, created = await create_task(session, task_type="memory-soak", subject="radar.task.monitor.default",
                    dedupe_key=f"soak-{iteration}", payload={"import_batch_id": batch.id}, workspace_id=harness.workspace_id)
                assert created
                await session.commit()
                task = await claim_task(session, task.id, "offline-soak", harness.settings)
                assert task is not None
                task_wait_ms = (ensure_utc(task.started_at) - ensure_utc(task.created_at)).total_seconds() * 1000
                processing_started = time.perf_counter()
                result = await process_import_task(session, task, harness.settings)
                assert batch.error_rows == 0 and batch.valid_rows == 1
                assert await complete_task(session, task, result, "offline-soak")
                task_processing_ms = (time.perf_counter() - processing_started) * 1000
                await session.execute(delete(TaskRecord).where(TaskRecord.id == task.id))
                await session.execute(delete(ImportBatch).where(ImportBatch.id == batch.id))
                await session.commit()
            async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"ok": True}))) as delivery:
                result = await send_channel_config("webhook", {"url": "https://delivery.test/hook"},
                    {"event_id": str(iteration), "name": "Offline soak"}, settings=harness.settings, client=delivery)
                assert result.status_code == 200
            row = {"at": datetime.now(timezone.utc).isoformat(), "iteration": iteration, "elapsed_seconds": time.monotonic() - started,
                   "api_prefix": prefix,
                   "size": size, "match_seconds": match_seconds,
                   "api_p95_ms": sorted(latencies)[int(len(latencies)*0.95)],
                   "api_mean_ms": statistics.mean(latencies), "task_ms": (time.perf_counter()-phase)*1000,
                   "api_latencies_ms": latencies, "task_wait_ms": task_wait_ms, "task_processing_ms": task_processing_ms,
                   "work_seconds": time.monotonic() - iteration_started,
                   "memory": benchmark.memory()}
            with output.open("a", encoding="utf-8") as report:
                report.write(json.dumps(row) + "\n")
            next_tick = min(started + SECONDS, started + iteration * cadence)
            await asyncio.sleep(max(0, next_tick - time.monotonic()))
    assert iteration > 0
