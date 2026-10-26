from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Any

from app.algorithms.evidence import CandidateObservation
from app.algorithms.identity import domain_of
from app.resolvers.base import ResolverContext
from app.services.url_safety import safe_get


def get_path(data: Any, path: str) -> Any:
    current = data
    for token in [part for part in path.replace("[", ".").replace("]", "").split(".") if part]:
        if isinstance(current, list):
            current = current[int(token)]
        elif isinstance(current, dict):
            current = current[token]
        else:
            raise KeyError(token)
    return current


class JsonEndpointResolver:
    name = "json"

    async def supports(self, context: ResolverContext) -> bool:
        return context.item.source_type.value == "json" and bool(context.item.source_ref)

    async def resolve(self, context: ResolverContext) -> list[CandidateObservation]:
        url = str(context.item.source_ref)
        response = await safe_get(context.client, url, headers={"Accept": "application/json"}, allowed_ports=set(context.settings.custom_source_allowed_ports), allow_private_networks=context.settings.allow_private_source_urls, max_response_bytes=context.settings.resolver_max_response_bytes)
        response.raise_for_status()
        if len(response.content) > context.settings.resolver_max_response_bytes:
            raise ValueError("JSON 更新响应超过大小限制")
        data = response.json()
        config = context.item.source_config or {}
        version_path = str(config.get("version_path") or "version")
        version = str(get_path(data, version_path)).strip()
        date_value = None
        if config.get("published_at_path"):
            date_value = get_path(data, str(config["published_at_path"]))
        published_at = None
        if date_value:
            try:
                published_at = datetime.fromisoformat(str(date_value).replace("Z", "+00:00"))
            except ValueError:
                pass
        detail_url = url
        if config.get("detail_url_path"):
            try:
                detail_url = str(get_path(data, str(config["detail_url_path"])))
            except (KeyError, IndexError, TypeError, ValueError):
                pass
        context.diagnostics.append({"resolver": self.name, "url": url, "version_path": version_path})
        # Trust is config-driven, but not unconditional: full marks only when
        # the endpoint host matches the item's official domain (or no official
        # domain is configured). A mismatched host keeps a high-but-not-perfect
        # score so a misconfigured endpoint cannot masquerade as an official
        # channel with the same weight as a same-domain one.
        official = domain_of(context.item.official_url)
        if official:
            endpoint_host = domain_of(url)
            identity_score = 0.98 if endpoint_host == official or endpoint_host.endswith("." + official) else 0.80
        else:
            identity_score = 0.98
        return [
            CandidateObservation(
                source_type="official_json",
                source_name=str(config.get("source_name") or "官方 JSON 更新端点"),
                version=version,
                source_url=detail_url,
                observed_name=context.item.name,
                observed_publisher=context.item.publisher,
                published_at=published_at,
                identity_score=identity_score,
                channel=str(config.get("channel") or "stable"),
                metadata={"endpoint": url, "version_path": version_path},
                content_sha256=hashlib.sha256(response.content).hexdigest(),
            )
        ]
