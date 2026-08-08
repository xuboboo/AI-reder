"""Deeper frontend interaction residual scan (read-only)."""
from __future__ import annotations

import re
from pathlib import Path

js = Path("app/static/app.js").read_text(encoding="utf-8")
html = Path("app/templates/index.html").read_text(encoding="utf-8")
login_js = Path("app/static/login.js").read_text(encoding="utf-8")
login_html = Path("app/templates/login.html").read_text(encoding="utf-8")

print("=== JS syntax-ish ===")
for bad in ["async def ", "def load", "except:", "None,", "True,", "False,"]:
    if bad in js:
        # filter false positives carefully
        hits = [m.start() for m in re.finditer(re.escape(bad), js)]
        print(bad, "count", len(hits))

print("node check later")

print("\n=== dialog inventory ===")
for m in re.finditer(r'<dialog[^>]*id="([^"]+)"[^>]*>(.*?)</dialog>', html, re.S):
    did, body = m.group(1), m.group(2)
    form_dialog = 'method="dialog"' in body
    required = len(re.findall(r"\brequired\b", body))
    cancel_btn = len(re.findall(r'value="cancel"', body))
    close_attrs = re.findall(r"data-close-[a-z-]+", body)
    bare_buttons = re.findall(r"<button(?![^>]*\btype=)([^>]*)>", body)
    print(f"{did}: form_dialog={form_dialog} required={required} cancel={cancel_btn} closes={close_attrs} bare_btns={len(bare_buttons)}")
    for b in bare_buttons[:5]:
        print("  bare:", b[:100].strip())

print("\n=== form buttons without type inside method=dialog forms ===")
for m in re.finditer(r'<form[^>]*method="dialog"[^>]*>(.*?)</form>', html, re.S):
    body = m.group(1)
    for b in re.finditer(r"<button([^>]*)>", body):
        attrs = b.group(1)
        if "type=" not in attrs:
            print("UNTYPED in dialog form:", attrs[:140])

print("\n=== JS handlers presence ===")
needles = [
    "isCancelDialogSubmit",
    "closeOpenDialogs",
    "data-close-dialog",
    "hashchange",
    "channelFieldMarkup",
    "globalSearch",
    "submitChannel",
    "submitImport",
    "openImportDetail",
    "drawer-backdrop",
    "libraryOffset: 0",
    "async function loadMonitoring",
]
for n in needles:
    print(f"  {n}: {n in js}")

# Extract channelFieldMarkup
m = re.search(r"function channelFieldMarkup\([^)]*\)\{.*?\nfunction ", js, re.S)
if not m:
    m = re.search(r"function channelFieldMarkup\(.*?)\nfunction ", js, re.S)
if m:
    block = m.group(0)[:1500]
    print("\n=== channelFieldMarkup snip ===")
    print(block[:1200])

# Double listeners
print("\n=== potential double binds ===")
print("drawer-backdrop explicit + data-close-drawer:",
      "$('#drawer-backdrop').addEventListener" in js and 'data-close-drawer' in html and 'id="drawer-backdrop"' in html)

# Escape handling
print("\n=== Escape ===")
esc = re.search(r"event\.key==='Escape'.*?},", js, re.S)
print(esc.group(0)[:400] if esc else "missing")

# Login
print("\n=== login ===")
print("preventDefault", "preventDefault" in login_js)
print("toggle type=button", 'type="button"' in login_html and "toggle-password" in login_html)

# import modal has cancel only as X
print("\n=== import modal footer cancel? ===")
imp = re.search(r'id="import-modal".*?</dialog>', html, re.S).group(0)
print("cancel in import", 'value="cancel"' in imp)
print("footer", re.search(r'class="modal-footer".*?</div>', imp, re.S).group(0)[:300])

# Review buttons type
print("\n=== review action buttons ===")
print(re.findall(r"<button[^>]*id=\"review-(approve|reject|ignore)\"[^>]*>", html))

# Check setPage hash without hashchange
print("\nhashchange listener", "hashchange" in js)

# Find buttons that are type submit without value default in dialogs
print("\n=== submit buttons in dialogs ===")
for m in re.finditer(r'<button[^>]*type="submit"[^>]*>', html):
    print(m.group(0)[:160])

# Check for form inside form
print("\nnested forms?", bool(re.search(r"<form[^>]*>.*?<form", html, re.S)))

# Search for preventDefault without cancel guard on dialog forms
print("\n=== submit handlers ===")
for name in [
    "submitChannel",
    "submitRule",
    "submitUser",
    "submitApiKey",
    "submitPassword",
    "submitLibraryItem",
    "submitImport",
    "submitArtifact",
    "submitSourceControl",
    "submitVersionSearch",
]:
    m = re.search(rf"async function {name}\(event\)\{{[^;]{{0,120}}", js)
    print(name, "->", (m.group(0) if m else "MISSING")[:110])

# Row action buttons without type in dynamic tables - they're outside forms usually OK
print("\n=== dynamic row-action count ===")
print(js.count("row-action"))

# Check openChannelModal resets channel type select sync
print("\nopenChannelModal:", re.search(r"function openChannelModal\(\)[^}]+}", js).group(0))

# libraryOffset NaN risk if undefined - now fixed
print("\nstate library fields present", "libraryLimit: 50" in js)

# backdrop double close
print("\nwire closeDetail count", js.count("closeDetail"))

# Check if review/secret close on backdrop click - native dialog does
print("\n=== residual notes for human ===")
print("- Esc closes all open dialogs via closeOpenDialogs")
print("- Native dialog backdrop click closes dialog (browser default for modal dialog)")
print("- No hashchange: browser back won't switch SPA pages")