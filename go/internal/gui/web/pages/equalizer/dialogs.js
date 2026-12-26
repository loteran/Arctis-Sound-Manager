// The Sonar tab's windows: _PresetSearchDialog (SearchPickDialog),
// _SavePresetDialog, PresetImportDialog and PresetExportDialog.

export const COMMUNITY_COLOR = '#22D3B4';

// A modal window; returns {back, box, close(v), result: Promise}.
export function modal(asm, cls, ...kids) {
  const h = asm.h;
  const back = h('div', { class: 'dialog-backdrop' });
  const box = h('div', { class: 'dialog eq-dlg ' + (cls || '') }, ...kids);
  back.append(box);
  let resolve;
  const result = new Promise(r => { resolve = r; });
  const close = v => { if (!back.isConnected) return; back.remove(); document.removeEventListener('keydown', onKey); resolve(v); };
  const onKey = e => { if (e.key === 'Escape') close(undefined); };
  document.addEventListener('keydown', onKey);
  back.addEventListener('click', e => { if (e.target === back) close(undefined); });
  document.body.append(back);
  return { back, box, close, result };
}

// A popup menu at (x, y): items [{label, enabled, action}] or 'sep'.
export function popupMenu(asm, x, y, items) {
  const h = asm.h;
  const menu = h('div', { class: 'eq-menu' });
  const close = () => { menu.remove(); document.removeEventListener('pointerdown', away, true); };
  const away = e => { if (!menu.contains(e.target)) close(); };
  for (const it of items) {
    if (it === 'sep') { menu.append(h('div', { class: 'eq-menu-sep' })); continue; }
    const row = h('div', { class: 'eq-menu-item' + (it.enabled === false ? ' disabled' : '') }, it.label);
    if (it.enabled !== false) row.addEventListener('click', () => { close(); it.action?.(); });
    menu.append(row);
  }
  document.body.append(menu);
  const r = menu.getBoundingClientRect();
  menu.style.left = Math.min(x, window.innerWidth - r.width - 4) + 'px';
  menu.style.top = Math.min(y, window.innerHeight - r.height - 4) + 'px';
  setTimeout(() => document.addEventListener('pointerdown', away, true), 0);
  return close;
}

// _PresetSearchDialog: filter field, list (own presets in the accent
// colour, community ones in teal), right-click delete for those two.
export async function searchPreset(asm, channel, current) {
  const h = asm.h, t = k => asm.t('ui', k);
  const entries = await asm.api('equalizer.sonar.presets', { channel });
  const search = h('input', { type: 'text', class: 'eq-dlg-input', placeholder: t('search_dots') });
  const list = h('div', { class: 'eq-list eq-search-list' });
  let selected = null;
  const m = modal(asm, 'eq-search-dlg',
    h('div', { class: 'eq-dlg-title' }, t('search_preset')), search, list,
    h('div', { class: 'buttons' },
      h('button', { onclick: () => m.close(false) }, 'Cancel'),
      h('button', { class: 'accent', onclick: () => m.close(true) }, 'OK')));
  const filter = () => {
    const q = search.value.toLowerCase();
    list.replaceChildren();
    for (const e of entries) {
      if (!e.name.toLowerCase().includes(q)) continue;
      const it = h('div', { class: 'eq-list-item' + (e.name === selected ? ' selected' : '') }, e.name);
      if (e.origin === 'custom') it.style.color = asm.c('ACCENT');
      else if (e.origin === 'community') it.style.color = COMMUNITY_COLOR;
      it.addEventListener('click', () => { selected = e.name; filter(); });
      it.addEventListener('dblclick', () => { selected = e.name; m.close(true); });
      it.addEventListener('contextmenu', ev => {
        ev.preventDefault();
        if (e.origin !== 'custom' && e.origin !== 'community') return;
        popupMenu(asm, ev.clientX, ev.clientY, [{ label: t('delete_custom_preset'), action: async () => {
          await asm.api('equalizer.sonar.preset_delete', { channel, name: e.name });
          entries.splice(entries.indexOf(e), 1);
          if (selected === e.name) selected = null;
          filter();
        } }]);
      });
      list.append(it);
      if (e.name === selected) setTimeout(() => it.scrollIntoView({ block: 'nearest' }), 0);
    }
  };
  selected = current ?? null;
  search.addEventListener('input', filter);
  filter();
  setTimeout(() => search.focus(), 0);
  const ok = await m.result;
  return ok ? selected : null;
}

// _SavePresetDialog → the name, or null.
export async function savePresetDialog(asm) {
  const h = asm.h, t = k => asm.t('ui', k);
  const edit = h('input', { type: 'text', class: 'eq-dlg-input', placeholder: t('preset_name_placeholder') });
  const save = () => { const n = edit.value.trim(); if (!n) { edit.focus(); return; } m.close(n); };
  const m = modal(asm, 'eq-save-dlg',
    h('div', { class: 'eq-dlg-title' }, t('save_preset')),
    h('div', { class: 'eq-dlg-label' }, t('save_preset_label')), edit,
    h('div', { class: 'buttons' },
      h('button', { onclick: () => m.close(null) }, 'Cancel'),
      h('button', { class: 'accent', onclick: save }, 'Save')));
  edit.addEventListener('keydown', e => { if (e.key === 'Enter') save(); });
  setTimeout(() => edit.focus(), 0);
  return (await m.result) || null;
}

// PresetImportDialog → {name, tag} once a preset has been written, or null.
// link: an arctis-asm:// link to import straight away.
export async function importDialog(asm, channel, link = '') {
  const h = asm.h, t = k => asm.t('ui', k);
  const url = h('input', { type: 'text', class: 'eq-dlg-input', placeholder: t('import_url_placeholder') });
  const status = h('div', { class: 'eq-import-status' });
  const fileInput = h('input', { type: 'file', accept: '.json,application/json', hidden: true });
  const setStatus = (msg, error) => { status.textContent = msg; status.classList.toggle('error', !!error); };
  const errText = r => {
    if (!r.detail) return t(r.error_key);
    const d = r.detail.startsWith('@') ? t(r.detail.slice(1)) : r.detail;
    return `${t(r.error_key)}: ${d}`;
  };
  const finish = r => {
    if (r.ok) { setStatus(`${t('import_success')}: ${r.name} ${r.tag}`); m.close({ name: r.name, tag: r.tag }); }
    else setStatus(errText(r), true);
  };
  const importBtn = h('button', { class: 'accent eq-import-btn', onclick: async () => {
    const u = url.value.trim();
    if (!u) { setStatus(t('import_invalid_url'), true); return; }
    // A SteelSeries link is fetched over the network first.
    if (/^https?:/i.test(u)) { setStatus(t('import_downloading')); importBtn.disabled = true; }
    try { finish(await asm.api('equalizer.import.link', { channel, url: u })); }
    catch (e) { setStatus(`${t('import_invalid_url')}: ${e.message}`, true); }
    finally { importBtn.disabled = false; }
  } }, t('import_preset'));
  fileInput.addEventListener('change', async () => {
    const f = fileInput.files[0];
    fileInput.value = '';
    if (!f) return;
    const text = await f.text();
    try { finish(await asm.api('equalizer.import.file', { channel, filename: f.name, text })); }
    catch (e) { setStatus(`${t('import_invalid_url')}: ${e.message}`, true); }
  });
  const m = modal(asm, 'eq-import-dlg',
    h('div', { class: 'eq-dlg-title' }, t('import_preset')),
    h('div', { class: 'eq-dlg-label' }, t('import_preset_label')), url,
    h('button', { class: 'eq-plain-btn', onclick: () => fileInput.click() }, t('import_from_file')), fileInput,
    status, importBtn,
    h('button', { class: 'eq-plain-btn', onclick: () => asm.api('equalizer.open_url', { url: 'https://loteran.github.io/asm-presets/' }) }, t('browse_community')),
    h('div', { class: 'buttons' }, h('button', { onclick: () => m.close(null) }, 'Cancel')));
  url.addEventListener('keydown', e => { if (e.key === 'Enter') importBtn.click(); });
  setTimeout(() => url.focus(), 0);
  if (link) { url.value = link; setTimeout(() => importBtn.click(), 100); }
  return (await m.result) || null;
}

async function copyText(text) {
  try { await navigator.clipboard.writeText(text); return; } catch { /* fall back */ }
  const ta = document.createElement('textarea');
  ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0';
  document.body.append(ta); ta.select();
  try { document.execCommand('copy'); } finally { ta.remove(); }
}

// PresetExportDialog for {name, link, json_text, share_url}.
export function exportDialog(asm, ex) {
  const h = asm.h, t = k => asm.t('ui', k);
  const status = h('div', { class: 'eq-export-status' });
  let statusTimer = null;
  const flash = msg => { status.textContent = msg; clearTimeout(statusTimer); statusTimer = setTimeout(() => { status.textContent = ''; }, 2500); };
  const copyBtn = (label, text) => {
    const b = h('button', { class: 'eq-copy-btn' }, t(label));
    let timer = null;
    b.addEventListener('click', async () => {
      await copyText(text);
      b.textContent = '✓ ' + t('export_copied_short');
      clearTimeout(timer); timer = setTimeout(() => { b.textContent = t(label); }, 2000);
    });
    return b;
  };
  const section = k => h('div', { class: 'eq-export-section' }, t(k));
  const linkField = h('input', { type: 'text', class: 'eq-dlg-input eq-export-link', readonly: true, value: ex.link });
  const jsonView = h('textarea', { class: 'eq-export-json', readonly: true });
  jsonView.value = ex.json_text;
  const title = h('div', { class: 'eq-dlg-title' }, `${t('export_dialog_title')}: `, h('b', {}, ex.name));
  const m = modal(asm, 'eq-export-dlg', title,
    section('export_share_link'),
    h('div', { class: 'eq-row' }, linkField, copyBtn('export_copy_link', ex.link)),
    section('export_json_file'), jsonView,
    h('div', { class: 'eq-row' }, copyBtn('export_copy_json', ex.json_text),
      h('button', { onclick: async () => {
        try {
          const r = await asm.api('equalizer.export.save', { name: ex.name, text: ex.json_text, title: t('export_save_file') });
          if (r.path) flash(`✓ ${t('export_file_saved')}: ${r.file}`);
        } catch (e) { flash(e.message); }
      } }, t('export_save_file'))),
    section('share_to_community'),
    h('div', { class: 'eq-export-desc' }, t('share_community_desc')),
    h('button', { class: 'accent', onclick: async () => {
      const ok = await asm.dialog(h('div', { class: 'eq-dlg' },
        h('div', { class: 'eq-dlg-title' }, t('publish_confirm_title')),
        h('div', {}, asm.t('ui', 'publish_confirm_msg').replace('{name}', ex.name))),
      [{ label: 'Cancel', value: false }, { label: t('publish_confirm_yes'), value: true, accent: true }]);
      if (ok) asm.api('equalizer.open_url', { url: ex.share_url });
    } }, t('share_community_btn')),
    status,
    h('div', { class: 'buttons' }, h('button', { onclick: () => m.close() }, t('close'))));
  return m.result;
}
