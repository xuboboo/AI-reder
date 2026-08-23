from pathlib import Path

js = Path("app/static/app.js").read_text(encoding="utf-8")
out = Path("tmp/captures/_app_snippets.txt")
chunks = []
for m in [
    "function renderChannels",
    "function renderRules",
    "function renderNotificationQueue",
    "async function deleteChannel",
    "async function deleteRule",
    "function renderApiKeys",
    "async function revokeApiKey",
    "function renderLibrary",
    "async function deleteLibraryItem",
    "function renderTasks",
    "function renderQuality",
    "$$('.crawl-source')",
    "$$('.probe-source')",
    "$$('.half-open-source')",
    "$$('.configure-source')",
    "$$('.retry-task')",
    "$$('.cancel-task')",
    "$$('.retry-artifact')",
    "$$('.test-channel')",
    "$$('.delete-channel')",
    "$$('.edit-rule')",
    "$$('.delete-rule')",
    "$$('.retry-notification')",
    "$$('.revoke-key')",
    "$$('.library-check')",
    "$$('.library-edit')",
    "$$('.library-delete')",
]:
    i = js.find(m)
    chunks.append(f"\n===== {m} @{i} =====\n")
    if i >= 0:
        # ascii-safe dump
        snip = js[i : i + 900]
        chunks.append(snip.encode("unicode_escape").decode("ascii"))

out.write_text("".join(chunks), encoding="utf-8")
print("wrote", out, "bytes", out.stat().st_size)