from __future__ import annotations

import hashlib
from urllib.parse import urlparse

import regex
from bs4 import BeautifulSoup

from app.algorithms.evidence import CandidateObservation
from app.resolvers.base import ResolverContext
from app.services.url_safety import safe_get


def _same_origin(a: str, b: str) -> bool:
    """True when both URLs share scheme+host (prefix tricks like
    https://official.example.com.evil.com no longer pass)."""
    try:
        pa, pb = urlparse(a), urlparse(b)
    except ValueError:
        return False
    if pa.scheme != pb.scheme or not pa.hostname or not pb.hostname:
        return False
    return pa.hostname.lower() == pb.hostname.lower()


def version_from_match(match: "regex.Match") -> str:
    """Version text from a user regex match: capture group 1 when present,
    otherwise the version-shaped token carved out of the whole-match text
    (a no-capture-group pattern matches the whole phrase like
    "Version: 1.2.3 build 4"; storing that prose as the version is wrong)."""
    if match.lastindex:
        return match.group(1)
    shaped = regex.search(r"[0-9]+(?:[._-][0-9A-Za-z]+){0,8}", match.group(0), timeout=1.0)
    return shaped.group(0) if shaped else match.group(0)


class HtmlResolver:
    name = "html"

    async def supports(self, context: ResolverContext) -> bool:
        return context.item.source_type.value == "html" and bool(context.item.source_ref)

    async def resolve(self, context: ResolverContext) -> list[CandidateObservation]:
        url = str(context.item.source_ref)
        response = await safe_get(context.client, url, allowed_ports=set(context.settings.custom_source_allowed_ports), allow_private_networks=context.settings.allow_private_source_urls, max_response_bytes=context.settings.resolver_max_response_bytes)
        response.raise_for_status()
        if len(response.content) > context.settings.resolver_max_response_bytes:
            raise ValueError("HTML 响应超过大小限制")
        config = context.item.source_config or {}
        soup = BeautifulSoup(response.text, "lxml")
        text = ""
        if config.get("css_selector"):
            node = soup.select_one(str(config["css_selector"]))
            if node:
                text = node.get_text(" ", strip=True)
        if not text:
            text = soup.get_text(" ", strip=True)
        pattern = str(config.get("version_regex") or r"(?i)(?:version|版本|v)\s*[:：]?\s*([0-9]+(?:[._-][0-9A-Za-z]+){1,6})")
        if len(pattern) > 256:
            raise ValueError("version_regex 过长（上限 256 字符）")
        # regex with timeout protects the worker loop from catastrophic
        # backtracking on user-supplied patterns.
        match = regex.search(pattern, text, timeout=1.0)
        if not match:
            raise RuntimeError("无法从 HTML 中提取版本；请配置 css_selector 或 version_regex")
        version = version_from_match(match)
        return [
            CandidateObservation(
                source_type="html",
                source_name=str(config.get("source_name") or "自定义 HTML 页面"),
                version=version,
                source_url=url,
                observed_name=context.item.name,
                observed_publisher=context.item.publisher,
                identity_score=(
                    0.82
                    if context.item.official_url
                    and _same_origin(url, context.item.official_url)
                    else 0.65
                ),
                metadata={"css_selector": config.get("css_selector"), "version_regex": pattern},
                content_sha256=hashlib.sha256(response.content).hexdigest(),
            )
        ]
