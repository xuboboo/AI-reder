"""Preserve retired-source files and verify database COPIES without live writes.

The default only inventories known local files. --archive copies the workbook
and records SHA-256 digests; --inspect-current runs a read-only database snapshot;
--verify-sqlite backs up a read-only source to a uniquely named verification
copy, then upgrades ONLY that copy. Originals are never replaced or deleted. Credentials and business rows are never printed or committed.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
from uuid import uuid4

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def relative(path: Path) -> str:
    try:
        return path.relative_to(ROOT).as_posix()
    except ValueError:
        return path.name


def archive_workbook(workbook: Path, destination: Path) -> dict:
    if not workbook.is_file():
        return {"status": "missing", "source": relative(workbook)}
    destination.mkdir(parents=True, exist_ok=True)
    original_hash = digest(workbook)
    target = destination / f"microsoft_store_list_{original_hash[:12]}{workbook.suffix}"
    if target.exists() and digest(target) != original_hash:
        raise RuntimeError("Archive destination already exists with different contents")
    if not target.exists():
        shutil.copy2(workbook, target)
    if digest(target) != original_hash or digest(workbook) != original_hash:
        raise RuntimeError("Workbook preservation digest mismatch")
    return {"status": "preserved", "source": relative(workbook), "archive": relative(target),
            "sha256": original_hash, "bytes": workbook.stat().st_size, "original_retained": True}


def sqlite_counts(connection: sqlite3.Connection) -> dict[str, int]:
    names = connection.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
    return {name: connection.execute(f'SELECT count(*) FROM "{name.replace(chr(34), chr(34)*2)}"').fetchone()[0]
            for (name,) in names if name != "alembic_version"}


def verify_sqlite_copy(source: Path) -> dict:
    from alembic import command
    from alembic.autogenerate import compare_metadata
    from alembic.config import Config
    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine, text
    from app.config import get_settings
    from app.models import Base

    if not source.is_file():
        return {"status": "missing", "source": relative(source)}
    archive_dir = ROOT / "archives"
    archive_dir.mkdir(parents=True, exist_ok=True)
    copied = archive_dir / f"radar_db_verification_20261011_{uuid4().hex[:10]}.db"
    original_hash = digest(source)
    result = {"source": relative(source), "verification_copy": relative(copied),
              "original_sha256": original_hash, "writes": "verification copy only"}
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as original:
        original.execute("PRAGMA query_only=ON")
        before = sqlite_counts(original)
        with closing(sqlite3.connect(copied)) as target:
            original.backup(target)
    previous_url = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{copied.as_posix()}"
    get_settings.cache_clear()
    try:
        config = Config(str(ROOT / "alembic.ini"))
        config.attributes["configure_logger"] = False
        config.set_main_option("script_location", str(ROOT / "alembic"))
        command.upgrade(config, "head")
        command.upgrade(config, "head")
        engine = create_engine(f"sqlite:///{copied.as_posix()}")
        try:
            with engine.connect() as connection:
                head = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
                diffs = compare_metadata(MigrationContext.configure(connection, opts={"compare_type": True}), Base.metadata)
                after = {name: connection.execute(text(f'SELECT count(*) FROM "{name}"')).scalar_one() for name in before}
            expected = ScriptDirectory.from_config(config).get_current_head()
            if head != expected or diffs or before != after:
                result.update(status="failed", head=head, schema_difference_count=len(diffs), row_counts_preserved=before == after)
            else:
                result.update(status="passed", head=head, schema_difference_count=0, row_counts_preserved=True,
                              original_table_count=len(before), second_upgrade="passed")
        finally:
            engine.dispose()
    except Exception as error:
        diagnostic = str(error)
        # This branch only accesses the verification copy, yet redact all URL
        # shapes defensively before reporting schema errors.
        import re
        diagnostic = re.sub(r"\S+://\S+", "<redacted-url>", diagnostic)
        result.update(status="failed", error_type=type(error).__name__, diagnostic=diagnostic[:1800])
    finally:
        if previous_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = previous_url
        get_settings.cache_clear()
    result["original_file_unchanged"] = digest(source) == original_hash
    return result


async def current_database_counts(url: str) -> dict:
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    if not url.startswith("postgresql+asyncpg://"):
        return {"status": "not-postgresql", "writes": "none"}
    engine = create_async_engine(url, poolclass=NullPool, connect_args={"timeout": 5})
    queries = {
        "store_listings": "SELECT count(*) FROM store_listings WHERE source='microsoft'",
        "discovery_events": "SELECT count(*) FROM discovery_events e JOIN store_listings l ON l.id=e.listing_id WHERE l.source='microsoft'",
        "crawl_runs": "SELECT count(*) FROM crawl_runs WHERE source='microsoft'",
        "source_health_events": "SELECT count(*) FROM source_health_events WHERE source='microsoft'",
        "source_health_samples": "SELECT count(*) FROM source_health_samples WHERE source='microsoft'",
        "source_states": "SELECT count(*) FROM source_states WHERE source='microsoft'",
    }
    try:
        async with engine.connect() as connection:
            async with connection.begin():
                await connection.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                await connection.execute(text("SET LOCAL statement_timeout = '10s'"))
                readonly = (await connection.execute(text("SHOW transaction_read_only"))).scalar_one()
                if readonly != "on":
                    raise RuntimeError("Database did not enforce read-only transaction")
                counts = {key: int((await connection.execute(text(query))).scalar_one()) for key, query in queries.items()}
                head = (await connection.execute(text("SELECT version_num FROM alembic_version"))).scalar_one()
                return {"status": "passed", "read_only": True, "head": head, "microsoft_counts": counts, "writes": "none"}
    except Exception as error:
        # Connection failures may contain passwords/URLs. Emit only their type.
        return {"status": "unavailable", "error_type": type(error).__name__, "writes": "none"}
    finally:
        await engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", action="store_true")
    parser.add_argument("--inspect-current", action="store_true")
    parser.add_argument("--verify-sqlite", type=Path)
    args = parser.parse_args()
    values = dotenv_values(ROOT / ".env", encoding="utf-8-sig", interpolate=False)
    workbook = Path(values.get("MICROSOFT_LIST_FILE") or "./data/microsoft_store_list.xlsx")
    workbook = workbook if workbook.is_absolute() else ROOT / workbook
    archives = ROOT / "archives"
    inventory = []
    for folder, patterns in ((ROOT / "data", ("*.db", "*.sqlite", "*.sqlite3", "*microsoft*.xlsx")), (archives, ("*microsoft*",))):
        for pattern in patterns:
            for path in folder.glob(pattern):
                if path.is_file():
                    inventory.append({"path": relative(path), "bytes": path.stat().st_size, "sha256": digest(path)})
    report = {"inventory": inventory}
    if args.archive:
        workbooks = set((ROOT / "data").glob("*microsoft*.xlsx")) | {workbook}
        report["workbooks"] = [archive_workbook(path, archives) for path in sorted(workbooks)]
    if args.inspect_current:
        url = os.environ.get("DATABASE_URL") or values.get("DATABASE_URL") or ""
        report["current_database"] = asyncio.run(current_database_counts(url))
    if args.verify_sqlite:
        source = args.verify_sqlite.resolve()
        report["sqlite_copy"] = verify_sqlite_copy(source)
    if args.archive:
        manifest = archives / "preservation_20261011.json"
        manifest.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return int(report.get("sqlite_copy", {}).get("status") == "failed")


if __name__ == "__main__":
    raise SystemExit(main())
