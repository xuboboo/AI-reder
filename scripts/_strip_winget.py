"""Strip Microsoft Store support from winget.py; move decode_winget_output in."""
import io

path = "app/resolvers/winget.py"
src = io.open(path, encoding="utf-8").read()

def sub(old, new, label):
    n = src.count(old)
    assert n >= 1, f"{label}: {n}"
    return src.replace(old, new, 1)

# 1) imports: drop msstore import, add locale
src = sub(
    "import asyncio\nimport os\nimport re\nfrom dataclasses import dataclass\n\nfrom app.algorithms.evidence import CandidateObservation\nfrom app.algorithms.identity import score_identity\nfrom app.collectors.msstore import decode_winget_output\nfrom app.resolvers.base import ResolverContext",
    "import asyncio\nimport locale\nimport os\nimport re\nfrom dataclasses import dataclass\n\nfrom app.algorithms.evidence import CandidateObservation\nfrom app.algorithms.identity import score_identity\nfrom app.resolvers.base import ResolverContext",
    "imports",
)

# 2) inline decode_winget_output (moved from app.collectors.msstore)
src = sub(
    'SOURCE_TOKENS = {"winget", "msstore"}',
    '''SOURCE_TOKENS = {"winget"}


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
        replacements = text.count("\\ufffd")
        cjk = sum(1 for ch in text if "\\u4e00" <= ch <= "\\u9fff")
        marker_hits = sum(1 for marker in markers if marker in text)
        # UTF-8 with zero replacements and winget markers wins hard.
        score = marker_hits * 1000 + cjk - replacements * 500
        if key == "utf-8" and replacements == 0:
            score += 5000
        if score > best_score:
            best = text
            best_score = score
    return best or raw.decode("utf-8", errors="replace")''',
    "decode fn",
)

# 3) supports: drop msstore source type
src = sub(
    "return context.item.source_type.value in {\"auto\", \"winget\", \"msstore\"} and bool(",
    "return context.item.source_type.value in {\"auto\", \"winget\"} and bool(",
    "supports",
)

# 4) _default_source: drop msstore branch
src = sub(
    "    def _default_source(self, context: ResolverContext) -> str:\n        if context.item.source_type.value == \"msstore\":\n            return \"msstore\"\n        return \"winget\"",
    "    def _default_source(self, context: ResolverContext) -> str:\n        return \"winget\"",
    "default_source",
)

# 5) winget path config rename
src = sub(
    "cmd = [context.settings.msstore_winget_path, *args, ",
    "cmd = [context.settings.winget_path, *args, ",
    "winget path",
)

# 6) _resolve_exact triples
src = sub(
    '''                source_type="msstore" if source == "msstore" else "winget",
                source_name="Microsoft Store" if source == "msstore" else "WinGet",
                version=version,
                source_url=f"ms-windows-store://pdp/?ProductId={package_id}" if source == "msstore" else None,''',
    '''                source_type="winget",
                source_name="WinGet",
                version=version,
                source_url=None,''',
    "resolve_exact",
)

# 7) _resolve_name_search detail_url
src = sub(
    '            detail_url = f"ms-windows-store://pdp/?ProductId={row.package_id}" if source == "msstore" else None',
    "            detail_url = None",
    "name_search url",
)
src = sub(
    '''                    source_type="msstore" if source == "msstore" else "winget",
                    source_name="Microsoft Store" if source == "msstore" else "WinGet",
                    version=row.version,''',
    '''                    source_type="winget",
                    source_name="WinGet",
                    version=row.version,''',
    "name_search obs",
)

# 8) resolve() source list
src = sub(
    '''        source_type = context.item.source_type.value
        if source_type == "msstore":
            sources = ["msstore"]
        elif source_type == "winget":
            sources = ["winget"]
        else:
            # auto: WinGet community repo first, then Store catalog.
            sources = ["winget", "msstore"]''',
    '''        sources = ["winget"]''',
    "resolve sources",
)

io.open(path, "w", encoding="utf-8", newline="").write(src)
print("winget.py stripped OK")