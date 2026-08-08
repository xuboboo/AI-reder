"""Audit and fix frontend interaction issues in index.html + app.js."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML = ROOT / "app" / "templates" / "index.html"
JS = ROOT / "app" / "static" / "app.js"

html = HTML.read_text(encoding="utf-8")
js = JS.read_text(encoding="utf-8")

print("=== BEFORE ===")
print("async def loadMonitoring:", "async def loadMonitoring" in js)
print("libraryOffset in state init:", "libraryOffset" in js[:2500])
print("cancel buttons:", len(re.findall(r'value\s*=\s*"cancel"', html)))
print("type=button cancel:", len(re.findall(r'type\s*=\s*"button"[^>]*value\s*=\s*"cancel"|value\s*=\s*"cancel"[^>]*type\s*=\s*"button"', html)))
print("data-close-dialog:", html.count("data-close-dialog"))
print("data-close-dialog wire:", "data-close-dialog" in js)

# --- Fix 1: critical JS syntax error ---
if "async def loadMonitoring" in js:
    js = js.replace("async def loadMonitoring", "async function loadMonitoring")
    print("FIXED: async def loadMonitoring -> async function loadMonitoring")

# --- Fix 2: library pagination state defaults ---
if "libraryOffset" not in js.split("const state")[1].split("};")[0]:
    js = js.replace(
        "library: [], libraryStats: null, imports: [], tasks: [], activeSearch: null,",
        "library: [], libraryStats: null, libraryOffset: 0, libraryLimit: 50, imports: [], tasks: [], activeSearch: null,",
    )
    print("FIXED: added libraryOffset/libraryLimit to state")

# --- Fix 3: cancel/close buttons in HTML ---
# Prefer type=button so required fields never block dismiss; JS closes dialog via data-close-dialog.

def fix_cancel_button(match: re.Match[str]) -> str:
    full = match.group(0)
    attrs = match.group(1)
    if re.search(r'\btype\s*=\s*"button"', attrs):
        if "data-close-dialog" not in attrs:
            attrs = attrs.rstrip() + " data-close-dialog"
            return f"<button{attrs}>"
        return full
    # strip submit type if present
    attrs = re.sub(r'\s*\btype\s*=\s*"submit"', "", attrs)
    if not re.search(r'\btype\s*=', attrs):
        attrs = ' type="button"' + attrs
    if "data-close-dialog" not in attrs:
        attrs = attrs.rstrip() + " data-close-dialog"
    return f"<button{attrs}>"

html2, n_cancel = re.subn(
    r"<button(\s[^>]*\bvalue\s*=\s*\"cancel\"[^>]*)>",
    fix_cancel_button,
    html,
    flags=re.I,
)
print(f"FIXED cancel buttons: {n_cancel}")
html = html2

# Ensure non-form dialog close buttons have type=button
for attr in ("data-close-secret", "data-close-review", "data-close-drawer"):
    def _fix_close(m: re.Match[str], a=attr) -> str:
        attrs = m.group(1)
        if re.search(r"\btype\s*=", attrs):
            return m.group(0)
        return f'<button type="button"{attrs}>'
    html, n = re.subn(rf"<button(\s[^>]*\b{attr}\b[^>]*)>", _fix_close, html, flags=re.I)
    print(f"FIXED {attr} type=button: {n}")

# Source control action buttons inside form must not be bare submit
# Match known action ids if present without type
for bid in (
    "source-start-cooldown",
    "source-half-open",
    "source-maintenance",
    "source-disable",
    "source-enable",
):
    def _fix_action(m: re.Match[str], button_id=bid) -> str:
        attrs = m.group(1)
        if re.search(r"\btype\s*=", attrs):
            return m.group(0)
        return f'<button type="button"{attrs}>'
    html, n = re.subn(rf"<button(\s[^>]*\bid\s*=\s*\"{bid}\"[^>]*)>", _fix_action, html, flags=re.I)
    if n:
        print(f"FIXED action button type {bid}: {n}")

# --- Fix 4: wire data-close-dialog + avoid double nav bind ---
if "data-close-dialog" not in js or "$$('[data-close-dialog]')" not in js:
    needle = "$$('[data-close-drawer]').forEach(el=>el.addEventListener('click',closeDetail));"
    # also handle pretty-printed variant
    if needle not in js:
        needle = "$$('[data-close-drawer]').forEach(el => el.addEventListener('click', closeDetail));"
    insert = (
        "$$('[data-close-dialog]').forEach(el=>el.addEventListener('click',()=>{const d=el.closest('dialog');if(d){try{d.close('cancel');}catch{}}})); "
        + needle
    )
    if needle in js and "data-close-dialog" not in js.split("function wireEvents")[1][:4000]:
        js = js.replace(needle, insert, 1)
        print("FIXED: wired data-close-dialog handlers")
    else:
        print("WARN: could not wire data-close-dialog automatically")

# Double-bind: [data-page] already covers .nav-item[data-page]
double = "$$('.nav-item').forEach(el=>el.addEventListener('click',()=>setPage(el.dataset.page)));"
double2 = "$$('.nav-item').forEach(el => el.addEventListener('click', () => setPage(el.dataset.page)));"
if double in js:
    js = js.replace(double, "// nav-item already bound via [data-page]", 1)
    print("FIXED: removed duplicate .nav-item page bind")
elif double2 in js:
    js = js.replace(double2, "// nav-item already bound via [data-page]", 1)
    print("FIXED: removed duplicate .nav-item page bind")

# When cancel is type=button, isCancelDialogSubmit is rarely hit; keep it for safety.
# Also harden: if cancel somehow submits, close without API.
# Ensure isCancelDialogSubmit path still doesn't preventDefault — already correct.

# Optional: dialog cancel via formmethod no longer needed with type=button.

HTML.write_text(html, encoding="utf-8", newline="\n")
JS.write_text(js, encoding="utf-8", newline="\n")

print("=== AFTER ===")
html = HTML.read_text(encoding="utf-8")
js = JS.read_text(encoding="utf-8")
print("async def loadMonitoring:", "async def loadMonitoring" in js)
print("async function loadMonitoring:", "async function loadMonitoring" in js)
print("libraryOffset in state:", "libraryOffset: 0" in js)
print("type=button cancel sample:")
for m in re.finditer(r"<button[^>]*value=\"cancel\"[^>]*>", html):
    print(" ", m.group(0)[:120])
    break
print("data-close-dialog count:", html.count("data-close-dialog"))
print("data-close-dialog wire:", "$$('[data-close-dialog]')" in js or '$$("[data-close-dialog]")' in js)
print("duplicate nav bind still present:", "$$('.nav-item').forEach(el=>el.addEventListener('click',()=>setPage" in js)

# Syntax sanity: node --check if available, else basic paren balance around loadMonitoring
try:
    import subprocess
    r = subprocess.run(["node", "--check", str(JS)], capture_output=True, text=True)
    print("node --check exit:", r.returncode)
    if r.stderr:
        print(r.stderr[:500])
except Exception as e:
    print("node check skipped:", e)