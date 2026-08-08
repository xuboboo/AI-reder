"""Patch residual frontend interaction issues after main audit."""
from __future__ import annotations

from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[1]
HTML = ROOT / "app" / "templates" / "index.html"
JS = ROOT / "app" / "static" / "app.js"

html = HTML.read_text(encoding="utf-8")
js = JS.read_text(encoding="utf-8")

# 1) Bare buttons in non-form dialogs → type=button
replacements = [
    (
        '<button class="button subtle" id="copy-secret">',
        '<button type="button" class="button subtle" id="copy-secret">',
    ),
    (
        '<button class="button subtle admin-only" id="review-ignore">',
        '<button type="button" class="button subtle admin-only" id="review-ignore">',
    ),
    (
        '<button class="button danger admin-only" id="review-reject">',
        '<button type="button" class="button danger admin-only" id="review-reject">',
    ),
    (
        '<button class="button primary admin-only" id="review-approve">',
        '<button type="button" class="button primary admin-only" id="review-approve">',
    ),
]
for old, new in replacements:
    if old in html:
        html = html.replace(old, new)
        print("patched:", new[:60])
    elif new in html:
        print("already:", new[:60])
    else:
        # fuzzy by id
        mid = re.search(r'id="(copy-secret|review-ignore|review-reject|review-approve)"', old).group(1)
        m = re.search(rf'<button([^>]*\bid\s*=\s*"{mid}"[^>]*)>', html)
        if not m:
            print("MISSING button", mid)
            continue
        attrs = m.group(1)
        if re.search(r'\btype\s*=', attrs):
            print("already typed", mid)
        else:
            html = html.replace(m.group(0), f'<button type="button"{attrs}>', 1)
            print("fuzzy patched", mid)

# 2) Import modal: add footer cancel for consistency (if only X exists)
imp = re.search(r'(<dialog class="modal" id="import-modal">.*?<div class="modal-footer">)(.*?)(</div>\s*</form>\s*</dialog>)', html, re.S)
if imp:
    footer = imp.group(2)
    if 'value="cancel"' not in footer and "data-close-dialog" not in footer:
        extra = '<button type="button" class="button subtle" value="cancel" data-close-dialog>取消</button>'
        # keep template download link + submit; insert cancel before submit
        footer2 = re.sub(
            r'(<button class="button primary" type="submit")',
            extra + r"\1",
            footer,
            count=1,
        )
        if footer2 == footer:
            footer2 = footer + extra
        html = html[: imp.start(2)] + footer2 + html[imp.end(2) :]
        print("patched import footer cancel")
    else:
        print("import footer already has cancel")

# 3) Avoid double closeDetail on drawer-backdrop (has data-close-drawer already)
old_wire = "$$('[data-close-drawer]').forEach(el=>el.addEventListener('click',closeDetail)); $('#drawer-backdrop').addEventListener('click',closeDetail);"
if old_wire in js:
    js = js.replace(
        old_wire,
        "$$('[data-close-drawer]').forEach(el=>el.addEventListener('click',closeDetail));",
        1,
    )
    print("removed duplicate drawer-backdrop listener")
else:
    print("drawer double-bind pattern not exact; leave as-is")

# 4) hashchange support for SPA pages
if "hashchange" not in js:
    # after wireEvents definition start or in init
    if "wireEvents();\n" in js:
        js = js.replace(
            "wireEvents();\n",
            "wireEvents();\n  window.addEventListener('hashchange', () => {\n"
            "    const page = (location.hash || '#overview').slice(1) || 'overview';\n"
            "    if (page && page !== state.page) setPage(page, false);\n"
            "  });\n",
            1,
        )
        print("added hashchange listener")
    else:
        print("WARN: could not insert hashchange")
else:
    print("hashchange already present")

# 5) openChannelModal: keep select + fields in sync (already resets to feishu) — ensure select value
if "function openChannelModal()" in js and "channel-type').value" not in js[js.find("function openChannelModal()") : js.find("function openChannelModal()") + 220]:
    js = js.replace(
        "function openChannelModal() { $('#channel-form').reset(); $('#channel-fields').innerHTML=channelFieldMarkup('feishu'); $('#channel-modal').showModal(); }",
        "function openChannelModal() { $('#channel-form').reset(); $('#channel-type').value='feishu'; $('#channel-fields').innerHTML=channelFieldMarkup('feishu'); $('#channel-modal').showModal(); }",
    )
    print("synced channel-type on open")
else:
    # try compact without spaces
    js2 = re.sub(
        r"function openChannelModal\(\)\s*\{\s*\$\('#channel-form'\)\.reset\(\);\s*\$\('#channel-fields'\)\.innerHTML=channelFieldMarkup\('feishu'\);\s*\$\('#channel-modal'\)\.showModal\(\);\s*\}",
        "function openChannelModal(){ $('#channel-form').reset(); $('#channel-type').value='feishu'; $('#channel-fields').innerHTML=channelFieldMarkup('feishu'); $('#channel-modal').showModal(); }",
        js,
        count=1,
    )
    if js2 != js:
        js = js2
        print("synced channel-type on open (regex)")
    else:
        print("openChannelModal left as-is")

# 6) Comment accuracy for cancel buttons
js = js.replace(
    " * Modal forms use method=\"dialog\". Cancel/× buttons submit with value=\"cancel\".\n"
    " * If we always preventDefault on submit, the dialog never closes — skip cancel.\n",
    " * Modal forms use method=\"dialog\". Cancel/× are type=button + data-close-dialog.\n"
    " * Legacy value=cancel submitters are still skipped so preventDefault cannot trap them.\n",
)

HTML.write_text(html, encoding="utf-8", newline="\n")
JS.write_text(js, encoding="utf-8", newline="\n")

r = subprocess.run(["node", "--check", str(JS)], capture_output=True, text=True)
print("node --check", r.returncode, r.stderr[:300] if r.stderr else "ok")

# final counts
html = HTML.read_text(encoding="utf-8")
js = JS.read_text(encoding="utf-8")
print("copy-secret", re.findall(r"<button[^>]*id=\"copy-secret\"[^>]*>", html))
print("review-approve", re.findall(r"<button[^>]*id=\"review-approve\"[^>]*>", html))
print("hashchange", "hashchange" in js)
print("import cancel in footer", "data-close-dialog>取消" in html or 'value="cancel" data-close-dialog>取消' in html)