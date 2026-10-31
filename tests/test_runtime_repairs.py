from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.service_launcher import RotatingStream
from app.services.process_lock import ProcessLock
from app.services.watch_reconciliation import reconcile_watch_links
from app.models import SourceExclusion, StoreListing, WatchedItem


def test_kernel_lock_releases_after_owner_crash(tmp_path):
    path = tmp_path / "instance.lock"
    code = "from pathlib import Path; from app.services.process_lock import ProcessLock; import sys,time; lock=ProcessLock(Path(sys.argv[1])); print(lock.acquire(),flush=True); time.sleep(60)"
    # Windows venv python.exe may be a launcher with a separate interpreter
    # child. Kill the actual lock owner, not merely its launcher parent.
    interpreter = getattr(sys, "_base_executable", sys.executable)
    owner = subprocess.Popen([interpreter, "-c", code, str(path)], stdout=subprocess.PIPE, text=True)
    contender = ProcessLock(path)
    try:
        assert owner.stdout.readline().strip() == "True"
        assert not contender.acquire()
        owner.kill()
        owner.wait(timeout=10)
        assert contender.acquire()  # Stale file exists; kernel ownership is gone.
    finally:
        contender.release()
        if owner.poll() is None:
            owner.kill()
            owner.wait(timeout=10)
        owner.stdout.close()


def test_rotation_retains_utf8_messages_without_null_holes(tmp_path):
    path = tmp_path / "service.log"
    stream = RotatingStream(path, 200, backups=10)
    messages = [f"{i:03d} 中文日志验证\n" for i in range(30)]
    try:
        for msg in messages:
            stream.write(msg)
    finally:
        stream.close()
    files = list(tmp_path.glob("service.log*"))
    assert len(files) > 1
    combined = "".join(p.read_text(encoding="utf-8") for p in files)
    assert "\0" not in combined
    for msg in messages:
        assert combined.count(msg) == 1
    assert all(p.stat().st_size < 250 for p in files)


def test_maintenance_never_truncates_foreign_open_log(tmp_path, monkeypatch):
    from app.workers import maintenance
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "logs" / "foreign.log"
    path.parent.mkdir()
    with path.open("w", encoding="utf-8") as handle:
        handle.write("before\n")
        handle.flush()
        maintenance.rotate_logs()
        handle.write("after\n")
    assert path.read_text() == "before\nafter\n"


async def test_watch_repair_exact_identity_preserves_exclusions_and_is_idempotent(db_session):
    session = db_session
    listing = StoreListing(source="qihoo360", store_item_id="1", name="same", normalized_name="same", content_fingerprint="x")
    other = StoreListing(source="tencent", store_item_id="2", name="same", normalized_name="same", content_fingerprint="y")
    session.add_all([listing, other])
    await session.flush()
    linked = WatchedItem(source="qihoo360", store_item_id="1", name="same", listing_id=other.id)
    excluded = WatchedItem(source="qihoo360", store_item_id="2", name="same")
    unresolved = WatchedItem(source="qihoo360", store_item_id="3", name="same")
    session.add_all([linked, excluded, unresolved, SourceExclusion(source="qihoo360", store_item_id="2", reason="operator exclusion")])
    await session.flush()
    assert await reconcile_watch_links(session) == {"linked": 1, "excluded": 1, "unresolved": 1}
    await session.commit()
    assert linked.listing_id == listing.id
    assert not excluded.is_active
    assert unresolved.is_active and unresolved.listing_id is None
    assert await reconcile_watch_links(session) == {"linked": 0, "excluded": 0, "unresolved": 1}


def test_manifest_direct_script_imports_app_without_pythonpath(tmp_path):
    # A disposable SQLite DB keeps this real CLI regression entirely offline.
    from sqlalchemy import create_engine
    from app.models import Base
    database = tmp_path / "test.db"
    engine = create_engine("sqlite:///" + database.as_posix())
    Base.metadata.create_all(engine)
    engine.dispose()
    manifest = tmp_path / "empty.json"
    manifest.write_text('{"sids":{}}', encoding="utf-8")
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, DATABASE_URL="sqlite+aiosqlite:///" + database.as_posix(), PYTHONIOENCODING="utf-8")
    env.pop("PYTHONPATH", None)
    result = subprocess.run([sys.executable, str(root / "scripts/import_baoku_manifest.py"), "--json", str(manifest)], cwd=tmp_path, env=env, capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stderr
    assert "dry-run: no changes" in result.stdout
