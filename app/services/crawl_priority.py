"""Cooperative priority checks by the live full-crawl lease owner.

No second client, task, or rate limiter is created. After discovery and unknown
ID enrichment, one due detail request borrows a known-rotation request slot.
Results enter the existing bounded ingestion queue; they are NOT list sightings.
"""
from collections import OrderedDict, deque
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import and_, or_, select

from app.collectors.base import CollectedItem, CollectorError, SourceHTTPError, detail_request_id
from app.models import SourceExclusion, SourceState, StoreListing, WatchedItem
from app.timeutil import ensure_utc, utcnow

request_owner = ContextVar("crawl_priority_request_owner", default=None)


@dataclass(slots=True)
class PriorityItem:
    item: CollectedItem


class CrawlPriorityRechecks:
    def __init__(self, collector, *, settings, owner, session_factory, enqueue, auto_hot_sids, hot_names=()):
        self.collector, self.settings, self.owner = collector, settings, owner
        self.session_factory, self.enqueue = session_factory, enqueue
        self.auto_hot_sids = auto_hot_sids
        self.hot_names = set(hot_names)
        self._busy = False
        self._pending = deque()
        self._attempted = OrderedDict()
        self._next_scan = None
        self._hot_ids = None
        self._budget_exhausted = False

    def _allowed(self, state):
        now = utcnow()
        return bool(state and state.lease_owner == self.owner
                    and state.lease_expires_at and ensure_utc(state.lease_expires_at) > now
                    and state.health_status.value not in {"disabled", "maintenance", "blocked", "cooldown"}
                    and (not state.cooldown_until or ensure_utc(state.cooldown_until) <= now))

    async def _refill(self, session):
        from app.services.collector_runner import _hot_candidates, _targeted_listing_ids, _backoff_rotation_filter

        now = utcnow()
        self._attempted = OrderedDict((key, end) for key, end in self._attempted.items() if end > now)
        source = self.collector.source
        if self._hot_ids is None:
            self._hot_ids = (set(self.auto_hot_sids) if source == "tencent" else
                             set(await _hot_candidates(session, source, max(10, self.settings.tencent_hot_auto_top))))
        watch_minutes = self.settings.watch_recheck_minutes
        hot_minutes = max(10, self.settings.tencent_hot_recheck_minutes)
        def due(minutes):
            return or_(StoreListing.detail_verified_at.is_(None),
                       StoreListing.detail_verified_at < now - timedelta(minutes=minutes))
        targeted = StoreListing.id.in_(_targeted_listing_ids(source))
        watched = or_(targeted, StoreListing.id.in_(
            select(WatchedItem.listing_id).where(WatchedItem.source == source, WatchedItem.is_active.is_(True))))
        watch_due = and_(watched, due(watch_minutes)) if watch_minutes > 0 else False
        hot_due = and_(or_(StoreListing.store_item_id.in_(self._hot_ids),
                          StoreListing.name.in_(self.hot_names)), due(hot_minutes))
        query = select(StoreListing).where(
            StoreListing.source == source, StoreListing.is_active.is_(True),
            StoreListing.detail_url.is_not(None), StoreListing.detail_url != "",
            or_(watch_due, hot_due), _backoff_rotation_filter(),
            StoreListing.store_item_id.not_in(list(self._attempted)),
            ~select(SourceExclusion.id).where(SourceExclusion.source == source,
                SourceExclusion.store_item_id == StoreListing.store_item_id).exists(),
        ).order_by(targeted.desc(), hot_due.desc(), StoreListing.detail_verified_at.asc().nullsfirst(), StoreListing.id).limit(32)
        self._pending.extend((await session.scalars(query)).all())
        # Scan again once a bounded page is drained; idle scans occur at most
        # twice a minute while known-ID enrichment still has request work.
        self._next_scan = now + timedelta(seconds=30) if not self._pending else now

    async def __call__(self):
        if (request_owner.get() != self.owner or not getattr(self.collector, "priority_rechecks_ready", True)
                or self._budget_exhausted
                or self.collector.source not in {"tencent", "qihoo360", "lenovo"}):
            return
        current = detail_request_id.get()
        if current and current[0] == self.collector.source:
            self._attempted[current[1]] = utcnow() + timedelta(minutes=5)
        if self._busy:
            return
        if not self._pending and self._next_scan and utcnow() < self._next_scan:
            return
        self._busy = True  # Nested detail fetches reach this checkpoint too.
        try:
            async with self.session_factory() as session:
                state = await session.get(SourceState, self.collector.source)
                if not self._allowed(state):
                    self._pending.clear()
                    self._next_scan = utcnow() + timedelta(seconds=30)
                    return
                if not self._pending:
                    await self._refill(session)
                if not self._pending:
                    return
                queued = self._pending.popleft()
                # Reload before fetching: another lane/cleanup may have checked,
                # excluded, deactivated or removed the queued listing.
                row = await session.get(StoreListing, queued.id, populate_existing=True)
                excluded = await session.scalar(select(SourceExclusion.id).where(
                    SourceExclusion.source == self.collector.source,
                    SourceExclusion.store_item_id == queued.store_item_id))
                if (row is None or not row.is_active or not row.detail_url or excluded
                        or self._attempted.get(row.store_item_id, utcnow()) > utcnow()):
                    return
                minutes = self.settings.watch_recheck_minutes
                if row.store_item_id in self._hot_ids or row.name in self.hot_names:
                    hot_minutes = max(10, self.settings.tencent_hot_recheck_minutes)
                    minutes = min(minutes, hot_minutes) if minutes > 0 else hot_minutes
                if row.detail_verified_at and ensure_utc(row.detail_verified_at) >= utcnow() - timedelta(minutes=minutes):
                    return
                item = CollectedItem(source=row.source, store_item_id=row.store_item_id, name=row.name,
                    **{field: getattr(row, field) for field in (
                        "version_claimed", "publisher_claimed", "category", "license_type", "store_date",
                        "detail_url", "download_reference", "icon_url", "os_claimed", "description")},
                    raw_metadata=dict(row.raw_metadata or {}))
            claim = getattr(self.collector, "claim_known_detail", None)
            if claim is not None and not claim(row.store_item_id):
                self._budget_exhausted = True
                self._pending.clear()
                return
            self._attempted[row.store_item_id] = utcnow() + timedelta(minutes=5)
            while len(self._attempted) > max(32, self.settings.watch_recheck_max_items) + max(10, self.settings.tencent_hot_auto_top):
                self._attempted.popitem(last=False)
            try:
                response, parsed = await self.collector.fetch_detail_for_recheck(row)
                if not parsed.version_claimed:
                    return
                if len(response.content) > self.settings.resolver_max_response_bytes:
                    raise CollectorError("priority detail payload exceeds size limit")
            except SourceHTTPError:
                raise  # Rate limits/challenges must reach the normal source cooldown path.
            except CollectorError:
                return  # Retry later, retaining the previous trustworthy version.
            item.version_claimed = parsed.version_claimed
            item.raw_metadata["detail_verified"] = True
            item.raw_metadata.pop("detail_error", None)
            if item.source == "tencent":
                item.raw_metadata["tencent_detail_observed"] = True
                item.raw_metadata["tencent_detail_version"] = parsed.version_claimed
            item.evidence_body, item.evidence_status = response.content, response.status_code
            item.evidence_content_type = response.headers.get("content-type")
            item.evidence_headers, item.evidence_url = dict(response.headers), str(response.url)
            await self.enqueue(PriorityItem(item))
            # Normal fresh stamps prevent repeats. A version confirmation may
            # deliberately pin the row to 1970: allow that follow-up after a
            # short retry delay rather than hiding it for an entire interval.
            self._attempted[row.store_item_id] = utcnow() + timedelta(minutes=5)
            self.collector.poll_ids.discard(row.store_item_id)
        finally:
            self._busy = False
