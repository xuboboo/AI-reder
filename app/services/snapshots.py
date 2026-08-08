from __future__ import annotations

import gzip
import hashlib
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
        temporary = target.with_suffix(target.suffix + ".tmp")
        with gzip.open(temporary, "wb", compresslevel=6) as handle:
            handle.write(body)
        temporary.replace(target)
    return StoredSnapshot(sha256=digest, path=str(target))
