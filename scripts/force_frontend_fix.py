"""Force-apply remaining interaction fixes and print final verification."""
from __future__ import annotations

from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[1]
HTML = ROOT / "app" / "templates" / "index.html"
JS = ROOT / "app" / "static" / "app.js"

html = HTML.read_text(encoding="utf-8")
js = JS.read_text(encoding="utf-8")

# Force type=button on known ids if missing
for bid in ("copy-secret", "review-ignore", "review-reject", "review-approve"):
    m = re.search(rf'<button([^>]*\bid\s*=\s*"{bid}"[^>]*)>', html)
    if not m:
        print("MISSING", bid)
        continue
    attrs = m.group(1)
    if re.search(r"\btype\s*=", attrs):
        print("OK typed", bid)
    else:
        html = html[: m.start()] + f'<button type="button"{attrs}>' + html[m.end() :]
        print("FORCE type", bid)

# Import footer cancel
m = re.search(r'id="import-modal".*?<div class="modal-footer">(.*?)</div>\s*</form>', html, re.S)
if m:
    footer = m.group(1)
    if "data-close-dialog" in footer or 'value="cancel"' in footer:
        print("OK import cancel")
    else:
        new_footer = footer.replace(
            '<button class="button primary" type="submit" value="default">开始导入</button>',
            '<button type="button" class="button subtle" value="cancel" data-close-dialog>取消</button>'
            '<button class="button primary" type="submit" value="default">开始导入</button>',
        )
        if new_footer == footer:
            new_footer = footer + '<button type="button" class="button subtle" value="cancel" data-close-dialog>取消</button>'
        html = html[: m.start(1)] + new_footer + html[m.end(1) :]
        print("FORCE import cancel")

# openChannelModal sync
old = "function openChannelModal() { $('#channel-form').reset(); $('#channel-fields').innerHTML=channelFieldMarkup('feishu'); $('#channel-modal').showModal(); }"
new = "function openChannelModal() { $('#channel-form').reset(); $('#channel-type').value='feishu'; $('#channel-fields').innerHTML=channelFieldMarkup('feishu'); $('#channel-modal').showModal(); }"
if old in js:
    js = js.replace(old, new)
    print("FORCE openChannelModal")
elif "$('#channel-type').value='feishu'" in js or '$("#channel-type").value' in js:
    print("OK openChannelModal")
else:
    # broader replace
    js2, n = re.subn(
        r"function openChannelModal\(\)\s*\{[^}]*\}",
        "function openChannelModal(){ $('#channel-form').reset(); $('#channel-type').value='feishu'; $('#channel-fields').innerHTML=channelFieldMarkup('feishu'); $('#channel-modal').showModal(); }",
        js,
        count=1,
    )
    js = js2
    print("FORCE openChannelModal regex", n)

# Remove duplicate backdrop listener if present
dup = "$$('[data-close-drawer]').forEach(el=>el.addEventListener('click',closeDetail)); $('#drawer-backdrop').addEventListener('click',closeDetail);"
if dup in js:
    js = js.replace(dup, "$$('[data-close-drawer]').forEach(el=>el.addEventListener('click',closeDetail));", 1)
    print("FORCE remove backdrop double bind")
else:
    print("OK no exact backdrop double bind / already removed")

# Ensure hashchange
if "hashchange" not in js:
    if "wireEvents();" in js:
        js = js.replace(
            "wireEvents();",
            "wireEvents();\n  window.addEventListener('hashchange', () => {\n    const page = (location.hash || '#overview').slice(1) || 'overview';\n    if (page && page !== state.page) setPage(page, false);\n  });",
            1,
        )
        print("FORCE hashchange")
    else:
        print("FAIL hashchange insert")
else:
    print("OK hashchange")

# Critical JS health
assert "async def loadMonitoring" not in js
assert "async function loadMonitoring" in js
assert "libraryOffset: 0" in js
assert "libraryLimit: 50" in js

HTML.write_text(html, encoding="utf-8", newline="\n")
JS.write_text(js, encoding="utf-8", newline="\n")

r = subprocess.run(["node", "--check", str(JS)], capture_output=True, text=True)
print("node", r.returncode, (r.stderr or "ok")[:200])

html = HTML.read_text(encoding="utf-8")
js = JS.read_text(encoding="utf-8")
print("--- FINAL ---")
print("cancel type=button", len(re.findall(r'type="button"[^>]*value="cancel"|value="cancel"[^>]*type="button"', html)))
print("data-close-dialog", html.count("data-close-dialog"))
print("import cancel footer", bool(re.search(r'id="import-modal".*?data-close-dialog>取消', html, re.S)))
print("copy-secret", re.findall(r"<button[^>]*id=\"copy-secret\"[^>]*>", html)[0])
print("review-approve", re.findall(r"<button[^>]*id=\"review-approve\"[^>]*>", html)[0])
print("openChannelModal has channel-type", "channel-type').value='feishu'" in js)
print("hashchange", "hashchange" in js)
print("backdrop double", "$('#drawer-backdrop').addEventListener('click',closeDetail)" in js)
print("data-close-dialog wire", "data-close-dialog" in js)
print("async def", "async def" in js)