from __future__ import annotations

import re
from dataclasses import dataclass
from functools import total_ordering
from typing import Any

from packaging.version import InvalidVersion, Version

PREFIX_RE = re.compile(r"^(?:version|ver|release|build|v)\s*[:#-]?\s*", re.I)
SPACE_RE = re.compile(r"\s+")
TOKEN_RE = re.compile(r"\d+|[a-zA-Z]+")


def clean_version(value: str | None) -> str | None:
    if value is None:
        return None
    text = SPACE_RE.sub(" ", str(value).strip())
    text = PREFIX_RE.sub("", text).strip()
    # Prefixes can be nested (for example "Version: v1.2.3").
    text = re.sub(r"^[vV](?=\d)", "", text).strip()
    text = text.strip("()[]{}")
    if not text or text.casefold() in {"unknown", "未知", "n/a", "none", "latest"}:
        return None
    return text[:200]


def normalize_version(value: str | None) -> str | None:
    text = clean_version(value)
    if not text:
        return None
    try:
        return str(Version(text))
    except InvalidVersion:
        normalized = re.sub(r"[^0-9A-Za-z.+_-]+", ".", text).strip(".")
        return normalized.casefold() or None


def is_prerelease(value: str | None) -> bool:
    text = clean_version(value)
    if not text:
        return False
    try:
        return Version(text).is_prerelease
    except InvalidVersion:
        return bool(re.search(r"(?:alpha|beta|preview|pre|rc|dev|nightly|canary)", text, re.I))


def _truncation_equivalent(left: tuple[int, ...], right: tuple[int, ...]) -> bool:
    """True when one release is the other written at lower precision.

    Store pages mix shorthand and full build numbers (4.34 vs 4.34.0.8979);
    treat them as the same release so format reshuffles never fire a bogus
    version update. Only when the shorter form ends in a non-zero component
    and the longer form's first extra component is 0 (extra segments are zero
    padding / build segments) — 1.0 -> 1.0.1 keeps counting as a real update.
    """
    short, long = (left, right) if len(left) <= len(right) else (right, left)
    if len(short) >= len(long) or short[-1] == 0:
        return False
    if short != long[: len(short)]:
        return False
    return long[len(short)] == 0


@total_ordering
@dataclass(frozen=True)
class ComparableVersion:
    raw: str

    def _key(self) -> tuple[Any, ...]:
        text = clean_version(self.raw) or ""
        try:
            # Delegate ordering to packaging itself. It already treats 8.3 and
            # 8.3.0.0 as the same version (trailing zero release segments are
            # padding, so list-page shorthand vs full build number is never an
            # "update"), and it is the only correct source of truth for the
            # pre/post/dev/local components.
            #
            # A hand-rolled component tuple used to stand here and got three
            # things wrong: `pre or ()` sorted a pre-release ABOVE its final
            # release (1.0 < 1.0a1, so an rc looked like an upgrade and the
            # real release that followed did not), while a bare `post`/`dev`
            # None and a string `local` are not orderable against an int/tuple
            # at all — comparing 2.3 with 2.3-1 (packaging normalizes that to
            # 2.3.post1, exactly how store pages and GitHub tags spell it)
            # raised TypeError straight out of the upsert, which failed the
            # whole crawl run and degraded source health.
            return (2, Version(text))
        except InvalidVersion:
            tokens: list[tuple[int, Any]] = []
            for token in TOKEN_RE.findall(text.casefold()):
                tokens.append((1, int(token)) if token.isdigit() else (0, token))
            while len(tokens) > 1 and tokens[-1] == (1, 0):
                tokens = tokens[:-1]
            return (1, tuple(tokens), text.casefold())

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, ComparableVersion):
            return NotImplemented
        return self._key() < other._key()

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, ComparableVersion):
            return False
        return self._key() == other._key()


def version_is_newer(candidate: str | None, current: str | None) -> bool:
    candidate_clean = clean_version(candidate)
    current_clean = clean_version(current)
    if not candidate_clean:
        return False
    if not current_clean:
        return True
    # Format reshuffles between shorthand and full build numbers (4.34 vs
    # 4.34.0.8979) describe the same release in either direction — never an
    # update, even though the padded numeric comparison would say otherwise.
    # Use the untrimmed release: trimming would collapse 1.0 to (1,) and make
    # 1.0 -> 1.0.1 look like a shorthand pair.
    try:
        cand_release: tuple[int, ...] = Version(candidate_clean).release
        curr_release: tuple[int, ...] = Version(current_clean).release
    except InvalidVersion:
        cand_release = curr_release = ()
    if _truncation_equivalent(cand_release, curr_release):
        return False
    return ComparableVersion(candidate_clean) > ComparableVersion(current_clean)