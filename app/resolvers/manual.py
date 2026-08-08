from __future__ import annotations

from app.algorithms.evidence import CandidateObservation
from app.resolvers.base import ResolverContext


class ManualResolver:
    name = "manual"

    async def supports(self, context: ResolverContext) -> bool:
        return context.item.source_type.value == "manual" and bool(context.item.current_version)

    async def resolve(self, context: ResolverContext) -> list[CandidateObservation]:
        return [
            CandidateObservation(
                source_type="manual",
                source_name="手工基线",
                version=context.item.current_version or "",
                source_url=context.item.official_url,
                observed_name=context.item.name,
                observed_publisher=context.item.publisher,
                identity_score=1.0,
                metadata={"note": "手工版本不会自动发现更新，仅用于基线记录"},
            )
        ]
