// Shared bits of the Clips page: _tr() with its English fallbacks, Python
// number formatting, and the page's own event feed ("clips" events).

let A = null;
export function init(asm) { A = asm; }
export function asm() { return A; }

// dragFiles: drag clip files out of the page. In the app window WebKitGTK
// would hand other apps only text/plain, so the GTK side (asmDrag) runs the
// drag with real text/uri-list; in a browser the page's own dataTransfer.
export function dragFiles(e, items) {
  const native = window.webkit?.messageHandlers?.asmDrag;
  if (native) {
    e.preventDefault();
    native.postMessage(items.map(i => i.uri).join('\n'));
    return true;
  }
  e.dataTransfer.effectAllowed = 'copy';
  e.dataTransfer.setData('text/uri-list', items.map(i => i.uri).join('\r\n'));
  e.dataTransfer.setData('text/plain', items.map(i => i.path).join('\n'));
  return false;
}

// _tr(key, fallback): the translation, or the fallback while the .ini catches up.
export function tr(key, fallback) {
  const v = A.t('ui', key);
  return (!v || v === key) ? fallback : v;
}

// f"{x:.Nf}" — round-half-even on exact ties at N=0, like Python.
export function pyFixed(x, n = 0) {
  if (n === 0) {
    const f = Math.floor(x), d = x - f;
    if (d === 0.5) return String(f % 2 === 0 ? f : f + 1);
  }
  return x.toFixed(n);
}

// mmss(seconds) — trim_band.mmss / clip_editor._mmss.
export function mmss(seconds) {
  seconds = Math.max(0, seconds);
  const s = Math.trunc(seconds);
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
}

const loaded = new Set();
export function loadCSS(href) {
  if (loaded.has(href)) return;
  loaded.add(href);
  document.head.append(Object.assign(document.createElement('link'), { rel: 'stylesheet', href }));
}

// The page listens to the server's "clips" events itself: app.js only
// forwards its fixed list of event names.
const subs = [];
let es = null;
export function onClips(fn) {
  subs.push(fn);
  if (es) return;
  const open = () => {
    es = new EventSource('/events');
    es.addEventListener('clips', ev => {
      const data = JSON.parse(ev.data);
      subs.forEach(f => { try { f(data); } catch (e) { console.error(e); } });
    });
    es.onerror = () => { es.close(); setTimeout(open, 2000); };
  };
  open();
}

// A dialog whose content is plain text with line breaks kept.
export function textBlock(text, cls = '') {
  return A.h('div', { class: 'clips-text ' + cls }, text);
}

// QMessageBox: title, text, informative text, buttons; resolves the value
// of the button pressed (undefined on a click outside / Escape).
export function messageBox({ title, text, info = '', buttons, selectable = false }) {
  const { h } = A;
  const body = h('div', { class: 'clips-msgbox' + (selectable ? ' selectable' : '') },
    title ? h('div', { class: 'clips-msgbox-title' }, title) : null,
    h('div', { class: 'clips-msgbox-text' }, text),
    info ? h('div', { class: 'clips-msgbox-info' }, info) : null);
  return withEscape(A.dialog(body, buttons));
}

// Escape closes the topmost dialog like a click outside it.
function withEscape(promise) {
  const onKey = e => {
    if (e.key !== 'Escape') return;
    const backs = document.querySelectorAll('.dialog-backdrop');
    const top = backs[backs.length - 1];
    if (top) top.dispatchEvent(new MouseEvent('click', { bubbles: true }));
  };
  document.addEventListener('keydown', onKey);
  return promise.finally(() => document.removeEventListener('keydown', onKey));
}

// QInputDialog.getText: resolves the text, or null when cancelled.
export function askText(title, label, value) {
  const { h } = A;
  const input = h('input', { type: 'text', class: 'clips-input' });
  input.value = value;
  const body = h('div', { class: 'clips-msgbox' },
    h('div', { class: 'clips-msgbox-title' }, title), h('div', { class: 'clips-msgbox-text' }, label), input);
  const p = A.dialog(body, [{ label: tr('cancel', 'Cancel'), value: false }, { label: 'OK', value: true, accent: true }]);
  setTimeout(() => { input.focus(); input.select(); }, 0);
  input.addEventListener('keydown', e => {
    if (e.key === 'Enter') input.closest('.dialog').querySelector('button.accent')?.click();
  });
  return withEscape(p).then(ok => (ok ? input.value : null));
}
