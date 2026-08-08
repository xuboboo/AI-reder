"""Fallback: resolve versions for source-versionless items via winget search.

Covers tencent 404 items (de-listed from pc.qq.com) and qihoo360 items whose
bapi record has an empty version. Matches best-name rows only.
"""
from __future__ import annotations

import asyncio
import logging
import re

from sqlalchemy import func, select, update

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("winget_fallback")

from app.db import SessionLocal, init_db
from app.models import StoreListing

CONCURRENCY = 4


def _extract_version(output: str, name: str) -> str | None:
    """Parse winget search output; prefer rows whose name matches the target."""
    rows = []
    for line in output.replace("\r", "\n").splitlines():
        line = line.rstrip()
        if not line.strip() or line.lstrip().startswith(("-", "=")):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        # format: Name Id Version [Source]
        version = parts[-2] if len(parts) >= 3 else None
        if not version or not re.match(r"^[vV]?\d", version):
            continue
        rows.append((parts[0], parts[1], version))
    if not rows:
        return None
    exact = [v for n, i, v in rows if n.strip().casefold() == name.strip().casefold()]
    if exact:
        return exact[0]
    sub = [v for n, i, v in rows if name.strip().casefold() in n.strip().casefold()]
    if sub:
        return sub[0]
    # last resort: first semver-ish row
    for n, i, v in rows:
        if re.match(r"^\d+\.\d+", v):
            return v
    return None


async def main() -> None:
    await init_db()
    async with SessionLocal() as s:
        rows = (await s.execute(
            select(StoreListing.store_item_id, StoreListing.name)
            .where(
                (StoreListing.source == "tencent") | (StoreListing.source == "qihoo360"),
                StoreListing.version_claimed.is_(None),
            )
        )).all()
    items = [(str(sid), (name or "").strip()) for sid, name in rows]
    items = [(sid, name) for sid, name in items if name]
    logger.info("winget fallback targets: %d", len(items))

    results: dict[tuple[str, str], str] = {}
    sem = asyncio.Semaphore(CONCURRENCY)
    done = 0

    async def run_one(sid: str, name: str) -> None:
        nonlocal done
        async with sem:
            try:
                proc = await asyncio.create_subprocess_exec(
                    "winget", "search", "--name", name,
                    "--accept-source-agreements", "--disable-interactivity",
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                )
                out, _ = await asyncio.wait_for(proc.communicate(), timeout=25)
                text = out.decode("utf-8", errors="replace")
                version = _extract_version(text, name)
                if version:
                    results[(sid, name)] = version
            except (asyncio.TimeoutError, OSError):
                pass
            done += 1
            if done % 50 == 0:
                logger.info("  winget %d/%d found=%d", done, len(items), len(results))

    await asyncio.gather(*(run_one(sid, name) for sid, name in items))
    logger.info("winget resolved: %d / %d", len(results), len(items))

    for (sid, name), version in results.items():
        async with SessionLocal() as s:
            await s.execute(
                update(StoreListing)
                .where(StoreListing.store_item_id == sid)
                .values(version_claimed=version)
            )
            await s.commit()

    async with SessionLocal() as s:
        t_no = await s.scalar(select(func.count()).select_from(StoreListing)
                              .where(StoreListing.source == "tencent", StoreListing.version_claimed.is_(None)))
        q_no = await s.scalar(select(func.count()).select_from(StoreListing)
                              .where(StoreListing.source == "qihoo360", StoreListing.version_claimed.is_(None)))
    logger.info("RESULT tencent missing=%d qihoo360 missing=%d", t_no, q_no)


if __name__ == "__main__":
    asyncio.run(main())