from __future__ import annotations

from datetime import datetime, timezone

from rapidfuzz import fuzz
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import SoftwareEntity
from app.services.normalization import normalize_name


async def resolve_or_create_software(
    session: AsyncSession,
    *,
    name: str,
    publisher: str | None,
) -> SoftwareEntity:
    normalized = normalize_name(name)
    exact = await session.scalar(
        select(SoftwareEntity)
        .where(SoftwareEntity.normalized_name == normalized)
        .order_by(SoftwareEntity.first_seen_at.asc())
        .limit(1)
    )
    now = datetime.now(timezone.utc)
    if exact:
        # Only reuse an exact-name match when publishers agree (or are absent);
        # same-name software from different vendors must stay separate entities.
        if not publisher or not exact.publisher or exact.publisher == publisher:
            exact.last_seen_at = now
            if not exact.publisher and publisher:
                exact.publisher = publisher
            return exact

    # Conservative fuzzy linking: only link very close names and matching non-empty publisher.
    if publisher and normalized:
        candidates = (
            await session.scalars(
                select(SoftwareEntity)
                .where(SoftwareEntity.publisher == publisher)
                .order_by(SoftwareEntity.last_seen_at.desc())
                .limit(100)
            )
        ).all()
        for candidate in candidates:
            if fuzz.ratio(normalized, candidate.normalized_name) >= 97:
                candidate.last_seen_at = now
                return candidate

    software = SoftwareEntity(
        canonical_name=name,
        normalized_name=normalized,
        publisher=publisher,
        confidence=0.15 if publisher else 0.1,
        first_seen_at=now,
        last_seen_at=now,
    )
    session.add(software)
    await session.flush()
    return software
