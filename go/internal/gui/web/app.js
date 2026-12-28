// asm-gui front end core: API bridge, events, i18n, theme, page router.
// A page is pages/<id>.js exporting mount(el, asm) (and optionally
// show()/hide()); it is loaded on first visit like main_app._page().

const listeners = {};

export async function api(name, args) {
  const r = await fetch('/api/' + name, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(args ?? null),
  });
  const j = await r.json();
  if (!j.ok) throw new Error(j.error || ('call failed: ' + name));
  return j.result;
}

// dbus(iface, method, ...args) — the daemon's D-Bus API (dbus_wrapper.py).
export function dbus(iface, method, ...args) {
  return api('dbus', { iface, method, args });
}
export function dbusJSON(iface, method, ...args) {
  return api('dbus', { iface, method, args, json: true });
}

export function on(name, fn) { (listeners[name] ||= []).push(fn); }
export function emit(name, data) { (listeners[name] || []).forEach(fn => { try { fn(data); } catch (e) { console.error(e); } }); }

function openEvents() {
  const es = new EventSource('/events');
  for (const name of ['status', 'health', 'daemon', 'language', 'theme', 'settings', 'navigate', 'update', 'sonar_preset', 'import_url', 'shortcuts', 'edit_shortcuts']) {
    es.addEventListener(name, ev => emit(name, JSON.parse(ev.data)));
  }
  es.onerror = () => { es.close(); setTimeout(openEvents, 2000); };
}

// ── i18n (I18n.translate / translate_plural) ────────────────────────────────
let lang = 'en', strings = {}, en = {};
export function t(section, key, fmt) {
  const k = String(key).toLowerCase();
  let s = strings[section]?.[k] ?? en[section]?.[k] ?? String(key);
  return fmt ? format(s, fmt) : s;
}
export function tn(section, key, count, fmt = {}) {
  const cat = new Intl.PluralRules(lang).select(count);
  const pick = (cp) => cp[section]?.[`${key}_${cat}`.toLowerCase()] ?? cp[section]?.[`${key}_other`.toLowerCase()];
  const s = pick(strings) ?? pick(en) ?? String(key);
  return format(s, { count, ...fmt });
}
function format(s, fmt) { return s.replace(/\{(\w+)(:[^}]*)?\}/g, (m, k) => (k in fmt ? String(fmt[k]) : m)); }
export function language() { return lang; }
export function languageName(code) {
  try { const n = new Intl.DisplayNames([code], { type: 'language' }).of(code); return n[0].toUpperCase() + n.slice(1); }
  catch { return code.toUpperCase(); }
}
export async function loadLanguage(code) {
  const r = await api('i18n.load', code ? { lang: code } : {});
  lang = r.lang; strings = r.strings || {}; en = r.en || {};
  document.documentElement.lang = lang;
  document.documentElement.dir = ['ar', 'he', 'fa', 'ur'].includes(lang) ? 'rtl' : 'ltr';
}

// ── theme ───────────────────────────────────────────────────────────────────
let themes = null, activeTheme = 'steelseries';
export async function loadThemes() { themes = await api('theme.list'); return themes; }
export function themeColors(id) {
  if (!themes) return {};
  const u = (themes.user || []).find(x => x.id === id);
  return themes.themes[id] || u?.colors || themes.themes.steelseries;
}
export function c(key) { return getComputedStyle(document.documentElement).getPropertyValue('--' + key).trim(); }
export function applyColors(colors) {
  const root = document.documentElement.style;
  for (const [k, v] of Object.entries(colors)) root.setProperty('--' + k, v);
  root.setProperty('--ACCENT-GRADIENT', colors.ACCENT !== colors.ACCENT2
    ? `linear-gradient(90deg, ${colors.ACCENT}, ${colors.ACCENT2})` : colors.ACCENT);
  emit('theme-applied', colors);
}
export function applyTheme(id) { activeTheme = id; applyColors(themeColors(id)); }
export function currentTheme() { return activeTheme; }
export function themeList() { return themes; }

// Keeps a range input's filled part (QSlider::sub-page) in step.
export function syncRange(input) {
  const min = +input.min || 0, max = +input.max || 100;
  input.style.setProperty('--fill', ((input.value - min) / (max - min) * 100) + '%');
}
document.addEventListener('input', e => { if (e.target.type === 'range') syncRange(e.target); });

// ── small UI helpers ────────────────────────────────────────────────────────
export function h(tag, attrs = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (k === 'class') el.className = v;
    else if (k === 'style' && typeof v === 'object') Object.assign(el.style, v);
    else if (k.startsWith('on') && typeof v === 'function') el.addEventListener(k.slice(2), v);
    else if (v === true) el.setAttribute(k, '');
    else if (v !== false && v != null) el.setAttribute(k, v);
  }
  for (const kid of kids.flat()) if (kid != null && kid !== false) el.append(kid instanceof Node ? kid : String(kid));
  return el;
}
export function toggle(checked, onchange) {
  const input = h('input', { type: 'checkbox' });
  input.checked = !!checked;
  if (onchange) input.addEventListener('change', () => onchange(input.checked));
  const label = h('label', { class: 'toggle' }, input, h('span'));
  label.input = input;
  return label;
}
export function toast(text, ms = 2500) {
  const el = document.getElementById('toast');
  el.textContent = text; el.classList.add('show');
  clearTimeout(el._t); el._t = setTimeout(() => el.classList.remove('show'), ms);
}
export function dialog(content, buttons = [{ label: 'OK', value: true }]) {
  return new Promise(resolve => {
    const back = h('div', { class: 'dialog-backdrop' });
    const close = v => { back.remove(); resolve(v); };
    const row = h('div', { class: 'buttons' }, buttons.map(b =>
      h('button', { class: b.accent ? 'accent' : '', onclick: () => close(b.value) }, b.label)));
    back.append(h('div', { class: 'dialog' }, content, row));
    back.addEventListener('click', e => { if (e.target === back) close(undefined); });
    document.body.append(back);
  });
}
export const confirmDialog = (text) => dialog(h('div', {}, text),
  [{ label: t('ui', 'cancel'), value: false }, { label: 'OK', value: true, accent: true }]);

// ── pages (main_app PAGE_*) ────────────────────────────────────────────────
export const PAGES = [
  { id: 'home', icon: 'home_icon.svg', label: () => t('ui', 'channels'), size: 44 },
  { id: 'equalizer', icon: 'equalizer_icon.svg', label: () => t('ui', 'equalizer'), size: 44 },
  { id: 'headset', icon: 'headphone_icon.svg', label: () => t('ui', 'devices'), size: 44 },
  { id: 'dac', icon: 'gamedac_icon.svg', label: () => t('ui', 'dac'), size: 44 },
  { id: 'clips', icon: 'clips_icon.svg', label: () => t('ui', 'clips'), size: 44 },
  { id: 'settings', icon: 'settings_icon.svg', label: () => t('ui', 'settings'), size: 44 },
  { id: 'help', icon: 'help_icon.svg', label: () => t('ui', 'help'), size: 30 },
  { id: 'theme_editor', hidden: true, activeAs: 'settings' },
];

// On a Mac there are no channels to mix, and nothing to record clips with.
const LINUX_PAGES = ['home', 'clips'];
const exists = id => !(ASM.mac && LINUX_PAGES.includes(id));
const firstPage = () => (ASM.mac ? 'headset' : 'home');

const built = {};
let current = null;

async function page(id) {
  if (built[id]) return built[id];
  const el = h('section', { class: 'page', id: 'page-' + id });
  document.getElementById('stack').append(el);
  const entry = { el, mod: null };
  built[id] = entry;
  try {
    entry.mod = await import(`./pages/${id}.js`);
    await entry.mod.mount(el, ASM);
  } catch (e) {
    console.error(e);
    el.append(h('div', { class: 'placeholder' }, `${id}: ${e.message}`));
  }
  return entry;
}

export async function navigate(id, arg) {
  if (!exists(id)) id = firstPage();
  const p = await page(id);
  if (current && current !== id) built[current]?.mod?.hide?.();
  for (const [k, v] of Object.entries(built)) v.el.classList.toggle('active', k === id);
  current = id;
  const def = PAGES.find(x => x.id === id);
  const activeId = def?.activeAs || id;
  document.querySelectorAll('.navbtn').forEach(b => b.classList.toggle('active', b.dataset.id === activeId));
  p.mod?.show?.(arg);
}

function buildSidebar() {
  const box = document.getElementById('nav-buttons');
  box.replaceChildren();
  for (const p of PAGES) {
    if (p.hidden || !exists(p.id)) continue;
    const icon = h('div', { class: 'icon', style: {
      width: p.size + 'px', height: p.size + 'px',
      webkitMaskImage: `url(img/${p.icon})`, maskImage: `url(img/${p.icon})` } });
    const b = h('button', { class: 'navbtn', 'data-id': p.id, onclick: () => navigate(p.id) }, icon, h('span', {}, p.label()));
    box.append(b);
  }
  if (current) document.querySelector(`.navbtn[data-id="${PAGES.find(x => x.id === current)?.activeAs || current}"]`)?.classList.add('active');
}

// Shows/hides a sidebar entry (apply_clips_visibility).
export function setPageVisible(id, visible) {
  const b = document.querySelector(`.navbtn[data-id="${id}"]`);
  if (b) b.hidden = !visible;
  if (!visible && current === id) navigate(firstPage());
}

export const ASM = {
  mac: false,
  api, dbus, dbusJSON, on, emit, t, tn, h, toggle, toast, dialog, confirmDialog,
  navigate, setPageVisible, applyTheme, applyColors, themeColors, themeList, loadThemes,
  currentTheme, c, syncRange, language, languageName, loadLanguage,
};
window.ASM = ASM;

async function start() {
  await loadLanguage();
  await loadThemes();
  const info = await api('app.info');
  ASM.mac = info.platform === 'macos';
  if (ASM.mac) import('./mac.js').then(m => m.init(ASM)).catch(console.error);
  document.getElementById('version').textContent = info.version;
  applyTheme(info.theme || 'steelseries');
  buildSidebar();
  setPageVisible('clips', true);
  import('./pages/dac.js').then(m => m.init(ASM));
  openEvents();
  on('language', async code => { await loadLanguage(code); buildSidebar(); emit('language-applied', code); });
  on('navigate', id => navigate(id));
  await navigate(info.start_page || firstPage());
  // main_app: background update check feeding the home banner; gui.py's
  // start-up dialogs and the USB permission watch.
  on('update', async o => {
    if (!o || !o.version) { emit('update-available', {}); return; }
    let multi = false;
    try { multi = !!(await api('settings.update.plan')).multi; } catch { /* keep single */ }
    emit('update-available', { ...o, multi_install: multi });
  });
  on('update-install', async d => {
    await navigate('settings');
    (await import('./pages/settings.js')).installUpdate(d);
  });
  // A preset applied outside the window (tray, automatic per game).
  on('sonar_preset', d => emit('eq-preset-applied', d));
  on('import_url', () => importPending().catch(console.error));
  on('edit_shortcuts', () => editShortcuts().catch(console.error));
  on('restart-now', () => api('settings.update.restart'));
  api('settings.update.check', { force: false }).catch(() => {});
  import('./pages/settings.js').then(m => { m.runStartupDialogs(ASM); m.watchPermissionError(ASM); });
}

// An arctis-asm:// link that opened the app: a theme is imported and applied,
// a preset goes through the import dialog. The server hands each link out once.
async function importPending() {
  const url = await api('app.pending_import');
  if (!url) return;
  let theme;
  try { theme = await api('theme.import_link', { url }); } catch (e) {
    await dialog(h('div', {}, h('h3', {}, t('ui', 'theme_import_error_title')), h('div', {}, String(e.message || e))));
    return;
  }
  if (theme.invalid) { // no theme link
    await navigate('equalizer');
    (await import('./pages/equalizer.js')).importLink(url);
    return;
  }
  await navigate('settings');
  await (await import('./pages/settings.js')).themeImported(theme.id);
  toast(t('ui', 'theme_import_success_msg', { name: theme.name }), 4000);
}
// "Device shortcuts…" in the tray's menu.
async function editShortcuts() {
  if (!await api('shortcuts.asked')) return;
  await navigate('settings');
  await (await import('./pages/settings.js')).openShortcuts();
}
start().then(() => Promise.all([importPending(), editShortcuts()])).catch(console.error);
