from __future__ import annotations

import hashlib
from datetime import datetime

from app.algorithms.evidence import CandidateObservation
from app.algorithms.identity import score_identity
from app.resolvers.base import ResolverContext


class GitHubDiscoveryResolver:
    """On-demand repository discovery for name-only searches.

    Discovered repositories are deliberately scored below an explicitly configured
    official repository. Discovery is a candidate generator, not an officiality claim.
    """

    name = "github_discovery"

    async def supports(self, context: ResolverContext) -> bool:
        return bool(
            context.allow_discovery
            and context.settings.github_discovery_enabled
            and context.item.source_type.value == "auto"
            and context.item.name
        )

    async def resolve(self, context: ResolverContext) -> list[CandidateObservation]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if context.settings.github_token:
            headers["Authorization"] = f"Bearer {context.settings.github_token}"
        response = await context.client.get(
            "https://api.github.com/search/repositories",
            headers=headers,
            params={
                "q": f'{context.item.name} in:name archived:false',
                "sort": "stars",
                "order": "desc",
                "per_page": max(1, min(context.settings.github_discovery_max_candidates, 10)),
            },
        )
        if response.status_code in {403, 429}:
            context.diagnostics.append(
                {
                    "resolver": self.name,
                    "status": response.status_code,
                    "message": "GitHub 搜索限流；配置 GITHUB_TOKEN 可提高额度",
                    "rate_remaining": response.headers.get("x-ratelimit-remaining"),
                }
            )
            return []
        response.raise_for_status()
        repos = response.json().get("items", [])
        results: list[CandidateObservation] = []
        for repo in repos:
            full_name = str(repo.get("full_name") or "")
            if not full_name:
                continue
            owner = str((repo.get("owner") or {}).get("login") or "")
            homepage = repo.get("homepage") or repo.get("html_url")
            identity = score_identity(
                context.item.name,
                str(repo.get("name") or full_name.split("/", 1)[-1]),
                context.item.publisher,
                owner,
                context.item.official_url,
                homepage,
            )
            if identity.score < 0.58:
                continue
            release = await context.client.get(
                f"https://api.github.com/repos/{full_name}/releases/latest",
                headers=headers,
            )
            if release.status_code == 404:
                continue
            if release.status_code in {403, 429}:
                break
            release.raise_for_status()
            data = release.json()
            version = str(data.get("tag_name") or data.get("name") or "").strip()
            if not version:
                continue
            published = data.get("published_at") or data.get("created_at")
            published_at = datetime.fromisoformat(published.replace("Z", "+00:00")) if published else None
            results.append(
                CandidateObservation(
                    source_type="github_candidate",
                    source_name=f"GitHub 候选 · {full_name}",
                    version=version,
                    source_url=data.get("html_url"),
                    observed_name=str(repo.get("name") or ""),
                    observed_publisher=owner,
                    published_at=published_at,
                    identity_score=identity.score,
                    channel="prerelease" if data.get("prerelease") else "stable",
                    metadata={
                        "repo": full_name,
                        "discovered": True,
                        "officiality": "candidate_only",
                        "stars": repo.get("stargazers_count"),
                        "homepage": repo.get("homepage"),
                        "identity_reasons": identity.reasons,
                    },
                    content_sha256=hashlib.sha256(release.content).hexdigest(),
                )
            )
        context.diagnostics.append(
            {
                "resolver": self.name,
                "repositories_scanned": len(repos),
                "release_candidates": len(results),
                "rate_remaining": response.headers.get("x-ratelimit-remaining"),
            }
        )
        return results
