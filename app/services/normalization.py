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


def like_escape(value: str) -> str:
    """Escape LIKE wildcards so user input matches literally (use with escape='\\')."""
    return re.sub(r"([\\%_])", r"\\\1", value)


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
