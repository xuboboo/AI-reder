from pathlib import Path
import subprocess

js = Path("app/static/app.js").read_text(encoding="utf-8")
html = Path("app/templates/index.html").read_text(encoding="utf-8")

def snip(name, n=350):
    i = js.find(name)
    return js[i:i+n] if i>=0 else "MISSING"

checks = [
    ("confirmDialog", "function confirmDialog" in js),
    ("handleDelegatedAction", "function handleDelegatedAction" in js),
    ("window.confirm fallback", "window.confirm" in js),
    ("no bare confirm call", js.count("confirm(") == js.count("window.confirm(") + js.count("confirmDialog(") + js.count("function confirmDialog")),
    ("deleteChannel dialog", "confirmDialog" in snip("async function deleteChannel", 280)),
    ("deleteRule dialog", "confirmDialog" in snip("async function deleteRule", 250)),
    ("revoke dialog", "confirmDialog" in snip("async function revokeApiKey", 250)),
    ("library delete dialog", "confirmDialog" in snip("async function deleteLibraryItem", 280)),
    ("data-action delete-channel", 'data-action="delete-channel"' in js),
    ("data-action delete-rule", 'data-action="delete-rule"' in js),
    ("data-action cancel-task", 'data-action="cancel-task"' in js),
    ("old rebind gone", "$$('.test-channel')" not in js and "$$('.retry-task')" not in js),
    ("wire delegated", "handleDelegatedAction" in snip("function wireEvents", 300)),
    ("confirm modal html", 'id="confirm-modal"' in html),
]
for k,v in checks:
    print(("OK " if v else "FAIL"), k)

r = subprocess.run(["node", "--check", "app/static/app.js"], capture_output=True, text=True)
print("node", r.returncode, (r.stderr or "ok")[:200])
Path("tmp/captures/_confirm_snip.txt").write_text(snip("function confirmDialog", 1800), encoding="utf-8")
Path("tmp/captures/_delegate_snip.txt").write_text(snip("async function handleDelegatedAction", 2000), encoding="utf-8")
print("confirm count tokens", "confirm(", js.count("confirm("), "window.confirm", js.count("window.confirm"), "confirmDialog", js.count("confirmDialog"))