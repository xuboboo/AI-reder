from __future__ import annotations

import logging

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.algorithms.evidence import CandidateObservation, FusionResult, fuse_observations
from app.config import Settings
from app.models import SoftwareLibraryItem
from app.resolvers.appcast import AppcastResolver
from app.resolvers.base import ResolverContext
from app.resolvers.catalog import CatalogResolver
from app.resolvers.github import GitHubReleaseResolver
from app.resolvers.github_discovery import GitHubDiscoveryResolver
from app.resolvers.html import HtmlResolver
from app.resolvers.manual import ManualResolver
from app.resolvers.jsonfeed import JsonEndpointResolver
from app.resolvers.store_search import StoreSearchResolver
from app.resolvers.winget import WinGetResolver
from app.services.url_safety import PublicNetworkTransport

logger = logging.getLogger(__name__)
# Order: explicit feeds first, then local catalog, online store name search, winget, github discovery.
RESOLVERS = [
    JsonEndpointResolver(),
    AppcastResolver(),
    GitHubReleaseResolver(),
    CatalogResolver(),
    StoreSearchResolver(),
    WinGetResolver(),
    HtmlResolver(),
    ManualResolver(),
    GitHubDiscoveryResolver(),
]


async def resolve_latest_version(session: AsyncSession, settings: Settings, item: SoftwareLibraryItem, *, allow_discovery: bool = False) -> tuple[FusionResult, list[dict[str, object]]]:
    limits = httpx.Limits(max_connections=max(20, settings.worker_concurrency * 4), max_keepalive_connections=max(10, settings.worker_concurrency * 2))
    timeout = httpx.Timeout(settings.resolver_timeout_seconds)
    diagnostics: list[dict[str, object]] = []
    observations: list[CandidateObservation] = []
    transport = PublicNetworkTransport(limits=limits, allow_private_networks=settings.allow_private_source_urls)
    async with httpx.AsyncClient(timeout=timeout, transport=transport, trust_env=False, follow_redirects=True, headers={"User-Agent": settings.user_agent}) as client:
        context = ResolverContext(session=session, settings=settings, client=client, item=item, diagnostics=diagnostics, allow_discovery=allow_discovery)
        for resolver in RESOLVERS:
            if not await resolver.supports(context):
                continue
            try:
                observations.extend(await resolver.resolve(context))
            except Exception as exc:
                # Keep walking the remaining resolvers even for explicit-source
                # items: a transient failure of the configured feed must not
                # blind the check entirely when another supporting resolver can
                # still contribute evidence. Fusion's credibility floor and
                # identity scoring filter out noise from fallback sources.
                logger.warning("resolver failed resolver=%s item=%s error=%s", resolver.name, item.id, exc)
                diagnostics.append({"resolver": resolver.name, "error": str(exc)[:1000]})
    return fuse_observations(observations, stable_only=item.version_channel == "stable"), diagnostics
