"""Remove service_heartbeat rows whose process died (phantom instance rows).

A force-killed process (no graceful shutdown signal) leaves its heartbeat row
behind; runtime monitoring then flags it as an expired instance for up to the
retention window. This helper deletes the rows for the given pids immediately
so the UI is not polluted by alerts for processes that no longer exist.

Usage: python scripts/cleanup_stale_heartbeats.py <pid> [<pid>...]
"""

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import text  # noqa: E402

from app.db import engine  # noqa: E402


async def main(pids: list[int]) -> None:
    if not pids:
        print("no pids given; nothing to clean")
        return
    async with engine.begin() as conn:
        deleted = 0
        for pid in pids:
            r = await conn.execute(
                text("DELETE FROM service_heartbeats WHERE process_id = :pid"),
                {"pid": pid},
            )
            deleted += r.rowcount
        print(f"cleaned {deleted} phantom heartbeat row(s) for pids {pids}")
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main([int(p) for p in sys.argv[1:]]))
