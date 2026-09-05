from __future__ import annotations

import asyncio
import locale
import os
import re
from dataclasses import dataclass

from app.algorithms.evidence import CandidateObservation
from app.algorithms.identity import score_identity
from app.resolvers.base import ResolverContext

VERSION_PATTERNS = [
    re.compile(r"^Version\s*[:：]\s*(.+)$", re.I),
    re.compile(r"^版本\s*[:：]\s*(.+)$"),
]
PUBLISHER_PATTERNS = [
    re.compile(r"^Publisher\s*[:：]\s*(.+)$", re.I),
    re.compile(r"^发布者\s*[:：]\s*(.+)$"),
    re.compile(r"^發行者\s*[:：]\s*(.+)$"),
]
DIVIDER_RE = re.compile(r"^-{3,}(?:\s+-{2,})*$")
# Vendor.Product — must include a letter so bare versions like 1.103.0 are excluded.
PACKAGE_ID_RE = re.compile(r"^(?=.*[A-Za-z])[A-Za-z0-9][A-Za-z0-9_+.-]*\.[A-Za-z0-9_+.-]+$")
VERSION_TOKEN_RE = re.compile(r"^[0-9]+(?:[._-][0-9A-Za-z]+){0,8}$")
SOURCE_TOKENS = {"winget"}


def decode_winget_output(raw: bytes) -> str:
    """Decode WinGet console output without mojibake on Chinese Windows.

    Modern WinGet often emits UTF-8 even on GBK consoles. Prefer a clean UTF-8
    decode when valid; otherwise fall back to locale / legacy Chinese encodings.
    """
    if not raw:
        return ""
    preferred = locale.getpreferredencoding(False) or "utf-8"
    candidates = ["utf-8", preferred, "gbk", "cp936", "gb18030", "utf-16-le"]
    seen: set[str] = set()
    best = ""
    best_score = float("-inf")
    markers = ("Version", "版本", "Publisher", "发布者", "Name", "名称", "Id", "标识", "Source", "源")
    for encoding in candidates:
        key = encoding.casefold()
        if key in seen:
            continue
        seen.add(key)
        try:
            text = raw.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            if key != "utf-8":
                continue
            try:
                text = raw.decode("utf-8", errors="replace")
            except Exception:
                continue
        replacements = text.count("\ufffd")
        cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
        marker_hits = sum(1 for marker in markers if marker in text)
        # UTF-8 with zero replacements and winget markers wins hard.
        score = marker_hits * 1000 + cjk - replacements * 500
        if key == "utf-8" and replacements == 0:
            score += 5000
        if score > best_score:
            best = text
            best_score = score
    return best or raw.decode("utf-8", errors="replace")


@dataclass(slots=True)
class SearchRow:
    name: str
    package_id: str
    version: str | None
    source: str | None


def _pick(mapping: dict[str, str], aliases: list[str]) -> str | None:
    for key, value in mapping.items():
        if any(alias == key or alias in key for alias in aliases):
            return value.strip() or None
    return None


def _parse_tokens_row(tokens: list[str]) -> SearchRow | None:
    """Parse a winget search data row from whitespace tokens.

    Chinese winget often omits the Source column:
      企业微信 Tencent.WeCom 5.0.9.6063
    English usually ends with the source:
      Visual Studio Code Microsoft.VisualStudioCode 1.103.0 winget
    """
    if len(tokens) < 3:
        return None
    source: str | None = None
    body = tokens
    if tokens[-1].casefold() in SOURCE_TOKENS:
        source = tokens[-1]
        body = tokens[:-1]
    if len(body) < 3:
        return None

    # Right edge is almost always Version; package Id sits immediately left of it.
    version_idx = len(body) - 1
    version = body[version_idx]

    package_idx = None
    for idx in range(version_idx - 1, 0, -1):
        if PACKAGE_ID_RE.match(body[idx]):
            package_idx = idx
            break
    if package_idx is None:
        package_idx = version_idx - 1
        if not PACKAGE_ID_RE.match(body[package_idx]) and "." not in body[package_idx]:
            return None

    # Version validation: the right-edge token must look like a version (or an
    # explicit unknown marker). Non-standard market spellings are accepted only
    # when a genuine package id sits to the left, which confirms the right edge
    # really is the Version column rather than a name fragment.
    if not (
        VERSION_TOKEN_RE.match(version)
        or version.casefold() in {"unknown", "未知", "不明"}
    ):
        if not PACKAGE_ID_RE.match(body[package_idx]):
            return None

    package_id = body[package_idx]
    # If extra tokens sit between id and version (rare), keep the declared trailing version.
    name = " ".join(body[:package_idx]).strip()
    if not name or not package_id:
        return None
    return SearchRow(name=name, package_id=package_id, version=version, source=source)


def parse_search_table(output: str) -> list[SearchRow]:
    lines = [line.rstrip() for line in output.replace("\r", "\n").splitlines()]
    divider_index = next((i for i, line in enumerate(lines) if DIVIDER_RE.match(line.strip())), None)
    if divider_index is None or divider_index == 0:
        # Some locales still print a header without a clean divider; try token parse on all lines.
        rows: list[SearchRow] = []
        for line in lines:
            if not line.strip() or line.lstrip().startswith(("-", "=")):
                continue
            # Skip pure header lines.
            headerish = line.casefold()
            if any(h in headerish for h in ("name", "version", "名称", "版本")) and "id" in headerish.replace("标识", "id"):
                continue
            parsed = _parse_tokens_row(line.split())
            if parsed:
                rows.append(parsed)
        return rows

    header = lines[divider_index - 1]
    matches = list(re.finditer(r"\S+", header))
    spans = [(m.start(), matches[i + 1].start() if i + 1 < len(matches) else None) for i, m in enumerate(matches)]
    headers = [header[start:end].strip().casefold() for start, end in spans]
    rows = []
    for line in lines[divider_index + 1 :]:
        if not line.strip() or line.lstrip().startswith(("-", "=")):
            continue
        # Prefer token parsing: fixed-width columns break when Source is absent
        # or when package ids abut the version column.
        token_row = _parse_tokens_row(line.split())
        if token_row:
            rows.append(token_row)
            continue
        values = [line[start:end].strip() for start, end in spans]
        mapping = dict(zip(headers, values, strict=False))
        name = _pick(mapping, ["name", "名称", "名稱", "nom"])
        package_id = _pick(mapping, ["id", "标识", "識別碼", "kennung", "identifiant"])
        version = _pick(mapping, ["version", "版本"])
        source = _pick(mapping, ["source", "源", "来源", "來源", "quelle"])
        if name and package_id:
            rows.append(SearchRow(name=name, package_id=package_id, version=version, source=source))
    return rows


class WinGetResolver:
    name = "winget"

    async def supports(self, context: ResolverContext) -> bool:
        # auto: name-only library items still try WinGet / Store catalogs on Windows workers.
        return context.item.source_type.value in {"auto", "winget"} and bool(
            context.item.source_ref or context.item.name
        )

    def _default_source(self, context: ResolverContext) -> str:
        return "winget"

    async def _run(self, context: ResolverContext, *args: str) -> str:
        cmd = [context.settings.winget_path, *args, "--accept-source-agreements", "--disable-interactivity"]
        env = os.environ.copy()
        env.setdefault("PYTHONIOENCODING", "utf-8")
        try:
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
        except FileNotFoundError as exc:
            raise RuntimeError("当前 Worker 未安装 WinGet；请把 Windows Worker 部署到 Windows 节点") from exc
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=context.settings.resolver_timeout_seconds)
        except (asyncio.TimeoutError, TimeoutError):
            # Kill the child so a timed-out winget cannot keep the pipes busy.
            process.kill()
            await process.communicate()
            raise RuntimeError("WinGet 执行超时") from None
        text = decode_winget_output(stdout)
        if process.returncode:
            raise RuntimeError((decode_winget_output(stderr) or text)[:2000])
        return text

    async def _resolve_exact(self, context: ResolverContext, package_id: str, source: str) -> list[CandidateObservation]:
        text = await self._run(context, "show", "--id", package_id, "--exact", "--source", source)
        version = ""
        publisher = context.item.publisher
        for line in text.splitlines():
            value = line.strip()
            for pattern in VERSION_PATTERNS:
                match = pattern.match(value)
                if match:
                    version = match.group(1).strip()
            for pattern in PUBLISHER_PATTERNS:
                match = pattern.match(value)
                if match:
                    publisher = match.group(1).strip()
        if not version:
            raise RuntimeError("无法从 winget show 输出中解析版本")
        context.diagnostics.append({"resolver": self.name, "mode": "exact", "package_id": package_id, "source": source})
        return [
            CandidateObservation(
                source_type="winget",
                source_name="WinGet",
                version=version,
                source_url=None,
                observed_name=context.item.name,
                observed_publisher=publisher,
                identity_score=0.96,
                metadata={
                    "package_id": package_id,
                    "source": source,
                    "match_mode": "exact",
                    "raw_excerpt": text[:4000],
                },
            )
        ]

    async def _resolve_name_search(self, context: ResolverContext, source: str) -> list[CandidateObservation]:
        # Prefer query search: Chinese package names are often indexed under query, not --name only.
        text = await self._run(context, "search", "--query", context.item.name, "--source", source, "--count", "20")
        rows = parse_search_table(text)
        if not rows:
            text = await self._run(context, "search", "--name", context.item.name, "--source", source, "--count", "20")
            rows = parse_search_table(text)
        observations: list[CandidateObservation] = []
        for row in rows:
            if not row.version or row.version.casefold() in {"unknown", "未知", "不明"}:
                continue
            detail_url = None
            identity = score_identity(
                context.item.name,
                row.name,
                context.item.publisher,
                None,
                context.item.official_url,
                detail_url,
            )
            if identity.score < 0.55:
                continue
            observations.append(
                CandidateObservation(
                    source_type="winget",
                    source_name="WinGet",
                    version=row.version,
                    source_url=detail_url,
                    observed_name=row.name,
                    identity_score=identity.score,
                    metadata={
                        "package_id": row.package_id,
                        "source": source,
                        "match_mode": "name_search",
                        "identity_reasons": identity.reasons,
                    },
                )
            )
        context.diagnostics.append(
            {
                "resolver": self.name,
                "mode": "name_search",
                "query": context.item.name,
                "source": source,
                "candidates": len(observations),
                "parsed_rows": len(rows),
            }
        )
        return observations

    async def resolve(self, context: ResolverContext) -> list[CandidateObservation]:
        sources = ["winget"]

        if context.item.source_ref:
            package_id = str(context.item.source_ref).strip()
            errors: list[str] = []
            for source in sources:
                try:
                    return await self._resolve_exact(context, package_id, source)
                except Exception as exc:  # noqa: BLE001 - try next source catalog
                    errors.append(f"{source}: {exc}")
            raise RuntimeError("; ".join(errors) or "winget show 失败")

        observations: list[CandidateObservation] = []
        for source in sources:
            try:
                observations.extend(await self._resolve_name_search(context, source))
            except Exception as exc:  # noqa: BLE001 - auto should keep probing other sources
                context.diagnostics.append({"resolver": self.name, "source": source, "error": str(exc)[:500]})
                if context.item.source_type.value != "auto":
                    raise
        return observations
