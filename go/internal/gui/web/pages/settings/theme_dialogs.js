// theme_export_dialog.ThemeExportDialog and theme_import_dialog.ThemeImportDialog.

import { btn, copyText, modal, openURL, pickFile } from './common.js';

const COMMUNITY = 'https://loteran.github.io/asm-presets/';

function section(asm, text) { return asm.h('div', { class: 'th-section' }, text); }

// ThemeExportDialog(theme_name, colors).
export async function openThemeExportDialog(asm, name, colors) {
  const { t, h } = asm;
  const _t = k => t('ui', k);
  let data;
  try {
    data = await asm.api('theme.export', { name, colors });
  } catch (e) {
    asm.toast(String(e.message || e));
    return;
  }
  const m = modal({ title: _t('theme_export_title'), minWidth: 520 });
  m.body.style.padding = '20px 24px';
  m.body.style.gap = '16px';
  const timers = [];
  const later = (ms, fn) => timers.push(setTimeout(() => { if (!m.closed) fn(); }, ms));
  const header = h('div', { class: 'th-header' });
  header.append(_t('theme_export_title') + ': ', h('b', {}, name));
  const link = h('input', { type: 'text', readonly: true, class: 'th-input' });
  link.value = data.link;
  const copyLink = btn(_t('export_copy_link'), async () => {
    await copyText(data.link);
    copyLink.textContent = '✓ ' + _t('export_copied_short');
    later(2000, () => { copyLink.textContent = _t('export_copy_link'); });
  }, 'accent th-btn');
  copyLink.style.width = '110px';
  const copyIni = btn(_t('theme_export_copy_ini'), async () => {
    await copyText(data.ini);
    copyIni.textContent = '✓ ' + _t('export_copied_short');
    later(2000, () => { copyIni.textContent = _t('theme_export_copy_ini'); });
  }, 'plain bordered th-btn');
  const status = h('div', { class: 'asm-dlg-small' });
  const save = btn(_t('export_save_file'), async () => {
    const safe = name.replace(/\//g, '-').replace(/\\/g, '-');
    const path = await pickFile(asm, { mode: 'save', title: _t('export_save_file'), path: `~/${safe}.ini`, filter: 'Theme Files (*.ini)' });
    if (!path) return;
    try {
      const base = await asm.api('theme.write_file', { path, text: data.ini });
      status.textContent = `✓ ${_t('export_file_saved')}: ${base}`;
      later(2500, () => { status.textContent = ''; });
    } catch (e) { status.textContent = String(e.message || e); }
  }, 'accent th-btn');
  const publish = btn(_t('theme_share_community_btn'), () => {
    const q = new URLSearchParams({ submit: '1', type: 'theme', data: data.link, name });
    openURL(COMMUNITY + '?' + q.toString());
  }, 'accent th-btn');
  m.body.append(header,
    section(asm, _t('theme_export_share_link')),
    h('div', { class: 'th-row' }, link, copyLink),
    section(asm, _t('theme_export_ini_file')),
    h('div', { class: 'th-row end' }, copyIni, save),
    section(asm, _t('theme_share_to_community')),
    h('div', { class: 'asm-dlg-small' }, _t('theme_share_community_desc')),
    h('div', { class: 'th-row end' }, publish),
    status,
    h('div', { class: 'asm-dlg-buttons' }, btn(t('ui', 'close'), () => m.close(false))));
  await m.done;
  timers.forEach(clearTimeout);
}

// ThemeImportDialog → the imported theme id, or null.
export async function openThemeImportDialog(asm) {
  const { t, h } = asm;
  const _t = k => t('ui', k);
  const m = modal({ title: _t('theme_import_title'), minWidth: 480 });
  m.body.style.padding = '20px 24px';
  m.body.style.gap = '12px';
  const url = h('input', { type: 'text', class: 'th-input', placeholder: _t('theme_import_url_placeholder') });
  const status = h('div', { class: 'th-status' });
  const setStatus = (msg, error = false) => { status.textContent = msg; status.classList.toggle('error', error); };
  const file = h('input', { type: 'file', accept: '.ini', hidden: true });
  file.addEventListener('change', async () => {
    const f = file.files[0];
    file.value = '';
    if (!f) return;
    try {
      const id = await asm.api('theme.import_file', { text: await f.text(), stem: f.name.replace(/\.[^.]*$/, '') });
      m.close(id);
    } catch (e) {
      setStatus(`${_t('theme_import_invalid')}: ${e.message || e}`, true);
    }
  });
  const browse = btn(_t('theme_import_from_file'), async () => {
    // A native chooser gives a path the backend reads; otherwise the page's
    // own file picker hands over the file's text.
    let r = null;
    try { r = await asm.api('settings.pick_file', { mode: 'open', title: _t('theme_import_from_file'), path: '~/', filter: t('ui', 'theme_ini_filter') }); } catch { r = null; }
    if (!r || r.fallback) { file.click(); return; }
    if (!r.path) return;
    try {
      m.close(await asm.api('theme.import_file', { path: r.path }));
    } catch (e) {
      setStatus(`${_t('theme_import_invalid')}: ${e.message || e}`, true);
    }
  }, 'plain bordered th-btn');
  const importBtn = btn(_t('theme_import'), async () => {
    const u = url.value.trim();
    if (!u) { setStatus(_t('theme_import_invalid'), true); return; }
    let r;
    try { r = await asm.api('theme.import_link', { url: u }); } catch (e) {
      setStatus(`${_t('theme_import_invalid')}: ${e.message || e}`, true);
      return;
    }
    if (r.invalid) { setStatus(_t('theme_import_invalid'), true); return; }
    setStatus(_t('theme_import_success').replace('{name}', r.name));
    m.close(r.id);
  }, 'accent th-import');
  const community = btn(_t('theme_browse_community'), () => openURL(COMMUNITY), 'plain bordered th-btn');
  const label = h('div', { class: 'th-header' }, _t('theme_import_label'));
  m.body.append(label, url, browse, file, status, importBtn, community,
    h('div', { class: 'asm-dlg-buttons' }, btn(t('ui', 'cancel'), () => m.close(null))));
  url.focus();
  return (await m.done) || null;
}
