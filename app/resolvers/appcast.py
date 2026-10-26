from __future__ import annotations

import hashlib
from datetime import datetime
from email.utils import parsedate_to_datetime

from lxml import etree

from app.algorithms.evidence import CandidateObservation
from app.algorithms.identity import domain_of
from app.resolvers.base import ResolverContext
from app.services.url_safety import safe_get

SPARKLE_NS = "http://www.andymatuschak.org/xml-namespaces/sparkle"


def _appcast_identity(context: ResolverContext, feed_url: str) -> float:
    """Full marks only when the feed host matches the item's official domain
    (or no official domain is configured to compare against). Sparkle feeds
    are frequently hosted on CDNs / project pages, so a mismatched host keeps
    a high-but-not-perfect score instead of the unconditional 0.97."""
    official = domain_of(context.item.official_url)
    if not official:
        return 0.97
    feed_host = domain_of(feed_url)
    return 0.97 if feed_host == official or feed_host.endswith("." + official) else 0.80


class AppcastResolver:
    name = "appcast"

    async def supports(self, context: ResolverContext) -> bool:
        return context.item.source_type.value == "appcast" and bool(context.item.source_ref)

    async def resolve(self, context: ResolverContext) -> list[CandidateObservation]:
        url = str(context.item.source_ref)
        response = await safe_get(context.client, url, allowed_ports=set(context.settings.custom_source_allowed_ports), allow_private_networks=context.settings.allow_private_source_urls, max_response_bytes=context.settings.resolver_max_response_bytes)
        response.raise_for_status()
        if len(response.content) > context.settings.resolver_max_response_bytes:
            raise ValueError("Appcast 响应超过大小限制")
        root = etree.fromstring(response.content, parser=etree.XMLParser(resolve_entities=False, no_network=True, recover=True))
        identity_score = _appcast_identity(context, url)
        result: list[CandidateObservation] = []
        for item in root.xpath("//*[local-name()='item']")[:50]:
            enclosure = item.xpath("./*[local-name()='enclosure']")
            enclosure = enclosure[0] if enclosure else None
            attrs = enclosure.attrib if enclosure is not None else {}
            version = attrs.get(f"{{{SPARKLE_NS}}}shortVersionString") or attrs.get(f"{{{SPARKLE_NS}}}version")
            if not version:
                version_nodes = item.xpath("./*[local-name()='version']/text()")
                version = version_nodes[0].strip() if version_nodes else ""
            if not version:
                continue
            pub_nodes = item.xpath("./*[local-name()='pubDate']/text()")
            published_at = None
            if pub_nodes:
                try:
                    published_at = parsedate_to_datetime(pub_nodes[0])
                except (TypeError, ValueError):
                    pass
            title_nodes = item.xpath("./*[local-name()='title']/text()")
            result.append(
                CandidateObservation(
                    source_type="official_appcast",
                    source_name="官方 Appcast",
                    version=version,
                    source_url=attrs.get("url") or url,
                    observed_name=title_nodes[0].strip() if title_nodes else context.item.name,
                    observed_publisher=context.item.publisher,
                    published_at=published_at,
                    identity_score=identity_score,
                    metadata={"feed_url": url, "download_url": attrs.get("url"), "signature": attrs.get(f"{{{SPARKLE_NS}}}edSignature")},
                    content_sha256=hashlib.sha256(response.content).hexdigest(),
                )
            )
        context.diagnostics.append({"resolver": self.name, "candidates": len(result), "url": url})
        return result
