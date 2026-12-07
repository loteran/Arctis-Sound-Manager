// theme_editor_page.ThemeEditorPage: create or edit a user theme, with a
// live preview; the Settings page opens it with
// asm.navigate('theme_editor', {new: true} | {edit: id}).

import { btn, loadCSS, modal } from './settings/common.js';
import { openThemeExportDialog } from './settings/theme_dialogs.js';

loadCSS('pages/theme_editor.css');

const A = {};
let page = null;

function themeLabels(asm) {
  // all_theme_labels(): system, the built-ins, then user themes by label.
  const list = asm.themeList();
  const out = [];
  if (!list) return out;
  for (const id of list.order) out.push([id, id === 'system' ? asm.t('ui', 'theme_follow_system') : list.labels[id]]);
  for (const u of list.user) out.push([u.id, u.label]);
  return out;
}

function themeLabel(asm, id) {
  const list = asm.themeList();
  if (!list) return id;
  if (id === 'system') return asm.t('ui', 'theme_follow_system');
  if (id in list.labels) return list.labels[id];
  const u = list.user.find(x => x.id === id);
  return u ? u.label : id;
}

const HEX = /^#[0-9a-fA-F]{6}$/;

// ColorPickerRow: label + swatch + hex code.
class ColorPickerRow {
  constructor(asm, key, label, onchange) {
    const { h } = asm;
    this.color = '#000000';
    this.input = h('input', { type: 'color', class: 'te-swatch', title: label });
    this.input.addEventListener('change', () => {
      this.set(this.input.value);
      onchange(key, this.color);
    });
    this.hex = h('span', { class: 'te-hex' }, this.color);
    this.el = h('div', { class: 'te-row' }, h('span', { class: 'te-label' }, label), this.input, this.hex);
  }

  set(hex) {
    this.color = hex;
    this.input.value = HEX.test(hex) ? hex.toLowerCase() : '#000000';
    this.input.style.backgroundColor = hex;
    this.hex.textContent = hex;
  }
}

class ThemeEditorPage {
  constructor(asm, el) {
    this.asm = asm;
    this.editingId = null;
    this.themeBeforeEdit = 'steelseries';
    this.colors = { ...asm.themeColors('steelseries') };
    this.rows = new Map();
    const { h, t } = asm;
    const _t = k => t('ui', k);

    this.root = h('div', { class: 'te-page' });
    const content = h('div', { class: 'te-content' });
    this.root.append(content);
    el.append(this.root);

    content.append(h('div', { class: 'te-title' }, _t('theme_editor_title')));

    this.name = h('input', { type: 'text', class: 'te-name', maxlength: 40, placeholder: _t('theme_name_placeholder') });
    content.append(h('div', { class: 'te-line' }, h('span', { class: 'te-line-label' }, _t('theme_name')), this.name));

    this.dup = h('select', { class: 'te-dup' });
    this.dup.addEventListener('change', () => {
      if (this.dup.value) this.loadColors(asm.themeColors(this.dup.value));
    });
    this.dupRow = h('div', { class: 'te-line te-dup-row' }, h('span', { class: 'te-line-label' }, _t('theme_duplicate_from')), this.dup);
    content.append(this.dupRow);

    this.groups = h('div', { class: 'te-groups' });
    content.append(this.groups);

    const buttons = h('div', { class: 'te-buttons' },
      btn(_t('theme_cancel'), () => this.onCancel(), 'plain te-btn'),
      btn(_t('theme_editor_export'), () => this.onExport(), 'plain te-btn'),
      btn(_t('theme_save'), () => this.onSave(), 'accent te-btn'));
    content.append(buttons);

    this.ready = asm.api('theme.meta').then(meta => this.buildGroups(meta)).catch(e => console.error(e));
  }

  buildGroups(meta) {
    const { h, t } = this.asm;
    for (const g of meta.groups) {
      this.groups.append(h('div', { class: 'te-group-title' }, t('ui', g.key)));
      const grid = h('div', { class: 'te-grid' });
      for (const key of g.keys) {
        const row = new ColorPickerRow(this.asm, key, t('ui', meta.labels[key] || key), (k, v) => this.onColorChanged(k, v));
        row.set(this.colors[key] || '#000000');
        this.rows.set(key, row);
        grid.append(row.el);
      }
      this.groups.append(grid);
    }
    this.keys = meta.groups.flatMap(g => g.keys);
  }

  themeKeys() { return this.asm.themeList()?.keys || this.keys || Object.keys(this.colors); }

  loadColors(colors) {
    for (const key of this.themeKeys()) {
      const v = colors[key] || '#000000';
      this.colors[key] = v;
      this.rows.get(key)?.set(v);
    }
  }

  currentColors() {
    const out = {};
    for (const key of this.themeKeys()) out[key] = this.colors[key] || '#000000';
    return out;
  }

  rebuildDuplicateCombo() {
    const { h } = this.asm;
    this.dup.replaceChildren(...themeLabels(this.asm).map(([id, label]) => h('option', { value: id }, label)));
  }

  async openForNew(base) {
    this.editingId = null;
    this.name.value = '';
    this.dupRow.hidden = false;
    this.rebuildDuplicateCombo();
    if ([...this.dup.options].some(o => o.value === base)) this.dup.value = base;
    this.loadColors(this.asm.themeColors(base));
  }

  openForEdit(id) {
    this.editingId = id;
    this.name.value = themeLabel(this.asm, id);
    this.dupRow.hidden = true;
    this.loadColors(this.asm.themeColors(id));
  }

  onColorChanged(key, value) {
    this.colors[key] = value;
    // _schedule_preview: each change previews 150 ms later.
    const snapshot = { ...this.colors };
    setTimeout(() => { if (A.visible) this.asm.applyColors(snapshot); }, 150);
  }

  async message(title, text) {
    const m = modal({ title, minWidth: 360 });
    m.body.append(this.asm.h('div', { class: 'asm-dlg-text' }, text),
      this.asm.h('div', { class: 'asm-dlg-buttons' }, btn('OK', () => m.close(true), 'accent')));
    await m.done;
  }

  async onSave() {
    const { t } = this.asm;
    const name = this.name.value.trim();
    if (!name) {
      await this.message(t('ui', 'theme_name'), t('ui', 'theme_name_placeholder'));
      return;
    }
    let id;
    try {
      id = await this.asm.api('theme.save', { label: name, colors: this.currentColors(), ...(this.editingId ? { id: this.editingId } : {}) });
    } catch (e) {
      await this.message(t('ui', 'error'), String(e.message || e));
      return;
    }
    // main_app._on_theme_saved: apply and persist, back to Settings.
    await this.asm.loadThemes().catch(e => console.error(e));
    this.asm.applyTheme(id);
    this.asm.api('general.set', { name: 'theme', value: id }).catch(e => console.error(e));
    this.asm.navigate('settings');
  }

  onCancel() {
    this.asm.applyTheme(this.themeBeforeEdit);
    this.asm.navigate('settings');
  }

  onExport() {
    openThemeExportDialog(this.asm, this.name.value.trim() || 'My Theme', this.currentColors());
  }
}

export function mount(el, asm) {
  A.asm = asm;
  page = new ThemeEditorPage(asm, el);
}

export async function show(arg) {
  A.visible = true;
  if (!page || !arg) return;
  const asm = page.asm;
  await page.ready;
  await asm.loadThemes().catch(e => console.error(e));
  let theme = asm.currentTheme();
  try { theme = (await asm.api('general.get')).theme || theme; } catch { /* keep the applied one */ }
  page.themeBeforeEdit = theme;
  if (arg.edit) page.openForEdit(arg.edit);
  else page.openForNew(theme);
  page.root.scrollTop = 0;
}

export function hide() { A.visible = false; }
