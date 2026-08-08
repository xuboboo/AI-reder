"""Make dialog cancel/close buttons bypass HTML5 validation and close reliably."""
from __future__ import annotations

import re
from pathlib import Path

HTML = Path(__file__).resolve().parents[1] / "app" / "templates" / "index.html"
text = HTML.read_text(encoding="utf-8")


def fix_button(attrs: str) -> str:
    # Already explicit button type that is not submit: leave alone unless cancel value.
    has_cancel_value = re.search(r'\bvalue\s*=\s*"cancel"', attrs) is not None
    has_type_button = re.search(r'\btype\s*=\s*"button"', attrs) is not None
    has_type_submit = re.search(r'\btype\s*=\s*"submit"', attrs) is not None
    has_formnovalidate = re.search(r"\bformnovalidate\b", attrs) is not None

    if has_cancel_value:
        # Prefer real button type so required fields never block dismiss.
        if has_type_submit:
            attrs = re.sub(r'\btype\s*=\s*"submit"', 'type="button"', attrs)
        elif not has_type_button:
            attrs = ' type="button"' + attrs
        if "data-close-dialog" not in attrs:
            attrs += ' data-close-dialog'
        return attrs

    return attrs


def repl_button(match: re.Match[str]) -> str:
    prefix, attrs, rest = match.group(1), match.group(2), match.group(3)
    return f"{prefix}{fix_button(attrs)}{rest}"


# Only touch buttons that look like cancel/dismiss controls.
pattern = re.compile(
    r"(<button)(\s[^>]*\bvalue\s*=\s*\"cancel\"[^>]*)(>)",
    re.I,
)
new_text, n = pattern.subn(repl_button, text)
print(f"updated cancel buttons: {n}")
HTML.write_text(new_text, encoding="utf-8", newline="\n")