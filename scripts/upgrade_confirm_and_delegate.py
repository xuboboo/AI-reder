"""Upgrade confirm UX + row-action event delegation in app.js / index.html / styles.css."""
from __future__ import annotations

from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[1]
JS = ROOT / "app" / "static" / "app.js"
HTML = ROOT / "app" / "templates" / "index.html"
CSS = ROOT / "app" / "static" / "styles.css"

js = JS.read_text(encoding="utf-8")
html = HTML.read_text(encoding="utf-8")
css = CSS.read_text(encoding="utf-8")

# ---------- 1) confirm modal HTML ----------
CONFIRM_DIALOG = """
  <dialog class="modal small" id="confirm-modal">
    <form method="dialog" id="confirm-form">
      <div class="modal-header">
        <div>
          <span class="eyebrow">Please confirm</span>
          <h2 id="confirm-title">确认操作</h2>
        </div>
        <button type="button" class="icon-button" value="cancel" data-close-dialog>×</button>
      </div>
      <div class="modal-body">
        <p id="confirm-message" class="confirm-message"></p>
      </div>
      <div class="modal-footer">
        <button type="button" class="button subtle" value="cancel" data-close-dialog id="confirm-cancel">取消</button>
        <button type="submit" class="button danger" value="confirm" id="confirm-accept">确认</button>
      </div>
    </form>
  </dialog>
""".strip()

if 'id="confirm-modal"' not in html:
    # insert before toast-stack or end of body scripts
    if '<div class="toast-stack"' in html:
        html = html.replace('<div class="toast-stack"', CONFIRM_DIALOG + "\n  <div class=\"toast-stack\"", 1)
    elif '<script src="/static/app.js"' in html:
        html = html.replace('<script src="/static/app.js"', CONFIRM_DIALOG + "\n  <script src=\"/static/app.js\"", 1)
    else:
        raise SystemExit("cannot insert confirm modal")
    print("HTML: inserted confirm-modal")
else:
    print("HTML: confirm-modal already present")

# ---------- 2) CSS for confirm message ----------
if ".confirm-message" not in css:
    css += """
.confirm-message { margin: 0; color: var(--text); font-size: 13px; line-height: 1.65; }
#confirm-accept.button.danger { background: var(--red); color: #fff; border-color: transparent; }
#confirm-accept.button.danger:hover { filter: brightness(1.05); }
#confirm-accept.button.primary { /* non-destructive confirms */ }
"""
    print("CSS: confirm styles")

# ---------- 3) JS helpers: confirmDialog + handleDelegatedAction ----------
HELPERS = r'''
/** In-app confirm replaces window.confirm for destructive actions. */
function confirmDialog({ title = '确认操作', message = '', confirmText = '确认', danger = true } = {}) {
  return new Promise(resolve => {
    const dialog = $('#confirm-modal');
    const form = $('#confirm-form');
    if (!dialog || !form) {
      resolve(window.confirm(message || title));
      return;
    }
    $('#confirm-title').textContent = title;
    $('#confirm-message').textContent = message;
    const accept = $('#confirm-accept');
    accept.textContent = confirmText;
    accept.className = danger ? 'button danger' : 'button primary';
    accept.value = 'confirm';
    const finish = (ok) => {
      form.removeEventListener('submit', onSubmit);
      dialog.removeEventListener('close', onClose);
      resolve(ok);
    };
    const onSubmit = (event) => {
      // method=dialog: allow native close; treat accept as confirm, cancel buttons are type=button.
      if (isCancelDialogSubmit(event)) return;
      const submitter = event.submitter;
      const ok = String(submitter?.value || '') === 'confirm';
      // let dialog close via method=dialog default after resolve microtask
      finish(ok);
    };
    const onClose = () => finish(dialog.returnValue === 'confirm');
    form.addEventListener('submit', onSubmit);
    dialog.addEventListener('close', onClose, { once: true });
    if (typeof dialog.showModal === 'function') dialog.showModal();
    else resolve(window.confirm(message || title));
  });
}

async function handleDelegatedAction(event) {
  const btn = event.target.closest('[data-action]');
  if (!btn || btn.disabled) return;
  // Ignore pure navigation / form controls
  const action = btn.dataset.action;
  if (!action) return;
  const id = btn.dataset.id;
  const source = btn.dataset.source;
  event.preventDefault();
  event.stopPropagation();
  try {
    if (action === 'test-channel') return void testChannel(id, btn);
    if (action === 'delete-channel') return void deleteChannel(id);
    if (action === 'edit-rule') return void openRuleModal(state.rules.find(r => r.id === id));
    if (action === 'delete-rule') return void deleteRule(id);
    if (action === 'retry-notification') {
      await api(`/notifications/${id}/retry`, { method: 'POST' });
      toast('已重新入队', '', 'success');
      return void loadNotificationsPage();
    }
    if (action === 'revoke-key') return void revokeApiKey(id);
    if (action === 'library-check') return void checkLibraryItem(id, btn);
    if (action === 'library-edit') return void openLibraryModal(state.library.find(x => x.id === id));
    if (action === 'library-delete') return void deleteLibraryItem(id);
    if (action === 'retry-task') {
      await api(`/tasks/${id}/retry`, { method: 'POST' });
      toast('任务已重新排队', '', 'success');
      return void loadTasks();
    }
    if (action === 'cancel-task') {
      const ok = await confirmDialog({
        title: '取消任务',
        message: '确定取消该排队/重试中的任务？已开始执行的任务可能仍会跑完当前尝试。',
        confirmText: '取消任务',
        danger: true,
      });
      if (!ok) return;
      await api(`/tasks/${id}/cancel`, { method: 'POST' });
      toast('任务已取消', '', 'success');
      return void loadTasks();
    }
    if (action === 'retry-artifact') {
      await api(`/quality/artifacts/${id}/retry`, { method: 'POST' });
      toast('验证任务已重新排队', '', 'success');
      return void loadQuality();
    }
    if (action === 'crawl-source') return void crawlSource(source, btn);
    if (action === 'probe-source') return void probeSource(source, btn);
    if (action === 'half-open-source') return void halfOpenSource(source, btn);
    if (action === 'configure-source') return void openSourceControl(source);
  } catch (error) {
    toast('操作失败', error.message, 'error');
  }
}

'''

if "function confirmDialog(" not in js:
    # insert after closeOpenDialogs / isCancelDialogSubmit block
    anchor = "function closeOpenDialogs() {\n  $$('dialog[open]').forEach(dialog => {\n    try { dialog.close('cancel'); } catch { /* ignore */ }\n  });\n}\n"
    if anchor not in js:
        # try compact
        anchor2 = "function closeOpenDialogs() {\n  $$('dialog[open]').forEach(dialog => {\n    try { dialog.close('cancel'); } catch { /* ignore */ }\n  });\n}"
        if anchor2 in js:
            js = js.replace(anchor2, anchor2 + "\n\n" + HELPERS, 1)
            print("JS: inserted helpers after closeOpenDialogs (no trailing nl)")
        else:
            # insert after isCancelDialogSubmit function
            m = re.search(r"function isCancelDialogSubmit\(event\) \{.*?\n\}\n", js, re.S)
            if not m:
                raise SystemExit("cannot find insert point for helpers")
            js = js[: m.end()] + "\n" + HELPERS + js[m.end() :]
            print("JS: inserted helpers after isCancelDialogSubmit")
    else:
        js = js.replace(anchor, anchor + "\n" + HELPERS, 1)
        print("JS: inserted helpers after closeOpenDialogs")
else:
    print("JS: confirmDialog already present")

# ---------- 4) replace window.confirm usages ----------
repls = [
    (
        "async function deleteChannel(id){if(!confirm('删除该通知渠道？已排队的任务可能无法发送。'))return;try{await api(`/channels/${id}`,{method:'DELETE'});toast('渠道已删除','','success');loadNotificationsPage();}catch(e){toast('删除失败',e.message,'error');}}",
        "async function deleteChannel(id){const ok=await confirmDialog({title:'删除通知渠道',message:'删除后，依赖该渠道的订阅规则将无法投递；已排队的通知任务可能发送失败。',confirmText:'删除渠道',danger:true});if(!ok)return;try{await api(`/channels/${id}`,{method:'DELETE'});toast('渠道已删除','','success');loadNotificationsPage();}catch(e){toast('删除失败',e.message,'error');}}",
    ),
    (
        "async function deleteRule(id){if(!confirm('删除这条订阅规则？'))return;try{await api(`/watch-rules/${id}`,{method:'DELETE'});toast('规则已删除','','success');loadNotificationsPage();}catch(e){toast('删除失败',e.message,'error');}}",
        "async function deleteRule(id){const ok=await confirmDialog({title:'删除订阅规则',message:'删除后，匹配该规则的事件将不再触发通知。',confirmText:'删除规则',danger:true});if(!ok)return;try{await api(`/watch-rules/${id}`,{method:'DELETE'});toast('规则已删除','','success');loadNotificationsPage();}catch(e){toast('删除失败',e.message,'error');}}",
    ),
    (
        "async function revokeApiKey(id){if(!confirm('吊销此 API Key？调用方会立即失效。'))return;try{await api(`/api-keys/${id}`,{method:'DELETE'});toast('API Key 已吊销','','success');loadTeam();}catch(e){toast('操作失败',e.message,'error');}}",
        "async function revokeApiKey(id){const ok=await confirmDialog({title:'吊销 API Key',message:'吊销后，使用该 Key 的脚本与外部系统将立即无法调用接口。',confirmText:'立即吊销',danger:true});if(!ok)return;try{await api(`/api-keys/${id}`,{method:'DELETE'});toast('API Key 已吊销','','success');loadTeam();}catch(e){toast('操作失败',e.message,'error');}}",
    ),
    (
        "async function deleteLibraryItem(id){if(!confirm('确定删除该监控软件及其全部检查历史吗？'))return;try{await api(`/library/items/${id}`,{method:'DELETE'});toast('已删除','','success');loadLibrary();}catch(e){toast('删除失败',e.message,'error');}}",
        "async function deleteLibraryItem(id){const ok=await confirmDialog({title:'删除监控软件',message:'将同时删除该条目的检查历史与相关观察记录，且不可恢复。',confirmText:'删除条目',danger:true});if(!ok)return;try{await api(`/library/items/${id}`,{method:'DELETE'});toast('已删除','','success');loadLibrary();}catch(e){toast('删除失败',e.message,'error');}}",
    ),
]
for old, new in repls:
    if old in js:
        js = js.replace(old, new, 1)
        print("replaced confirm:", old[20:50])
    elif "confirmDialog" in js and old.split("confirm(")[0] in js:
        print("maybe already upgraded:", old[20:40])
    else:
        # fuzzy: if still has confirm( near function
        fname = old.split("(")[0].replace("async function ", "")
        if f"function {fname}" in js or f"async function {fname}" in js:
            print("WARN exact miss for", fname, "- trying regex")
            # leave for regex pass
        else:
            print("MISSING fn", fname)

# Regex fallback for any remaining window.confirm in those functions
if "confirm(" in js:
    # only remaining should be confirmDialog fallback window.confirm
    raw_confirms = re.findall(r"(?<![.\w])confirm\(", js)
    print("remaining bare confirm( count:", len(raw_confirms))

# ---------- 5) markup: class-based action buttons -> data-action ----------
# Channel cards
js = js.replace(
    '<button class="row-action test-channel" data-id="${channel.id}" title="测试">✓</button><button class="row-action delete-channel" data-id="${channel.id}" title="删除">×</button>',
    '<button type="button" class="row-action" data-action="test-channel" data-id="${channel.id}" title="测试">✓</button><button type="button" class="row-action" data-action="delete-channel" data-id="${channel.id}" title="删除">×</button>',
)
js = js.replace(
    '<button class="row-action edit-rule" data-id="${rule.id}">编辑</button><button class="row-action delete-rule" data-id="${rule.id}">×</button>',
    '<button type="button" class="row-action" data-action="edit-rule" data-id="${rule.id}">编辑</button><button type="button" class="row-action" data-action="delete-rule" data-id="${rule.id}">×</button>',
)
js = js.replace(
    '`<button class="row-action retry-notification admin-only" data-id="${row.id}">↻</button>`',
    '`<button type="button" class="row-action admin-only" data-action="retry-notification" data-id="${row.id}">↻</button>`',
)
js = js.replace(
    '<button class="row-action revoke-key" data-id="${key.id}" title="吊销">×</button>',
    '<button type="button" class="row-action" data-action="revoke-key" data-id="${key.id}" title="吊销">×</button>',
)

# library buttons - extract pattern from file if needed
js = js.replace(
    'class="row-action library-check admin-only" data-id="${item.id}"',
    'type="button" class="row-action admin-only" data-action="library-check" data-id="${item.id}"',
)
js = js.replace(
    'class="row-action library-edit admin-only" data-id="${item.id}"',
    'type="button" class="row-action admin-only" data-action="library-edit" data-id="${item.id}"',
)
js = js.replace(
    'class="row-action library-delete admin-only" data-id="${item.id}"',
    'type="button" class="row-action admin-only" data-action="library-delete" data-id="${item.id}"',
)

# tasks
js = js.replace(
    'class="row-action retry-task admin-only" data-id="${t.id}"',
    'type="button" class="row-action admin-only" data-action="retry-task" data-id="${t.id}"',
)
js = js.replace(
    'class="row-action cancel-task admin-only" data-id="${t.id}"',
    'type="button" class="row-action admin-only" data-action="cancel-task" data-id="${t.id}"',
)

# artifacts
js = js.replace(
    'class="row-action retry-artifact admin-only" data-id="${row.id}"',
    'type="button" class="row-action admin-only" data-action="retry-artifact" data-id="${row.id}"',
)

# source cards
js = js.replace(
    'class="button subtle admin-only probe-source" data-source="${source}"',
    'type="button" class="button subtle admin-only" data-action="probe-source" data-source="${source}"',
)
js = js.replace(
    'class="button subtle admin-only crawl-source" data-source="${source}"',
    'type="button" class="button subtle admin-only" data-action="crawl-source" data-source="${source}"',
)
js = js.replace(
    'class="button warning admin-only half-open-source" data-source="${source}"',
    'type="button" class="button warning admin-only" data-action="half-open-source" data-source="${source}"',
)
js = js.replace(
    'class="button subtle admin-only configure-source" data-source="${source}"',
    'type="button" class="button subtle admin-only" data-action="configure-source" data-source="${source}"',
)

print("markup data-action replacements done")

# ---------- 6) strip per-render addEventListener rebinds ----------
STRIP_PATTERNS = [
    r"\n\s*\$\$\('\.crawl-source'\)\.forEach\(button=>button\.addEventListener\('click',\(\)=>crawlSource\(button\.dataset\.source,button\)\)\);",
    r"\n\s*\$\$\('\.probe-source'\)\.forEach\(button=>button\.addEventListener\('click',\(\)=>probeSource\(button\.dataset\.source,button\)\)\);",
    r"\n\s*\$\$\('\.half-open-source'\)\.forEach\(button=>button\.addEventListener\('click',\(\)=>halfOpenSource\(button\.dataset\.source,button\)\)\);",
    r"\n\s*\$\$\('\.configure-source'\)\.forEach\(button=>button\.addEventListener\('click',\(\)=>openSourceControl\(button\.dataset\.source\)\)\);",
    r"\n\s*\$\$\('\.test-channel'\)\.forEach\(btn=>btn\.addEventListener\('click',\(\)=>testChannel\(btn\.dataset\.id,btn\)\)\);",
    r"\n\s*\$\$\('\.delete-channel'\)\.forEach\(btn=>btn\.addEventListener\('click',\(\)=>deleteChannel\(btn\.dataset\.id\)\)\);",
    r"\n\s*\$\$\('\.edit-rule'\)\.forEach\(btn=>btn\.addEventListener\('click',\(\)=>openRuleModal\(state\.rules\.find\(r=>r\.id===btn\.dataset\.id\)\)\)\);",
    r"\n\s*\$\$\('\.delete-rule'\)\.forEach\(btn=>btn\.addEventListener\('click',\(\)=>deleteRule\(btn\.dataset\.id\)\)\);",
    r"\n\s*\$\$\('\.retry-notification'\)\.forEach\(btn=>btn\.addEventListener\('click',async\(\)=>\{try\{await api\(`/notifications/\$\{btn\.dataset\.id\}/retry`,\{method:'POST'\}\);toast\('已重新入队','','success'\);loadNotificationsPage\(\);\}catch\(e\)\{toast\('操作失败',e\.message,'error'\);\}\}\)\);",
    r"\s*\$\$\('\.revoke-key'\)\.forEach\(btn=>btn\.addEventListener\('click',\(\)=>revokeApiKey\(btn\.dataset\.id\)\)\);",
    r"\n\s*\$\$\('\.library-check'\)\.forEach\(btn=>btn\.addEventListener\('click',\(\)=>checkLibraryItem\(btn\.dataset\.id,btn\)\)\);",
    r"\n\s*\$\$\('\.library-edit'\)\.forEach\(btn=>btn\.addEventListener\('click',\(\)=>openLibraryModal\(state\.library\.find\(x=>x\.id===btn\.dataset\.id\)\)\)\);",
    r"\n\s*\$\$\('\.library-delete'\)\.forEach\(btn=>btn\.addEventListener\('click',\(\)=>deleteLibraryItem\(btn\.dataset\.id\)\)\);",
    r"\$\$\('\.retry-task'\)\.forEach\(btn=>btn\.addEventListener\('click',async\(\)=>\{try\{await api\(`/tasks/\$\{btn\.dataset\.id\}/retry`,\{method:'POST'\}\);toast\('任务已重新排队','','success'\);loadTasks\(\);\}catch\(e\)\{toast\('重试失败',e\.message,'error'\);\}\}\)\);",
    r"\$\$\('\.cancel-task'\)\.forEach\(btn=>btn\.addEventListener\('click',async\(\)=>\{try\{await api\(`/tasks/\$\{btn\.dataset\.id\}/cancel`,\{method:'POST'\}\);toast\('任务已取消','','success'\);loadTasks\(\);\}catch\(e\)\{toast\('取消失败',e\.message,'error'\);\}\}\)\);",
    r"\n\s*\$\$\('\.retry-artifact'\)\.forEach\(btn=>btn\.addEventListener\('click',async e=>\{e\.stopPropagation\(\);try\{await api\(`/quality/artifacts/\$\{btn\.dataset\.id\}/retry`,\{method:'POST'\}\);toast\('验证任务已重新排队','','success'\);loadQuality\(\);\}catch\(error\)\{toast\('重试失败',error\.message,'error'\);\}\}\)\);",
]

for pat in STRIP_PATTERNS:
    js2, n = re.subn(pat, "", js)
    if n:
        print(f"stripped rebind x{n}: {pat[:40]}...")
        js = js2
    else:
        print(f"no match strip: {pat[:50]}")

# Clean renderApiKeys trailing "; }" if double spaces weird
js = js.replace(
    "':'\u003cdiv class=\"empty-state\"\u003e暂无 API Key\u003c/div\u003e';  }",
    "':'\u003cdiv class=\"empty-state\"\u003e暂无 API Key\u003c/div\u003e'; }",
)

# renderTasks may end with applyRoleVisibility(); only
# Ensure applyRoleVisibility still called where needed - already is before stripped binds.

# ---------- 7) wire delegated click once in wireEvents ----------
if "handleDelegatedAction" not in js.split("function wireEvents")[-1][:2500]:
    # add near start of wireEvents after first lines
    needle = "function wireEvents(){\n  $$('[data-page]').forEach(el=>el.addEventListener('click',()=>setPage(el.dataset.page)));"
    if needle in js:
        js = js.replace(
            needle,
            "function wireEvents(){\n  document.addEventListener('click', event => { void handleDelegatedAction(event); });\n  $$('[data-page]').forEach(el=>el.addEventListener('click',()=>setPage(el.dataset.page)));",
            1,
        )
        print("wired document delegated click")
    else:
        # pretty variant
        needle2 = "function wireEvents(){\n  $$('[data-page]').forEach(el => el.addEventListener('click', () => setPage(el.dataset.page)));"
        if needle2 in js:
            js = js.replace(
                needle2,
                "function wireEvents(){\n  document.addEventListener('click', event => { void handleDelegatedAction(event); });\n  $$('[data-page]').forEach(el => el.addEventListener('click', () => setPage(el.dataset.page)));",
                1,
            )
            print("wired document delegated click (pretty)")
        else:
            print("WARN: could not wire delegated handler into wireEvents")
else:
    print("delegated handler already in wireEvents")

# Fix confirmDialog double-resolve: method=dialog submit with value=confirm will close and fire close.
# Our onSubmit finish + onClose finish may double-resolve Promise (second ignored). OK.
# But cancel type=button uses data-close-dialog which closes without submit - onClose resolves false. Good.
# Accept is type=submit value=confirm - submit fires, then dialog closes with returnValue confirm.
# Issue: onSubmit calls finish(ok) but does not preventDefault, so dialog closes; onClose also fires.
# Promise only settles once. Fine.

# Another issue: form submit handler finish(true) then dialog close event finish(false/true).
# For method=dialog, returnValue becomes submitter value. Good.

# When data-close-dialog clicks cancel, no submit, close with 'cancel' from our close handler.
# closeOpenDialogs uses dialog.close('cancel'). data-close-dialog uses d.close('cancel'). Good.

# Ensure confirm accept doesn't get treated as cancel.
# isCancelDialogSubmit only value===cancel.

# write
JS.write_text(js, encoding="utf-8", newline="\n")
HTML.write_text(html, encoding="utf-8", newline="\n")
CSS.write_text(css, encoding="utf-8", newline="\n")

r = subprocess.run(["node", "--check", str(JS)], capture_output=True, text=True)
print("node --check", r.returncode, (r.stderr or "ok")[:400])

js = JS.read_text(encoding="utf-8")
print("confirmDialog", "function confirmDialog" in js)
print("handleDelegatedAction", "function handleDelegatedAction" in js)
print("bare confirm(", len(re.findall(r"(?<![.\w])confirm\(", js)))
print("data-action count", js.count("data-action="))
print("old class rebinds left", sum(js.count(x) for x in [
    "$$('.test-channel')", "$$('.delete-channel')", "$$('.retry-task')", "$$('.library-delete')",
    "$$('.crawl-source')", "$$('.revoke-key')", "$$('.retry-artifact')",
]))
print("confirm-modal html", 'id="confirm-modal"' in HTML.read_text(encoding="utf-8"))