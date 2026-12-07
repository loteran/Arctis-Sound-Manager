// Shared helpers for the Settings page and the dialogs it (and the startup
// sequence, the Help page, ...) opens. Qt dialogs become in-page modals.

const loaded = new Set();
// loadCSS('pages/settings.css') — a page's own stylesheet, once.
export function loadCSS(href) {
  if (loaded.has(href)) return;
  loaded.add(href);
  document.head.append(Object.assign(document.createElement('link'), { rel: 'stylesheet', href }));
}
loadCSS('pages/settings/dialogs.css');

// modal({title, minWidth, className}) → {box, body, close(value), done}
// A dialog that stays open until close() is called (QDialog.exec()). The
// title is the window title Qt showed in the frame. Escape / a click on the
// backdrop rejects (undefined), like closing the window.
export function modal({ title = '', minWidth = 0, minHeight = 0, className = '', dismissable = true } = {}) {
  const back = document.createElement('div');
  back.className = 'dialog-backdrop asm-modal-backdrop';
  const box = document.createElement('div');
  box.className = 'dialog asm-modal ' + className;
  if (minWidth) box.style.minWidth = `min(${minWidth}px, 90vw)`;
  if (minHeight) box.style.minHeight = `min(${minHeight}px, 85vh)`;
  if (title) {
    const t = document.createElement('div');
    t.className = 'asm-modal-wtitle';
    t.textContent = title;
    box.append(t);
  }
  const body = document.createElement('div');
  body.className = 'asm-modal-body';
  box.append(body);
  back.append(box);
  let resolve;
  const done = new Promise(r => { resolve = r; });
  let closed = false;
  const onKey = e => { if (e.key === 'Escape' && dismissable) close(undefined); };
  function close(value) {
    if (closed) return;
    closed = true;
    back.remove();
    document.removeEventListener('keydown', onKey);
    resolve(value);
  }
  if (dismissable) back.addEventListener('mousedown', e => { if (e.target === back) close(undefined); });
  document.addEventListener('keydown', onKey);
  document.body.append(back);
  return { back, box, body, close, done, get closed() { return closed; } };
}

// btn(label, onclick, kind): kind 'accent' (ACCENT, white text) or 'plain'
// (BG_BUTTON) — the _btn_ss() pair every ASM dialog uses.
export function btn(label, onclick, kind = 'plain') {
  const b = document.createElement('button');
  b.className = 'asm-dlg-btn ' + kind;
  b.textContent = label;
  if (onclick) b.addEventListener('click', onclick);
  return b;
}

export async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    document.body.append(ta);
    ta.select();
    let ok = false;
    try { ok = document.execCommand('copy'); } catch { /* ignore */ }
    ta.remove();
    return ok;
  }
}

// webbrowser.open / QDesktopServices.openUrl: the window hands any
// navigation outside the app to the desktop.
export function openURL(url) {
  window.open(url, '_blank');
}

// json.dumps(value) as Python writes it (ensure_ascii, ", "/": " separators):
// the string SetSetting receives must be byte-identical to the Qt GUI's.
export function pyJSON(v) {
  if (v === null || v === undefined) return 'null';
  if (v === true) return 'true';
  if (v === false) return 'false';
  if (typeof v === 'number') {
    if (Number.isInteger(v)) return String(v);
    if (!Number.isFinite(v)) return v > 0 ? 'Infinity' : (v < 0 ? '-Infinity' : 'NaN');
    let s = String(v);
    if (/e/.test(s)) {
      // Python repr: 1e-05, 1e+20
      s = s.replace(/e([+-])(\d)$/, 'e$10$2');
    } else if (!s.includes('.')) s += '.0';
    return s;
  }
  if (typeof v === 'string') {
    let out = '"';
    for (const ch of v) {
      const cp = ch.codePointAt(0);
      if (ch === '"') out += '\\"';
      else if (ch === '\\') out += '\\\\';
      else if (ch === '\n') out += '\\n';
      else if (ch === '\r') out += '\\r';
      else if (ch === '\t') out += '\\t';
      else if (ch === '\b') out += '\\b';
      else if (ch === '\f') out += '\\f';
      else if (cp < 0x20 || (cp >= 0x7f && cp <= 0xffff)) out += '\\u' + cp.toString(16).padStart(4, '0');
      else if (cp > 0xffff) {
        const c = cp - 0x10000;
        out += '\\u' + (0xd800 + (c >> 10)).toString(16) + '\\u' + (0xdc00 + (c & 0x3ff)).toString(16);
      } else out += ch;
    }
    return out + '"';
  }
  if (Array.isArray(v)) return '[' + v.map(pyJSON).join(', ') + ']';
  return '{' + Object.entries(v).map(([k, x]) => pyJSON(String(k)) + ': ' + pyJSON(x)).join(', ') + '}';
}

// DbusWrapper.change_setting(name, value): SetSetting(name, json.dumps(value)).
export function changeSetting(asm, name, value) {
  return asm.dbus('Settings', 'SetSetting', name, pyJSON(value)).catch(e => console.error('change_setting', e));
}

// pollJob(asm, id, onOutput) → Promise<{code, error}>: streams a server job's
// merged output (see api_settings_jobs.go) until it ends.
export async function pollJob(asm, id, onOutput, interval = 200) {
  let offset = 0;
  for (;;) {
    const st = await asm.api('settings.job.poll', { id, offset });
    if (st.output) onOutput(st.output);
    offset = st.offset;
    if (st.done) return { code: st.code, error: st.error || '' };
    await new Promise(r => setTimeout(r, interval));
  }
}

// escapeHTML for text placed in rich-text labels.
export function esc(s) {
  return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}

// pickFile(asm, {mode:'save'|'open', title, path, filter}) → path or ''.
// QFileDialog: a native chooser when the desktop has one (kdialog/zenity,
// asked by the backend), else a path prompt in the page.
export async function pickFile(asm, { mode = 'save', title = '', path = '', filter = '' } = {}) {
  let r = null;
  try { r = await asm.api('settings.pick_file', { mode, title, path, filter }); } catch { r = null; }
  if (r && !r.fallback) return r.path || '';
  const m = modal({ title, minWidth: 480 });
  const input = Object.assign(document.createElement('input'), { type: 'text', value: path });
  input.style.width = '100%';
  const row = document.createElement('div');
  row.className = 'asm-dlg-buttons';
  row.append(btn(asm.t('ui', 'cancel'), () => m.close('')), btn('OK', () => m.close(input.value.trim()), 'accent'));
  input.addEventListener('keydown', e => { if (e.key === 'Enter') m.close(input.value.trim()); });
  m.body.append(input, row);
  input.focus();
  return (await m.done) || '';
}
