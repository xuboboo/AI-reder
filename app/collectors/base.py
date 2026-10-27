from __future__ import annotations

import asyncio
import logging
import random
import urllib.robotparser
from abc import ABC, abstractmethod
from collections.abc import Sequence
from contextlib import aclosing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import urlparse

import httpx

from app.config import Settings, get_settings
from app.metrics import SOURCE_HTTP_ERRORS
from app.services.url_safety import PublicNetworkTransport

logger = logging.getLogger(__name__)
detail_request_id = ContextVar("collector_detail_request_id", default=None)


@dataclass(slots=True)
class CollectedItem:
    source: str
    store_item_id: str
    name: str
    publisher_claimed: str | None = None
    version_claimed: str | None = None
    category: str | None = None
    license_type: str | None = None
    store_date: datetime | None = None
    detail_url: str | None = None
    download_reference: str | None = None
    icon_url: str | None = None
    os_claimed: str | None = None
    description: str | None = None
    raw_metadata: dict[str, Any] = field(default_factory=dict)
    evidence_url: str | None = None
    evidence_body: bytes | None = None
    evidence_status: int | None = None
    evidence_content_type: str | None = None
    evidence_headers: dict[str, str] = field(default_factory=dict)
    # Tencent enriches one item from both the Luban list response and its detail
    # page. Keep the list response separately so strict version decisions can
    # cite the actual list observation instead of attaching a detail snapshot
    # to a list observation by accident.
    list_evidence_body: bytes | None = None
    list_evidence_status: int | None = None
    list_evidence_content_type: str | None = None
    list_evidence_headers: dict[str, str] = field(default_factory=dict)
    list_evidence_url: str | None = None


class CollectorError(RuntimeError):
    pass


class SourceHTTPError(CollectorError):
    def __init__(
        self,
        message: str,
        *,
        kind: str,
        url: str,
        status_code: int | None = None,
        retry_after_seconds: int | None = None,
        retry_after_raw: str | None = None,
        body_hint: str | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.url = url
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds
        self.retry_after_raw = retry_after_raw
        self.body_hint = body_hint


class BaseCollector(ABC):
    source: str

    def __init__(
        self,
        settings: Settings | None = None,
        traffic_policy: dict[str, Any] | None = None,
        known_ids: set[str] | None = None,
        poll_ids: Sequence[str] | set[str] | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.traffic_policy = traffic_policy or {}
        # Store item ids already present in the catalog; collectors may use it to
        # focus incremental discovery (e.g. sitemap backfill) on genuinely new items.
        self.known_ids = known_ids or set()
        # Known ids whose store detail page is due for a re-check this run
        # (detail-poll rotation driven by the runner). The runner hands them
        # over in priority order (hot list, then frequently-updating, then
        # longest-unverified); poll_rank preserves that order so a collector
        # trimming the batch to its enrichment budget drops the LOWEST-priority
        # ids instead of an arbitrary (previously: lexical sid) slice.
        ordered = list(poll_ids or ())
        self.poll_ids = set(ordered)
        self.poll_rank = {sid: rank for rank, sid in enumerate(ordered)}
        # Cumulative pure network time (request sent -> response headers),
        # excluding throttle waits, retry backoff sleeps and robots fetches.
        # Probes report this instead of wall-clock so the latency metric
        # reflects the source's responsiveness, not our politeness policy.
        self.network_time_seconds = 0.0
        self._last_request_at = 0.0
        self._throttle_lock = asyncio.Lock()
        self._robots_cache: dict[str, urllib.robotparser.RobotFileParser] = {}
        # The full-crawl owner may service due checks before its next request.
        # The callback borrows THIS collector, including throttle and client.
        self.request_checkpoint = None
        self.known_detail_requests = 0
        self.known_detail_budget = self.settings.detail_poll_effective_cap(self.source)
        self.priority_rechecks_ready = False
        limits = httpx.Limits(
            max_connections=max(2, int(self.traffic_policy.get("max_concurrency") or 4)),
            max_keepalive_connections=max(1, int(self.traffic_policy.get("max_concurrency") or 2)),
        )
        # trust_env=False: collectors must always connect directly to the store
        # hosts. Proxy environment variables / Windows system proxy settings
        # inherited by some launch environments (duplicate-process wrappers)
        # used to route collector traffic through a local proxy (127.0.0.1:7897)
        # where it stalled for hours and burned the source lease.
        self.client = httpx.AsyncClient(
            follow_redirects=True,
            timeout=self.settings.request_timeout_seconds,
            transport=PublicNetworkTransport(limits=limits, allow_private_networks=self.settings.allow_private_source_urls),
            trust_env=False,
            headers={
                "User-Agent": self.settings.user_agent,
                "From": self.settings.contact_email,
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
                "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            },
        )

    async def __aenter__(self) -> BaseCollector:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.client.aclose()

    @property
    @abstractmethod
    def request_delay_seconds(self) -> float:
        raise NotImplementedError

    @property
    def effective_request_delay_seconds(self) -> float:
        rpm = float(self.traffic_policy.get("rpm_limit") or 0)
        policy_delay = 60.0 / rpm if rpm > 0 else 0.0
        return max(float(self.request_delay_seconds), policy_delay)

    def effective_concurrency(self, configured: int) -> int:
        policy_value = int(self.traffic_policy.get("max_concurrency") or configured)
        return max(1, min(max(1, configured), max(1, policy_value)))

    async def _throttle(self) -> None:
        # Serialize the delay decision so concurrent workers keep a global
        # minimum gap between request starts instead of bursting together.
        async with self._throttle_lock:
            now = asyncio.get_running_loop().time()
            delay = self.effective_request_delay_seconds
            wait = delay - (now - self._last_request_at)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_request_at = asyncio.get_running_loop().time()

    async def _allowed_by_robots(self, url: str) -> bool:
        if not self.settings.respect_robots:
            return True
        parsed = urlparse(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        parser = self._robots_cache.get(origin)
        if parser is None:
            parser = urllib.robotparser.RobotFileParser()
            robots_url = f"{origin}/robots.txt"
            try:
                response = await self.client.get(robots_url, timeout=min(10.0, self.settings.request_timeout_seconds))
                if response.status_code < 400:
                    parser.parse(response.text.splitlines())
                else:
                    parser.parse([])
            except httpx.HTTPError:
                # Network failure is not interpreted as an explicit robots rule.
                parser.parse([])
            self._robots_cache[origin] = parser
        return parser.can_fetch(self.settings.user_agent, url)

    @staticmethod
    def _retry_after_seconds(value: str | None) -> int | None:
        # Kept local to avoid a circular dependency on source_health.
        if not value:
            return None
        value = value.strip()
        if value.isdigit():
            return max(0, int(value))
        try:
            from email.utils import parsedate_to_datetime
            from datetime import timezone

            target = parsedate_to_datetime(value)
            if target.tzinfo is None:
                target = target.replace(tzinfo=timezone.utc)
            return max(0, int((target - datetime.now(timezone.utc)).total_seconds()))
        except (TypeError, ValueError, OverflowError):
            return None

    @staticmethod
    def _looks_like_challenge(response: httpx.Response) -> bool:
        text = response.text[:8000].casefold()
        markers = (
            "captcha",
            "access denied",
            "verify you are human",
            "cloudflare ray id",
            "安全验证",
            "访问过于频繁",
            "人机验证",
        )
        return any(marker in text for marker in markers)

    async def fetch(self, url: str) -> httpx.Response:
        return await self._request("GET", url)

    def claim_known_detail(self, sid: str) -> bool:
        """Priority and ordinary rotation share one existing detail budget.

        Newly discovered IDs always bypass this cap, as before.
        """
        if sid not in self.known_ids:
            return True
        if self.known_detail_requests >= self.known_detail_budget:
            return False
        self.known_detail_requests += 1
        return True

    @contextmanager
    def detail_request(self, sid: str):
        token = detail_request_id.set((self.source, sid))
        try:
            yield
        finally:
            detail_request_id.reset(token)

    async def enrich_in_priority_order(self, function, item_factory, *, limit: int):
        """Finish new IDs before borrowing known-detail slots for rechecks.

        item_factory returns a fresh iterator; only the bounded task window is
        allocated. List walks never enable cooperative rechecks.
        """
        from app.services.bounded_tasks import bounded_map
        try:
            for new_ids in (True, False):
                self.priority_rechecks_ready = not new_ids
                items = (item for item in item_factory()
                         if (item.store_item_id not in self.known_ids) == new_ids)
                async with aclosing(bounded_map(function, items, limit=limit)) as stream:
                    async for item in stream:
                        yield item
        finally:
            self.priority_rechecks_ready = False

    async def fetch_post(self, url: str, json_body: object | None = None) -> httpx.Response:
        return await self._request("POST", url, json_body=json_body)

    async def fetch_detail_for_recheck(self, listing: Any) -> tuple[httpx.Response, CollectedItem]:
        """Default detail-recheck flow for HTML-page sources (tencent, 360).

        Subclasses that expose details behind an API (lenovo) override this so
        the hot/watch recheck lanes share one contract. Returns the raw response
        and a probe ICollectedItem with parse_detail_page-applied fields.
        """
        probe = CollectedItem(
            source=self.source,
            store_item_id=listing.store_item_id,
            name=listing.name or "",
            version_claimed=None,  # Missing response versions are not fresh proof.
        )
        response = await self.fetch(listing.detail_url)
        parsed = self.parse_detail_page(response.text, str(response.url), probe)
        return response, parsed

    async def _request(self, method: str, url: str, *, json_body: object | None = None) -> httpx.Response:
        if self.request_checkpoint is not None:
            await self.request_checkpoint()
        if not await self._allowed_by_robots(url):
            raise SourceHTTPError(
                f"robots.txt disallows fetching {url}",
                kind="robots",
                url=url,
            )
        last_error: Exception | None = None
        for attempt in range(1, self.settings.max_retries + 1):
            await self._throttle()
            try:
                request_started = asyncio.get_running_loop().time()
                response = await self.client.request(method, url, json=json_body)
                self.network_time_seconds += asyncio.get_running_loop().time() - request_started
                status = response.status_code
                retry_after_raw = response.headers.get("retry-after")
                retry_after_seconds = self._retry_after_seconds(retry_after_raw)
                body_hint = response.text[:500] if response.content else None
                if status == 429:
                    SOURCE_HTTP_ERRORS.labels(self.source, "429", "rate_limit").inc()
                    raise SourceHTTPError(
                        f"HTTP 429 from {response.url}; Retry-After={retry_after_raw or 'missing'}",
                        kind="rate_limit",
                        url=str(response.url),
                        status_code=status,
                        retry_after_seconds=retry_after_seconds,
                        retry_after_raw=retry_after_raw,
                        body_hint=body_hint,
                    )
                if status in {401, 403, 451} or self._looks_like_challenge(response):
                    SOURCE_HTTP_ERRORS.labels(self.source, str(status), "blocked").inc()
                    raise SourceHTTPError(
                        f"source access blocked or challenged: HTTP {status} from {response.url}",
                        kind="blocked",
                        url=str(response.url),
                        status_code=status,
                        retry_after_seconds=retry_after_seconds,
                        retry_after_raw=retry_after_raw,
                        body_hint=body_hint,
                    )
                if 500 <= status <= 599:
                    error = SourceHTTPError(
                        f"source server error: HTTP {status} from {response.url}",
                        kind="server_error",
                        url=str(response.url),
                        status_code=status,
                        retry_after_seconds=retry_after_seconds,
                        retry_after_raw=retry_after_raw,
                        body_hint=body_hint,
                    )
                    SOURCE_HTTP_ERRORS.labels(self.source, str(status), "server_error").inc()
                    last_error = error
                    if attempt >= self.settings.max_retries:
                        raise error
                    delay = retry_after_seconds if retry_after_seconds is not None else min(30.0, 2 ** (attempt - 1))
                    await asyncio.sleep(delay + random.random())
                    continue
                if status >= 400:
                    SOURCE_HTTP_ERRORS.labels(self.source, str(status), "client_error").inc()
                    raise SourceHTTPError(
                        f"HTTP {status} from {response.url}",
                        kind="client_error",
                        url=str(response.url),
                        status_code=status,
                        retry_after_seconds=retry_after_seconds,
                        retry_after_raw=retry_after_raw,
                        body_hint=body_hint,
                    )
                return response
            except SourceHTTPError:
                raise
            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                last_error = exc
                if attempt >= self.settings.max_retries:
                    break
                await asyncio.sleep(min(30.0, (2 ** (attempt - 1)) + random.random()))
            except httpx.HTTPError as exc:
                last_error = exc
                if attempt >= self.settings.max_retries:
                    break
                await asyncio.sleep(min(30.0, (2 ** (attempt - 1)) + random.random()))
        raise SourceHTTPError(
            f"failed to fetch {url}: {last_error}",
            kind="timeout" if isinstance(last_error, httpx.TimeoutException) else "server_error",
            url=url,
        )

    @abstractmethod
    async def collect(self) -> list[CollectedItem]:
        raise NotImplementedError
