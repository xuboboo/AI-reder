from __future__ import annotations

from sqlalchemy import or_, select

from app.algorithms.evidence import CandidateObservation
from app.algorithms.identity import score_identity
from app.models import StoreListing
from app.resolvers.base import ResolverContext
from app.services.normalization import normalize_name, like_escape
from app.source_registry import ACTIVE_SOURCE_KEYS


class CatalogResolver:
    name = "catalog"

    async def supports(self, context: ResolverContext) -> bool:
        return context.item.source_type.value in {"auto", "catalog"}

    async def resolve(self, context: ResolverContext) -> list[CandidateObservation]:
        raw_name = (context.item.name or "").strip()
        normalized = normalize_name(raw_name)
        aliases = [normalize_name(a) for a in (context.item.aliases or []) if a]
        name_keys = [value for value in [normalized, *aliases] if value]
        patterns = list(dict.fromkeys([f"%{key}%" for key in name_keys] + ([f"%{raw_name}%"] if raw_name else [])))

        filters = [
            StoreListing.source.in_(ACTIVE_SOURCE_KEYS),
            StoreListing.is_active.is_(True),
            StoreListing.version_claimed.is_not(None),
        ]
        match_clauses = []
        for key in name_keys:
            match_clauses.append(StoreListing.normalized_name == key)
            match_clauses.append(StoreListing.normalized_name.ilike(f"%{like_escape(key)}%", escape="\\"))
        if raw_name:
            match_clauses.append(StoreListing.name.ilike(f"%{like_escape(raw_name)}%", escape="\\"))
        if not match_clauses:
            context.diagnostics.append({"resolver": self.name, "candidates": 0, "scanned": 0})
            return []

        statement = (
            select(StoreListing)
            .where(*filters, or_(*match_clauses))
            .order_by(StoreListing.last_seen_at.desc())
            .limit(40)
        )
        rows = list((await context.session.scalars(statement)).all())
        result: list[CandidateObservation] = []
        for row in rows:
            identity = score_identity(
                context.item.name,
                row.name,
                context.item.publisher,
                row.publisher_claimed,
                context.item.official_url,
                row.detail_url,
            )
            # Name-only monitoring: accept slightly lower identity when normalized
            # names nest. Nested containment (query "微信" hitting "企业微信") is
            # only meaningful for sufficiently long names — short Chinese names
            # nest into almost everything and must not lower the bar.
            row_norm = row.normalized_name or normalize_name(row.name)
            nested = bool(
                normalized
                and row_norm
                and len(normalized) >= 4
                and (normalized in row_norm or row_norm in normalized)
            )
            min_identity = 0.62 if nested else 0.48
            if identity.score < min_identity:
                continue
            # Nested matches keep their raw score — never boost them to
            # near-verified: a "微信" match on "企业微信" is not identity proof.
            identity_score = identity.score
            if row.software_id and identity_score >= 0.78:
                source_type = "catalog_verified"
            else:
                source_type = "catalog"
            result.append(
                CandidateObservation(
                    source_type=source_type,
                    source_name=row.source,
                    version=row.version_claimed or "",
                    source_url=row.detail_url,
                    observed_name=row.name,
                    observed_publisher=row.publisher_claimed,
                    published_at=row.store_date,
                    fetched_at=row.last_seen_at,
                    identity_score=identity_score,
                    metadata={
                        "store_item_id": row.store_item_id,
                        "software_id": row.software_id,
                        "identity_reasons": identity.reasons,
                        "category": row.category,
                        "match_patterns": patterns[:5],
                    },
                )
            )
        context.diagnostics.append({"resolver": self.name, "candidates": len(result), "scanned": len(rows)})
        return result