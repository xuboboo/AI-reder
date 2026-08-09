"""Name-only store search resolvers (360 software library + improved catalog matching)."""
from __future__ import annotations

from datetime import datetime, timezone
from urllib.parse import quote

from dateutil import parser as date_parser

from app.algorithms.evidence import CandidateObservation
from app.algorithms.identity import score_identity
from app.resolvers.base import ResolverContext
from app.services.normalization import clean_text, normalize_name


def _parse_date(value: str | None) -> datetime | None:
    text = clean_text(value)
    if not text:
        return None
    try:
        parsed = date_parser.parse(text)
    except (ValueError, TypeError, OverflowError):
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


class StoreSearchResolver:
    """Online name lookup against 360 software library for pure name-only monitoring.

    Catalog crawl is slow/partial; this gives instant candidates when the user only
    types a Chinese software name (e.g. 酷狗音乐 / 腾讯视频).
    """

    name = "store_search"
    endpoint = "https://bapi.safe.360.cn/soft/search"

    async def supports(self, context: ResolverContext) -> bool:
        source = context.item.source_type.value
        if source not in {"auto", "catalog"}:
            return False
        # Exact winget/github/html refs should not waste a store-search hop.
        if context.item.source_ref and source != "auto":
            return False
        return bool(clean_text(context.item.name))

    async def resolve(self, context: ResolverContext) -> list[CandidateObservation]:
        query = clean_text(context.item.name) or context.item.name
        headers = {
            "User-Agent": context.settings.user_agent,
            "Accept": "application/json,text/plain,*/*",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Referer": "https://baoku.360.cn/",
        }
        try:
            response = await context.client.get(
                self.endpoint,
                params={"keyword": query, "page": 1, "size": 20},
                headers=headers,
            )
            response.raise_for_status()
            payload = response.json()
        except Exception as exc:  # noqa: BLE001 - name-only path must soft-fail
            context.diagnostics.append({"resolver": self.name, "error": str(exc)[:500]})
            return []

        rows = (((payload or {}).get("data") or {}).get("list")) or []
        if not isinstance(rows, list):
            context.diagnostics.append({"resolver": self.name, "error": "unexpected payload shape", "candidates": 0})
            return []

        observations: list[CandidateObservation] = []
        query_norm = normalize_name(query)
        for row in rows[:20]:
            if not isinstance(row, dict):
                continue
            name = clean_text(str(row.get("softname") or "")) or ""
            version = clean_text(str(row.get("version") or "")) or ""
            if not name or not version:
                continue
            # Prefer exact/near name hits; still allow strong fuzzy via identity scorer.
            name_norm = normalize_name(name)
            if query_norm and name_norm and query_norm not in name_norm and name_norm not in query_norm:
                # keep going — identity filter decides
                pass
            soft_id = row.get("softid")
            detail_url = f"https://baoku.360.cn/soft/show/appid/{soft_id}" if soft_id is not None else "https://baoku.360.cn/"
            identity = score_identity(
                context.item.name,
                name,
                context.item.publisher,
                None,
                context.item.official_url,
                detail_url,
            )
            # Name-only UX: accept slightly weaker identity than catalog crawl
            # matches. Short-query containment (微信 matching 企业微信) is a weak
            # signal: require a much higher score for it.
            contained = bool(
                query_norm and name_norm and (query_norm in name_norm or name_norm in query_norm) and query_norm != name_norm
            )
            min_identity = 0.62 if contained and len(query_norm) < 4 else 0.42
            if identity.score < min_identity:
                continue
            # Boost only exact matches, or containment for sufficiently long
            # names; short Chinese names (微信) nest into unrelated software and
            # must keep their raw score.
            if query_norm and name_norm and (
                query_norm == name_norm
                or (len(query_norm) >= 4 and (query_norm in name_norm or name_norm in query_norm))
            ):
                identity_score = max(identity.score, 0.86)
            else:
                identity_score = identity.score
            logo = row.get("logo")
            if isinstance(logo, str) and logo.startswith("//"):
                logo = "https:" + logo
            elif isinstance(logo, str) and logo.startswith("http://"):
                logo = "https://" + logo[len("http://"):]
            observations.append(
                CandidateObservation(
                    source_type="store_search",
                    source_name="360 软件宝库",
                    version=version,
                    source_url=detail_url,
                    observed_name=name,
                    observed_publisher=None,
                    published_at=_parse_date(str(row.get("date") or "") or None),
                    identity_score=identity_score,
                    metadata={
                        "soft_id": soft_id,
                        "size": row.get("size"),
                        "logo": logo,
                        "match_mode": "360_keyword",
                        "identity_reasons": identity.reasons,
                        "query": query,
                    },
                )
            )
        # Deduplicate by normalized version keeping best identity.
        best: dict[str, CandidateObservation] = {}
        for obs in observations:
            key = f"{normalize_name(obs.observed_name or '')}|{obs.version}"
            prev = best.get(key)
            if prev is None or obs.identity_score > prev.identity_score:
                best[key] = obs
        result = sorted(best.values(), key=lambda o: o.identity_score, reverse=True)[:8]
        context.diagnostics.append(
            {
                "resolver": self.name,
                "query": query,
                "raw_hits": len(rows),
                "candidates": len(result),
                "endpoint": self.endpoint,
            }
        )
        return result


# detail URL helper kept simple; baoku paths are stable enough for evidence links.