from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from urllib.parse import urlparse

from app.algorithms.evidence import CandidateObservation
from app.algorithms.identity import score_identity
from app.resolvers.base import ResolverContext

REPO_RE = re.compile(r"^(?:https?://github\.com/)?([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git|/.*)?$")


def parse_repo(value: str | None) -> str | None:
    if not value:
        return None
    text = value.strip()
    match = REPO_RE.match(text)
    return f"{match.group(1)}/{match.group(2)}" if match else None


class GitHubReleaseResolver:
    name = "github"

    async def supports(self, context: ResolverContext) -> bool:
        return bool(self._repo(context))

    def _repo(self, context: ResolverContext) -> str | None:
        if context.item.source_type.value == "github":
            return parse_repo(context.item.source_ref)
        return parse_repo(context.item.source_ref) or parse_repo(context.item.official_url)

    async def resolve(self, context: ResolverContext) -> list[CandidateObservation]:
        repo = self._repo(context)
        if not repo:
            return []
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if context.settings.github_token:
            headers["Authorization"] = f"Bearer {context.settings.github_token}"
        url = f"https://api.github.com/repos/{repo}/releases/latest"
        response = await context.client.get(url, headers=headers)
        if response.status_code == 404:
            # Repos that only publish prereleases have no "latest" release.
            # Fall back to the newest entry of /releases so the evidence path
            # still works (the channel/prerelease flag carries through and
            # stable-mode fusion filters it if it really is a prerelease).
            fallback_url = f"https://api.github.com/repos/{repo}/releases?per_page=1"
            fallback = await context.client.get(fallback_url, headers=headers)
            if fallback.status_code == 200:
                releases = fallback.json()
                if releases:
                    context.diagnostics.append({"resolver": self.name, "repo": repo, "fallback": "releases_list"})
                    return [self._observation(context, repo, releases[0], fallback.content)]
            context.diagnostics.append(
                {"resolver": self.name, "repo": repo, "status": 404, "fallback_status": fallback.status_code, "message": "没有 latest release"}
            )
            return []
        if response.status_code in (403, 429):
            reset = response.headers.get("x-ratelimit-reset")
            reset_text = ""
            try:
                reset_text = datetime.fromtimestamp(int(reset), tz=timezone.utc).isoformat()
            except (TypeError, ValueError, OSError, OverflowError):
                reset_text = ""
            raise RuntimeError("GitHub API 限流" + (f"（重置于 {reset_text}）" if reset_text else ""))
        response.raise_for_status()
        context.diagnostics.append({"resolver": self.name, "repo": repo, "status": response.status_code, "etag": response.headers.get("etag")})
        return [self._observation(context, repo, response.json(), response.content)]

    def _observation(self, context: ResolverContext, repo: str, data: dict, content: bytes) -> CandidateObservation:
        version = str(data.get("tag_name") or data.get("name") or "").strip()
        if not version:
            raise RuntimeError("GitHub release 缺少 tag_name/name")
        repo_name = repo.split("/", 1)[1]
        identity = score_identity(context.item.name, repo_name, context.item.publisher, repo.split("/", 1)[0], context.item.official_url, data.get("html_url"))
        published = data.get("published_at") or data.get("created_at")
        published_at = datetime.fromisoformat(published.replace("Z", "+00:00")) if published else None
        return CandidateObservation(
            source_type="github_release",
            source_name=f"GitHub · {repo}",
            version=version,
            source_url=data.get("html_url"),
            observed_name=repo_name,
            observed_publisher=repo.split("/", 1)[0],
            published_at=published_at,
            identity_score=max(identity.score, 0.72 if context.item.source_type.value == "github" else identity.score),
            channel="prerelease" if data.get("prerelease") else "stable",
            metadata={
                "repo": repo,
                "release_id": data.get("id"),
                "release_name": data.get("name"),
                "draft": data.get("draft", False),
                "prerelease": data.get("prerelease", False),
                "assets": [
                    {"name": asset.get("name"), "url": asset.get("browser_download_url"), "size": asset.get("size"), "digest": asset.get("digest")}
                    for asset in data.get("assets", [])[:30]
                ],
                "identity_reasons": identity.reasons,
            },
            content_sha256=hashlib.sha256(content).hexdigest(),
        )
