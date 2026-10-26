from __future__ import annotations

import gzip
import hashlib
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from app.config import get_settings


@dataclass(slots=True)
class StoredSnapshot:
    sha256: str
    path: str


def store_snapshot(source: str, body: bytes, suffix: str = ".html") -> StoredSnapshot:
    settings = get_settings()
    digest = hashlib.sha256(body).hexdigest()
    today = datetime.now(timezone.utc).strftime("%Y/%m/%d")
    directory = settings.snapshot_dir / source / today
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{digest}{suffix}.gz"
    if not target.exists():
        # Each writer owns its temporary inode; identical concurrent snapshots
        # must never truncate or rename another writer's in-progress gzip.
        with tempfile.NamedTemporaryFile(dir=directory, suffix=".tmp", delete=False) as handle:
            temporary = Path(handle.name)
        try:
            with gzip.open(temporary, "wb", compresslevel=6) as handle:
                handle.write(body)
            try:
                temporary.replace(target)
            except PermissionError:
                # Windows may deny replacing the destination while another
                # writer is finishing the same atomic rename. An existing
                # complete file at this content-addressed name is the winner.
                if not target.is_file():
                    raise
        finally:
            temporary.unlink(missing_ok=True)
    return StoredSnapshot(sha256=digest, path=str(target))
