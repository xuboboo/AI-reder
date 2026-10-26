"""Repair watch references by exact source/item identity, never fuzzy names."""
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import SourceExclusion, StoreListing, WatchedItem


async def reconcile_watch_links(session: AsyncSession, source: str | None = None) -> dict[str, int]:
    query = (
        select(WatchedItem, StoreListing.id, SourceExclusion.id)
        .outerjoin(StoreListing, and_(StoreListing.source == WatchedItem.source,
                                     StoreListing.store_item_id == WatchedItem.store_item_id))
        .outerjoin(SourceExclusion, and_(SourceExclusion.source == WatchedItem.source,
                                        SourceExclusion.store_item_id == WatchedItem.store_item_id))
        .where(WatchedItem.is_active.is_(True))
    )
    if source is not None:
        query = query.where(WatchedItem.source == source)
    stats = {"linked": 0, "excluded": 0, "unresolved": 0}
    for watch, listing_id, exclusion_id in (await session.execute(query)).all():
        if exclusion_id is not None:
            # Explicitly excluded catalog items must not be silently resurrected.
            # Keep the watch row and its history for operator review.
            watch.is_active = False
            stats["excluded"] += 1
        elif listing_id is not None:
            if watch.listing_id != listing_id:
                watch.listing_id = listing_id
                stats["linked"] += 1
        else:
            stats["unresolved"] += 1
    return stats
