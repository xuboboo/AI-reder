from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from typing import Any

NOISE_PATTERNS = [
    r"\b(?:x86|x64|arm64|windows|win|pc)\b|(?:64|32)\s*[-_ ]?\s*bit",
    r"(?:官方正式版|官方版|正式版|最新版|免费版|电脑版|客户端版|客户端|安装版|绿色版|便携版)",
    r"\bv?\d+(?:[._-]\d+){1,5}\b",
]


def clean_text(value: str | None) -> str | None:
    if value is None:
        return None
    value = unicodedata.normalize("NFKC", value)
    value = re.sub(r"\s+", " ", value).strip(" \t\r\n-|_")
    return value or None


CJK_RE = re.compile(r"[\u3400-\u9fff]")


def has_cjk(value: str | None) -> bool:
    """True when the string carries CJK prose characters.

    A real version string never does — their presence means a parser grabbed
    marketing copy instead of a release number.
    """
    return bool(value and CJK_RE.search(value))


def like_escape(value: str) -> str:
    """Escape LIKE wildcards so user input matches literally (use with escape='\\')."""
    return re.sub(r"([\\%_])", r"\\\1", value)


def strip_display_brackets(value: str | None) -> str | None:
    """Drop leading decorative brackets some store detail-page titles carry.

    The list APIs report clean product names (微信); certain detail-page
    titles wrap them in a display bracket (【微信) which, stored verbatim,
    silently breaks exact-name consumers (manual hot lists, dedupe).
    Only LEADING brackets are stripped: closing brackets never occur in this
    catalog, and parentheses inside names are meaningful
    (雷电模拟器5(安卓64位版本)).
    """
    if value is None:
        return None
    text = value.strip().lstrip("【[").strip()
    return text or None


def normalize_name(value: str) -> str:
    text = clean_text(value) or ""
    text = text.casefold()
    for pattern in NOISE_PATTERNS:
        text = re.sub(pattern, " ", text, flags=re.IGNORECASE)
    text = re.sub(r"[^\w\u3400-\u9fff]+", "", text, flags=re.UNICODE)
    return text[:500]


def stable_fingerprint(data: dict[str, Any]) -> str:
    ignored = {"last_seen_at", "fetched_at", "raw_html", "snapshot_path"}
    filtered = {key: value for key, value in data.items() if key not in ignored}
    payload = json.dumps(filtered, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def stable_item_id(source: str, detail_url: str | None, name: str) -> str:
    seed = f"{source}|{detail_url or ''}|{normalize_name(name)}"
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]
