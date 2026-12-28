// device_page.DevicePage — the Settings page: the Events card, then the
// General, Interface & Tray, "Without a SteelSeries headset" and Advanced
// cards of "general" settings, with the language, telemetry, update check
// and theme controls.

import { dialog } from '../app.js';
import { loadCSS, onSettings, onStatus, startFeed } from './headset/common.js';
import { SettingsWidget, dualState, statusKeyNames } from './headset/settings_widget.js';
import { EVENT_GENERAL_KEYS, EventsSection } from './settings/events.js';
import { modal, btn, openURL } from './settings/common.js';
import { openMultiInstallWarning, openPackageUpdateDialog, openPpaStuckDialog, openFirstRunDialog, runStartupDialogs, watchPermissionError } from './settings/dialogs.js';
import { openThemeExportDialog, openThemeImportDialog } from './settings/theme_dialogs.js';

const INTERFACE_KEYS = ['systray_show_battery', 'systray_chatmix_osd', 'systray_master_osd', 'systray_icon_color'];
const SHOWN_ELSEWHERE = ['external_output_device', 'hrir_id', 'preferred_device', 'micro_input_source'];
const GENERIC_KEYS = ['generic_device_mode', 'generic_output_device', 'generic_input_device'];
const ADVANCED_KEYS = ['pipewire_quantum', 'behaviour_watch'];
const COMPACT_LABEL_WIDTH = 200;

let A = null;
let page = null;

class DevicePage {
  constructor(asm, root) {
    A = asm;
    const { h, t } = asm;
    this.asm = asm;
    this.groups = [];
    this.updateURL = '';
    this.wheelURL = '';
    const content = h('div', { class: 'st-content' });
    root.append(content);
    content.append(h('div', { class: 'st-section-title' }, t('ui', 'general_settings')));

    this.events = new EventsSection(asm);
    content.append(this.card(t('ui', 'events_title'), this.events.el));

    // ── General ──
    const general = this.addCard(content, 'settings_group_general');
    this.langCombo = h('select', { class: 'st-lang' });
    this.langCombo.addEventListener('change', () => this.onLangCombo());
    this.langCodes = [];
    this.rebuildLangCombo();
    general.append(this.row(t('ui', 'language'), this.langCombo));
    const shortcuts = h('button', { class: 'st-btn st-check' }, t('ui', 'events_change') + '…');
    shortcuts.addEventListener('click', () => openShortcuts());
    if (!asm.mac) general.append(this.row(t('ui', 'device_shortcuts'), shortcuts));
    else general.append(this.row(t('ui', 'daemon'), this.restartButton()));

    this.telemetryToggle = dualState(asm, {
      offText: t('settings_values', 'off'), onText: t('settings_values', 'on'), on: false, accent: true,
      onchange: on => asm.api('settings.telemetry.set', { value: on }).catch(e => console.error(e)),
    });
    asm.api('settings.telemetry.get').then(v => this.telemetryToggle.setState(v === true)).catch(() => {});
    if (!asm.mac) general.append(this.row(t('ui', 'telemetry_setting'), this.telemetryToggle));

    this.generalWidget = this.addGroup(general, null,
      [...INTERFACE_KEYS, ...SHOWN_ELSEWHERE, ...GENERIC_KEYS, ...ADVANCED_KEYS, ...EVENT_GENERAL_KEYS]);

    this.checkBtn = h('button', { class: 'st-btn st-check' }, t('ui', 'check_for_updates'));
    this.checkBtn.addEventListener('click', () => this.onCheckUpdate());
    this.updateStatus = h('span', { class: 'st-update-status' });
    this.updateStatus.addEventListener('click', () => { if (this.updateStatus.classList.contains('link')) this.doInstallUpdate(); });
    const updRow = this.row(t('ui', 'check_for_updates'), this.checkBtn);
    updRow.insertBefore(this.updateStatus, updRow.lastChild);
    this.updateStatus.style.flex = '1';
    general.append(updRow);

    // ── Interface & tray ──
    const iface = this.addCard(content, 'settings_group_interface');
    this.themeCombo = h('select', { class: 'st-theme' });
    this.themeCombo.addEventListener('change', () => this.onThemeComboChanged());
    iface.append(this.row(t('ui', 'theme'), this.themeCombo));
    const tb = (key, fn) => { const b = h('button', { class: 'st-btn st-theme-btn' }, t('ui', key)); b.addEventListener('click', fn); return b; };
    this.themeCreate = tb('theme_create', () => asm.navigate('theme_editor', { new: true }));
    this.themeEdit = tb('theme_edit', () => asm.navigate('theme_editor', { edit: this.themeCombo.value || '' }));
    this.themeDelete = tb('theme_delete', () => this.onThemeDelete());
    this.themeExport = tb('theme_export', () => this.onThemeExport());
    this.themeImport = tb('theme_import', () => this.onThemeImport());
    iface.append(this.row('', h('div', { class: 'st-theme-btns' },
      this.themeCreate, this.themeEdit, this.themeDelete, this.themeExport, this.themeImport)));
    this.addGroup(iface, INTERFACE_KEYS);

    this.genericGroup = this.addGroup(this.addCard(content, 'settings_group_generic'), GENERIC_KEYS);
    this.genericGroup.onRefreshed = () => this.applyGenericVisibility();
    if (!asm.mac) { // PipeWire's
      const advanced = this.addCard(content, 'settings_group_advanced');
      this.addGroup(advanced, ADVANCED_KEYS);
      const findings = h('button', { class: 'st-btn' }, t('ui', 'behaviour_watch_show'));
      findings.addEventListener('click', () => this.showWatchFindings());
      advanced.append(this.row('', findings));
    }

    asm.api('general.get').then(g => this.refreshThemeCombo(g.theme)).catch(() => this.refreshThemeCombo(asm.currentTheme()));
  }

  // On a Mac no service manager restarts the daemon.
  restartButton() {
    const { api, h, t, toast } = this.asm;
    const button = h('button', { class: 'st-btn st-check', title: t('ui', 'restart_daemon_hint') },
      t('ui', 'restart_daemon_button'));
    button.addEventListener('click', async () => {
      button.disabled = true;
      toast(t('ui', 'restart_daemon_progress'), 15000);
      const ok = await api('daemon.restart').catch(() => false);
      toast(t('ui', ok ? 'restart_daemon_done' : 'restart_daemon_failed'), 4000);
      button.disabled = false;
    });
    return button;
  }

  async showWatchFindings() {
    const { h, t } = this.asm;
    const found = await this.asm.api('settings.watch.findings').catch(() => ({ lines: [] }));
    const lines = found.lines.length ? found.lines
      : [t('ui', found.on ? 'behaviour_watch_none' : 'behaviour_watch_off')];
    if (!found.reachable) lines.push(t('ui', 'behaviour_watch_unreachable'));
    dialog(h('div', {}, h('h3', {}, t('ui', 'behaviour_watch_title')), lines.map(l => h('p', {}, l))));
  }

  card(title, body) {
    const { h } = this.asm;
    return h('div', { class: 'hs-card st-card' }, h('div', { class: 'hs-card-title' }, title), body);
  }

  addCard(content, titleKey) {
    const body = this.asm.h('div', { class: 'st-card-body' });
    content.append(this.card(this.asm.t('ui', titleKey), body));
    return body;
  }

  row(label, control) {
    const { h } = this.asm;
    const text = h('span', { class: 'hs-row-label' }, label);
    text.style.width = COMPACT_LABEL_WIDTH + 'px';
    return h('div', { class: 'hs-row' + (label ? '' : ' st-more') }, text, control, h('span', { class: 'hs-stretch' }));
  }

  addGroup(parent, keys, exclude = []) {
    const w = new SettingsWidget(this.asm, { section: 'general', keys, exclude, compact: true });
    parent.append(w.el);
    this.groups.push(w);
    return w;
  }

  shown() {
    for (const g of this.groups) g.shown();
    this.events.shown();
  }

  updateStatusPayload(status) {
    this.events.updateStatus(status);
    const keys = statusKeyNames(status);
    for (const g of this.groups) g.setAvailableStatusKeys(keys);
  }

  updateSettings(settings) {
    this.events.updateSettings(settings);
    for (const g of this.groups) g.updateSettings(settings);
    this.applyGenericVisibility(settings);
  }

  // The no-headset mode's devices mean nothing until that mode is on.
  applyGenericVisibility(settings = this.lastSettings) {
    this.lastSettings = settings;
    const general = (settings && settings.general) || {};
    const mode = !!general.generic_device_mode;
    for (const key of ['generic_output_device', 'generic_input_device']) {
      const row = this.genericGroup.widgets.get(key);
      if (row) row.hidden = !mode;
    }
  }

  // ── Language ──
  async rebuildLangCombo() {
    let codes = [];
    try { codes = await this.asm.api('i18n.languages'); } catch { codes = ['en']; }
    this.langCodes = codes;
    this.langCombo.replaceChildren(...codes.map(c =>
      this.asm.h('option', { value: c }, c === 'en' ? 'English' : this.asm.languageName(c))));
    const cur = this.asm.language();
    if (codes.includes(cur)) this.langCombo.value = cur;
  }

  async onLangCombo() {
    const code = this.langCombo.value;
    if (!code || code === this.asm.language()) return;
    await this.asm.api('i18n.set', { lang: code });
    await this.asm.loadLanguage(code);
    const m = modal({ title: 'Language / Langue / Idioma', minWidth: 360 });
    m.body.append(this.asm.h('div', { class: 'asm-dlg-text st-info' }, this.asm.t('ui', 'language_changed')),
      this.asm.h('div', { class: 'asm-dlg-buttons' }, btn('OK', () => m.close(true), 'accent')));
    await m.done;
  }

  // ── Theme selector ──
  async refreshThemeCombo(selected) {
    const { h, t } = this.asm;
    const list = await this.asm.loadThemes();
    const opts = [];
    for (const id of list.order) opts.push([id, id === 'system' ? t('ui', 'theme_follow_system') : list.labels[id]]);
    for (const u of list.user) opts.push([u.id, u.label]);
    this.themeCombo.replaceChildren(...opts.map(([id, label]) => h('option', { value: id }, label)));
    if (selected && opts.some(([id]) => id === selected)) this.themeCombo.value = selected;
    this.updateThemeButtons();
  }

  isBuiltin(id) { const l = this.asm.themeList(); return id === 'system' || (l && id in l.labels); }

  updateThemeButtons() {
    const id = this.themeCombo.value;
    const user = !!id && !this.isBuiltin(id);
    this.themeEdit.disabled = !user;
    this.themeDelete.disabled = !user;
    this.themeExport.disabled = !id;
  }

  // sig_theme_changed → main_app._apply_theme(id): apply and save.
  applyTheme(id) {
    this.asm.applyTheme(id);
    this.asm.api('general.set', { name: 'theme', value: id }).catch(e => console.error(e));
  }

  onThemeComboChanged() {
    const id = this.themeCombo.value;
    if (!id) return;
    this.updateThemeButtons();
    this.applyTheme(id);
  }

  async onThemeDelete() {
    const id = this.themeCombo.value;
    if (!id || this.isBuiltin(id)) return;
    const name = this.themeCombo.selectedOptions[0]?.textContent || id;
    const m = modal({ minWidth: 360 });
    let yes;
    m.body.append(this.asm.h('div', { class: 'asm-dlg-text st-info' }, this.asm.t('ui', 'theme_delete_confirm').replace('{name}', name)),
      this.asm.h('div', { class: 'asm-dlg-buttons' }, btn('Yes', () => m.close(true)), yes = btn('No', () => m.close(false), 'accent')));
    yes.focus();
    if ((await m.done) !== true) return;
    try { await this.asm.api('theme.delete', { id }); } catch (e) { this.asm.toast(e.message); return; }
    await this.refreshThemeCombo('steelseries');
    this.applyTheme('steelseries');
  }

  async onThemeExport() {
    const id = this.themeCombo.value;
    if (!id) return;
    const th = await this.asm.api('theme.get', { id });
    await openThemeExportDialog(this.asm, th.label, th.colors);
  }

  async onThemeImport() {
    this.useImportedTheme(await openThemeImportDialog(this.asm));
  }
  async useImportedTheme(id) {
    if (!id) return;
    await this.refreshThemeCombo(id);
    this.applyTheme(id);
  }

  // ── Updates ──
  async onCheckUpdate() {
    const { t } = this.asm;
    this.checkBtn.disabled = true;
    this.checkBtn.textContent = t('ui', 'checking_updates');
    this.setUpdateStatus('', 'muted');
    this.updateURL = '';
    let r = { version: '', url: '', wheel_url: '' };
    try { r = await this.asm.api('settings.update.check', { force: true }); } catch { /* no offer */ }
    this.checkBtn.disabled = false;
    this.checkBtn.textContent = t('ui', 'check_for_updates');
    if (r.version) {
      this.updateURL = r.url;
      this.wheelURL = r.wheel_url;
      this.setUpdateStatus(`${r.version} available — click to install`, 'link');
    } else {
      this.setUpdateStatus(t('ui', 'up_to_date'), 'muted');
    }
    this.asm.emit('update-result', r);
  }

  setUpdateStatus(text, kind) {
    this.updateStatus.textContent = text;
    this.updateStatus.className = 'st-update-status ' + kind;
  }

  async doInstallUpdate() {
    const { t } = this.asm;
    const plan = await this.asm.api('settings.update.plan');
    if (plan.multi) { await openMultiInstallWarning(this.asm, plan.methods, plan.clean_cmd); return; }
    if (plan.ppa_stuck) { await openPpaStuckDialog(this.asm, plan.ppa_stuck, plan.cmd); return; }
    if (plan.cmd) { await openPackageUpdateDialog(this.asm, plan.cmd, plan.terminal); return; }
    if (!this.wheelURL) { openURL(this.updateURL); return; }
    this.setUpdateStatus(t('ui', 'update_installing'), 'muted');
    let r;
    try { r = await this.asm.api('settings.update.install_wheel', { url: this.wheelURL }); } catch (e) { r = { ok: false, error: e.message }; }
    if (r.ok) {
      this.setUpdateStatus(t('ui', 'update_installed_setup'), 'muted');
      await openFirstRunDialog(this.asm);
      await this.asm.api('settings.update.restart');
    } else {
      this.setUpdateStatus(`Update failed: ${r.error}`, 'error');
    }
  }
}

export async function mount(el, asm) {
  loadCSS('pages/headset.css');
  loadCSS('pages/settings.css');
  el.classList.add('st-page');
  startFeed(asm);
  page = new DevicePage(asm, el);
  onSettings(s => page.updateSettings(s));
  onStatus(s => page.updateStatusPayload(s));
  asm.on('language-applied', () => page.rebuildLangCombo());
}

export function show() {
  page?.shown();
  // The theme editor saves / cancels back here (refresh_theme_combo).
  if (page) page.refreshThemeCombo(A.currentTheme());
}

// For the window's start-up (scripts/gui.py's dialogs and main_app's USB
// permission watch): app.js can call these once the window is up.
export { runStartupDialogs, watchPermissionError };

// A theme imported from an arctis-asm:// link.
export function themeImported(id) { return page?.useImportedTheme(id); }

// The shortcuts that switch devices, also from the tray's menu.
export async function openShortcuts() {
  const { openShortcutsDialog } = await import('./settings/shortcuts_dialog.js');
  return openShortcutsDialog(A).catch(e => A.toast(e.message));
}

// The home banner's "Install update" (HomePage._do_install_update).
export function installUpdate(d) {
  if (!page || !d) return;
  page.updateURL = d.url || '';
  page.wheelURL = d.wheel_url || '';
  return page.doInstallUpdate();
}
