"""Patch frontend copy for name-only monitoring UX."""
from __future__ import annotations

from pathlib import Path

js_path = Path("app/static/app.js")
text = js_path.read_text(encoding="utf-8")

old_badge = (
    "function confidenceBadge(value){ const n=Number(value||0); "
    "const label=n>=.85?'高可信':n>=.65?'可信':n>=.45?'待确认':'证据不足'; "
    "const cls=n>=.85?'succeeded':n>=.65?'active':n>=.45?'pending':'error'; "
    "return `<span class=\"badge ${cls}\" title=\"${Math.round(n*100)}%\">${label} ${Math.round(n*100)}%</span>`; }"
)
new_badge = (
    "function confidenceBadge(value, item=null){\n"
    "  const n=Number(value||0);\n"
    "  const resolving = item && (item.status==='resolving' || (!item.current_version && !item.last_error && item.status!=='error'));\n"
    "  if (resolving && n < 0.05) return `<span class=\"badge pending\">解析中…</span>`;\n"
    "  if (item && item.status==='error' && !item.current_version) return `<span class=\"badge error\">暂未解析到版本</span>`;\n"
    "  const label=n>=.85?'高可信':n>=.65?'可信':n>=.45?'待确认':(item?.current_version?'低可信':'等待解析');\n"
    "  const cls=n>=.85?'succeeded':n>=.65?'active':n>=.45?'pending':'error';\n"
    "  return `<span class=\"badge ${cls}\" title=\"${Math.round(n*100)}%\">${label} ${Math.round(n*100)}%</span>`;\n"
    "}"
)
if old_badge not in text:
    raise SystemExit("confidenceBadge not found exact")
text = text.replace(old_badge, new_badge, 1)

# table cell uses confidenceBadge(item.confidence) -> pass item
old_cell = "${confidenceBadge(item.confidence)}"
new_cell = "${confidenceBadge(item.confidence, item)}"
if old_cell not in text:
    raise SystemExit("table confidence cell not found")
text = text.replace(old_cell, new_cell)

# version cell waiting text
text = text.replace(
    "${escapeHtml(item.current_version||'等待基线')}",
    "${escapeHtml(item.current_version || (item.status==='resolving' ? '正在自动识别…' : (item.status==='error' ? '未识别到版本' : '等待自动识别')))}",
)

# submit toast more explicit
old_submit_tail = None
marker = "async function submitLibraryItem(event){"
i = text.find(marker)
if i < 0:
    raise SystemExit("submitLibraryItem missing")
# find toast success line inside function roughly
frag = text[i : i + 1200]
if "监控软件已保存" in frag or "已保存" in frag:
    text = text.replace(
        "toast('监控软件已保存'",
        "toast('已加入监控库，正在按软件名自动识别版本'",
        1,
    ) if "toast('监控软件已保存'" in text else text
# looser common patterns
for old, new in [
    ("toast('已保存','','success')", "toast('已加入监控库','正在按软件名自动识别版本，请稍候刷新','success')"),
    ("toast('软件已保存','','success')", "toast('已加入监控库','正在按软件名自动识别版本，请稍候刷新','success')"),
    ("toast('监控项已保存','','success')", "toast('已加入监控库','正在按软件名自动识别版本，请稍候刷新','success')"),
]:
    if old in text:
        text = text.replace(old, new, 1)

# openLibraryModal: default auto + check_now checked already in HTML; add helper text via title
js_path.write_text(text, encoding="utf-8", newline="\n")
print("app.js patched")

# HTML: library form helper under name
html_path = Path("app/templates/index.html")
html = html_path.read_text(encoding="utf-8")
needle = "<label>软件名称<input name=\"name\" required maxlength=\"500\"></label>"
repl = (
    "<label>软件名称"
    "<input name=\"name\" required maxlength=\"500\" placeholder=\"例如：酷狗音乐 / 腾讯视频 / VS Code\">"
    "<small>只需填写名称即可；系统会自动从软件目录、360、WinGet 等来源识别版本。</small>"
    "</label>"
)
if needle in html:
    html = html.replace(needle, repl, 1)
    html_path.write_text(html, encoding="utf-8", newline="\n")
    print("index.html helper patched")
else:
    print("WARN name label not exact; skip html helper")

# show submitLibraryItem toast area
idx = text.find("async function submitLibraryItem")
print(text[idx:idx+900])