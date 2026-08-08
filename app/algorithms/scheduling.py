from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone


def adaptive_next_check(
    *,
    item_id: str,
    base_minutes: int,
    consecutive_failures: int,
    changed: bool,
    priority: int,
    min_minutes: int,
    max_minutes: int,
    now: datetime | None = None,
) -> datetime:
    now = now or datetime.now(timezone.utc)
    base = max(min_minutes, min(max_minutes, base_minutes))
    if consecutive_failures:
        interval = min(max_minutes, base * (2 ** min(consecutive_failures, 7)))
    elif changed:
        interval = max(min_minutes, int(base * 0.25))
    else:
        priority_factor = max(0.45, min(1.6, 1.35 - (priority / 100)))
        interval = int(base * priority_factor)
    digest = hashlib.sha256(f"{item_id}:{now.date().isoformat()}".encode()).digest()
    jitter = ((digest[0] / 255) - 0.5) * min(interval * 0.12, 20)
    return now + timedelta(minutes=max(min_minutes, interval + jitter))
