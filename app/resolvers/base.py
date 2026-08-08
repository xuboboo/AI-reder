from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.algorithms.evidence import CandidateObservation
from app.config import Settings
from app.models import SoftwareLibraryItem


@dataclass(slots=True)
class ResolverContext:
    session: AsyncSession
    settings: Settings
    client: httpx.AsyncClient
    item: SoftwareLibraryItem
    diagnostics: list[dict[str, object]] = field(default_factory=list)
    allow_discovery: bool = False


class VersionResolver(Protocol):
    name: str

    async def supports(self, context: ResolverContext) -> bool: ...

    async def resolve(self, context: ResolverContext) -> list[CandidateObservation]: ...
