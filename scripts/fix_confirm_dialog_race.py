from pathlib import Path
import subprocess

js_path = Path("app/static/app.js")
js = js_path.read_text(encoding="utf-8")

old = '''/** In-app confirm replaces window.confirm for destructive actions. */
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
}'''

new = '''/** In-app confirm replaces window.confirm for destructive actions. */
function confirmDialog({ title = '确认操作', message = '', confirmText = '确认', danger = true } = {}) {
  return new Promise(resolve => {
    const dialog = $('#confirm-modal');
    const form = $('#confirm-form');
    if (!dialog || !form || typeof dialog.showModal !== 'function') {
      resolve(window.confirm(message || title));
      return;
    }
    $('#confirm-title').textContent = title;
    $('#confirm-message').textContent = message;
    const accept = $('#confirm-accept');
    accept.textContent = confirmText;
    accept.className = danger ? 'button danger' : 'button primary';
    accept.value = 'confirm';
    let settled = false;
    const finish = (ok) => {
      if (settled) return;
      settled = true;
      form.removeEventListener('submit', onSubmit);
      resolve(Boolean(ok));
    };
    const onSubmit = (event) => {
      // Cancel is type=button; only the danger/primary accept submits.
      if (isCancelDialogSubmit(event)) return;
      // method=dialog closes natively; settle from submitter value.
      const ok = String(event.submitter?.value || '') === 'confirm';
      finish(ok);
    };
    form.addEventListener('submit', onSubmit);
    dialog.addEventListener('close', () => finish(dialog.returnValue === 'confirm'), { once: true });
    try {
      if (dialog.open) dialog.close('cancel');
      dialog.returnValue = '';
      dialog.showModal();
    } catch {
      finish(window.confirm(message || title));
    }
  });
}'''

if old not in js:
    # try find function and replace by regex-ish slice
    start = js.find("/** In-app confirm replaces window.confirm")
    end = js.find("async function handleDelegatedAction")
    if start < 0 or end < 0:
        raise SystemExit(f"cannot locate confirmDialog block start={start} end={end}")
    js = js[:start] + new + "\n\n" + js[end:]
    print("replaced confirmDialog by slice")
else:
    js = js.replace(old, new, 1)
    print("replaced confirmDialog exact")

js_path.write_text(js, encoding="utf-8", newline="\n")
r = subprocess.run(["node", "--check", "app/static/app.js"], capture_output=True, text=True)
print("node", r.returncode, r.stderr or "ok")

# cleanup temp dumps
for p in Path("scripts").glob("_*.txt"):
    p.unlink(missing_ok=True)
    print("removed", p.name)