from __future__ import annotations

import asyncio
import os
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

import app.services.heartbeat as heartbeat
import app.workers.maintenance as maintenance


@pytest.fixture
def snapshot_cutoff(tmp_path, monkeypatch):
    now = 1_800_000_000.0
    monkeypatch.setattr(maintenance.time, "time", lambda: now)
    monkeypatch.setattr(
        maintenance,
        "get_settings",
        lambda: SimpleNamespace(snapshot_dir=tmp_path, snapshot_retention_days=30),
    )
    return now - 30 * 86400


def snapshot(path: Path, modified: float) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"snapshot")
    os.utime(path, (modified, modified))
    return path


async def test_snapshot_retention_and_filesystem_errors(
    tmp_path, snapshot_cutoff, monkeypatch
):
    old = snapshot(tmp_path / "old.json", snapshot_cutoff - 1)
    nested = snapshot(tmp_path / "nested" / "old.json", snapshot_cutoff - 1)
    boundary = snapshot(tmp_path / "boundary.json", snapshot_cutoff)
    recent = snapshot(tmp_path / "recent.json", snapshot_cutoff + 1)
    locked = snapshot(tmp_path / "locked.json", snapshot_cutoff - 1)
    vanished = snapshot(tmp_path / "vanished.json", snapshot_cutoff - 1)
    original_stat, original_unlink = Path.stat, Path.unlink

    def stat(path, *args, **kwargs):
        if path == vanished:
            raise FileNotFoundError(path)
        return original_stat(path, *args, **kwargs)

    def unlink(path, *args, **kwargs):
        if path == locked:
            raise PermissionError(path)
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)
    monkeypatch.setattr(Path, "unlink", unlink)

    assert await maintenance.prune_snapshot_files() == 2
    assert not old.exists() and not nested.exists()
    assert boundary.exists() and recent.exists() and locked.exists()


async def test_missing_snapshot_directory_returns_zero(tmp_path, monkeypatch):
    monkeypatch.setattr(
        maintenance,
        "get_settings",
        lambda: SimpleNamespace(
            snapshot_dir=tmp_path / "missing", snapshot_retention_days=30
        ),
    )
    assert await maintenance.prune_snapshot_files() == 0


@pytest.mark.parametrize("operation", ["is_dir", "walk", "stat", "unlink"])
async def test_heartbeat_updates_while_snapshot_io_is_blocked(
    operation, tmp_path, snapshot_cutoff, monkeypatch
):
    old = snapshot(tmp_path / "old.json", snapshot_cutoff - 1)
    loop = asyncio.get_running_loop()
    blocked = asyncio.Event()
    release = threading.Event()
    released_by_heartbeat = []
    updates = []

    def block_io():
        loop.call_soon_threadsafe(blocked.set)
        # Bounded so the regression also fails promptly on the old blocking code.
        released_by_heartbeat.append(release.wait(timeout=2))

    if operation == "walk":
        original = maintenance.os.walk

        def walk(path, *args, **kwargs):
            if path == tmp_path:
                block_io()
            yield from original(path, *args, **kwargs)

        monkeypatch.setattr(maintenance.os, "walk", walk)
    else:
        original = getattr(Path, operation)
        target = tmp_path if operation == "is_dir" else old

        def filesystem_call(path, *args, **kwargs):
            if path == target:
                block_io()
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, operation, filesystem_call)

    async def write_heartbeat(service_name, **kwargs):
        await blocked.wait()
        updates.append(service_name)
        release.set()
        return "test-heartbeat"

    monkeypatch.setattr(heartbeat, "write_heartbeat", write_heartbeat)
    try:
        async with maintenance.heartbeat_context("maintenance-worker"):
            assert await maintenance.prune_snapshot_files() == 1
    finally:
        release.set()

    assert updates == ["maintenance-worker"]
    assert released_by_heartbeat == [True]


async def test_cancelling_snapshot_sweep_stops_further_deletions(
    tmp_path, snapshot_cutoff, monkeypatch
):
    old = snapshot(tmp_path / "old.json", snapshot_cutoff - 1)
    other = snapshot(tmp_path / "other.json", snapshot_cutoff - 1)
    loop = asyncio.get_running_loop()
    blocked = asyncio.Event()
    release = threading.Event()
    finished = threading.Event()
    original_stat = Path.stat
    original_sweep = maintenance._prune_snapshot_files_sync

    def stat(path, *args, **kwargs):
        if path == old:
            loop.call_soon_threadsafe(blocked.set)
            if not release.wait(timeout=2):
                raise AssertionError("cancelled sweep did not release filesystem operation")
        return original_stat(path, *args, **kwargs)

    def sweep(*args):
        try:
            return original_sweep(*args)
        finally:
            finished.set()

    monkeypatch.setattr(
        maintenance.os, "walk", lambda _: iter([(str(tmp_path), [], [old.name, other.name])])
    )
    monkeypatch.setattr(Path, "stat", stat)
    monkeypatch.setattr(maintenance, "_prune_snapshot_files_sync", sweep)
    task = asyncio.create_task(maintenance.prune_snapshot_files())
    try:
        await asyncio.wait_for(blocked.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        task.cancel()
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        assert await asyncio.to_thread(finished.wait, 2)

    assert old.exists() and other.exists()
