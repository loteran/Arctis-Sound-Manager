// settings_widget.QSettingsWidget: the rows of one D-Bus settings section
// (toggle, slider, button group, select), written back through SetSetting.

import { changeSetting, mappingEntries, pyEq, pyStr, pyTruthy, requestListOptions } from './common.js';

// Lists that change while the app runs, re-requested whenever the panel is
// shown (#106, #199).
const REFRESHABLE_OPTION_SOURCES = new Set([
  'external_audio_devices', 'pulse_audio_devices', 'pulse_audio_sources', 'connected_arctis_devices',
]);
const COMPACT_MAX_BUTTONS = 4;
const COMPACT_MAX_BUTTON_TEXT = 70;
const COMPACT_LABEL_WIDTH = 200;
const COMPACT_SLIDER_WIDTH = 240;
const COMPACT_SELECT_WIDTH = 320;
const TYPES = new Set(['slider', 'toggle', 'select', 'button_group']);

// ConfigSetting(name, **kwargs): an unknown type becomes None (hidden).
function configSetting(name, kwargs) {
  const c = { ...kwargs, name };
  c.type = TYPES.has(kwargs.type) ? kwargs.type : null;
  return c;
}

const parseKey = k => (typeof k === 'string' && k.startsWith('0x') ? parseInt(k, 16) : parseInt(k, 10));
// int(value) for a stored button-group value.
const intValue = v => (typeof v === 'string' ? parseKey(v) : (typeof v === 'boolean' ? +v : Math.trunc(v)));
// int() of a visible_when operand.
const pyInt = v => (typeof v === 'boolean' ? +v : typeof v === 'string' ? parseInt(v, 10) : Math.trunc(v));

// QDualState: the switch and the label of its state beside it. accent: the
// switch fills with TOGGLE_ON when on; otherwise both states look alike.
export function dualState(asm, { offText, onText, on, accent, onchange }) {
  const input = asm.h('input', { type: 'checkbox' });
  input.checked = !!on;
  const label = asm.h('span', { class: 'hs-dual-label' }, on ? onText : offText);
  const sw = asm.h('label', { class: 'hs-toggle' + ((accent || !onText) ? ' accent' : '') }, input, asm.h('span'));
  input.addEventListener('change', () => {
    label.textContent = input.checked ? onText : offText;
    onchange?.(input.checked);
  });
  const el = asm.h('div', { class: 'hs-dual' }, sw, label);
  // set_state: move it in code, without reporting a user action.
  el.setState = checked => { input.checked = !!checked; label.textContent = checked ? onText : offText; };
  el.input = input;
  return el;
}

// About PipeWire, or what floats over a Linux desktop.
const LINUX_SETTINGS = new Set(['external_max_channels', 'pipewire_quantum', 'behaviour_watch',
  'systray_chatmix_osd', 'systray_master_osd', 'systray_icon_color']);

export class SettingsWidget {
  // section: the D-Bus settings section ("device", "dac"); title: an i18n
  // ui key shown bold above the rows, or null; keys / exclude limit the
  // panel; compact sizes controls to their content (Devices page cards).
  constructor(asm, { title = null, section, keys = null, exclude = [], compact = false, labels = {} }) {
    this.asm = asm;
    this.keys = keys ? [...keys] : null;
    this.exclude = new Set(exclude);
    this.compact = compact;
    this.labels = { ...labels };
    this.controlsOnly = false;
    this.section = section;
    this.settings = {};
    this.settingsConfig = null;
    this.widgets = new Map();
    this.optionLists = {};
    this.availableStatusKeys = new Set();
    this.pending = new Set();
    this.el = asm.h('div', { class: 'hs-settings' + (compact ? ' compact' : '') });
    if (title) this.el.append(asm.h('div', { class: 'hs-settings-title' }, asm.t('ui', title)));
    this.main = asm.h('div', { class: 'hs-settings-main' });
    this.el.append(this.main);
  }

  inScope(name) {
    if (this.asm.mac && LINUX_SETTINGS.has(name)) return false;
    if (this.exclude.has(name)) return false;
    return this.keys === null || this.keys.includes(name);
  }

  orderedSettings() {
    if (this.keys === null) return Object.entries(this.settings).filter(([k]) => !this.exclude.has(k));
    return this.keys.filter(k => Object.hasOwn(this.settings, k)).map(k => [k, this.settings[k]]);
  }

  // showEvent: re-request the lists that change while the app runs.
  shown() {
    if (!this.settingsConfig) return;
    for (const c of Object.values(this.settingsConfig)) {
      if (c.type === 'select' && REFRESHABLE_OPTION_SOURCES.has(c.options_source)) this.requestList(c.options_source, true);
    }
  }

  async requestList(source, force = false) {
    if (this.pending.has(source) && !force) return;
    this.pending.add(source);
    const r = await requestListOptions(source);
    this.pending.delete(source);
    if (r) this.onOptionsListReceived(r);
  }

  onOptionsListReceived({ name, list }) {
    if (typeof name === 'string' && Array.isArray(list)) this.optionLists[name] = list;
    this.refreshPanel();
  }

  // set_available_status_keys: rebuild only when the set changes.
  setAvailableStatusKeys(keys) {
    const next = new Set(keys);
    if (next.size === this.availableStatusKeys.size && [...next].every(k => this.availableStatusKeys.has(k))) return;
    this.availableStatusKeys = next;
    if (this.settingsConfig && Object.keys(this.settingsConfig).length) this.refreshPanel();
  }

  optionAvailable(config, value) {
    const req = config.option_requires_status;
    if (!pyTruthy(req)) return true;
    const required = req[value] ?? req[String(value)];
    if (!pyTruthy(required)) return true;
    const names = typeof required === 'string' ? [required] : required;
    return names.some(n => this.availableStatusKeys.has(n));
  }

  applyConditionalVisibility() {
    for (const [name, widget] of this.widgets) {
      const config = this.settingsConfig[name];
      if (!config || config.visible_when == null) continue;
      const visible = Object.entries(config.visible_when).every(([dep, val]) =>
        pyInt(this.settings[dep] ?? -1) === pyInt(val));
      widget.hidden = !visible;
    }
    this.applyInertWarnings();
  }

  applyInertWarnings() {
    for (const [name, widget] of this.widgets) {
      const config = this.settingsConfig[name];
      if (!config || config.inert_without == null) continue;
      const inert = pyTruthy(this.settings[name]) && !pyTruthy(this.settings[config.inert_without]);
      const note = widget.querySelector('.hs-inert-note');
      if (!note) continue;
      note.textContent = inert ? this.asm.t('settings_values', 'setting_inert_without') : '';
      note.hidden = !inert;
    }
  }

  refreshPanel() {
    for (const w of this.widgets.values()) w.remove();
    this.widgets.clear();
    for (const [name, value] of this.orderedSettings()) {
      const config = this.settingsConfig?.[name];
      if (!config || pyTruthy(config.hidden) || config.type === null) continue;
      const widget = this.getWidget(config, value);
      if (!widget) continue;
      this.widgets.set(name, widget);
      this.main.append(widget);
    }
    this.applyConditionalVisibility();
    // rows are rebuilt here (e.g. when an option list arrives): let the
    // owner re-apply what it hides on top
    this.onRefreshed?.();
  }

  updateSettings(newSettings) {
    this.settingsConfig = {};
    for (const [name, kwargs] of Object.entries(newSettings.settings_config || {})) {
      if (!this.inScope(name)) continue;
      const c = configSetting(name, kwargs || {});
      this.settingsConfig[name] = c;
      if (c.type === 'select' && !(c.options_source in this.optionLists)) this.requestList(c.options_source);
    }
    const s = newSettings[this.section];
    if (s == null || pyEq(s, this.settings)) return;
    for (const [k, w] of [...this.widgets]) {
      if (!Object.hasOwn(s, k)) { w.remove(); this.widgets.delete(k); }
    }
    this.settings = structuredClone(s);
    this.refreshPanel();
  }

  onSettingsUpdated(config, value) {
    this.settings[config.name] = value;
    this.applyConditionalVisibility();
    let v = value;
    if (config.type === 'toggle') v = value ? (config.values?.on ?? true) : (config.values?.off ?? false);
    changeSetting(config.name, v);
  }

  tooLongForButtons(config) {
    const m = mappingEntries(config);
    if (m.length > COMPACT_MAX_BUTTONS) return true;
    const text = m.reduce((n, [, label]) => n + this.asm.t('settings_values', label).length, 0);
    return text > COMPACT_MAX_BUTTON_TEXT;
  }

  getWidget(config, value) {
    const { h, t } = this.asm;
    let widget = null;
    if (config.type === 'toggle') {
      const vals = config.values || {};
      const offLabel = vals.off_label ?? 'off', onLabel = vals.on_label ?? 'on';
      widget = dualState(this.asm, {
        offText: t('settings_values', offLabel), onText: t('settings_values', onLabel),
        on: pyEq(value, vals.on ?? true), accent: offLabel === 'off' && onLabel === 'on',
        onchange: on => this.onSettingsUpdated(config, on),
      });
    } else if (config.type === 'slider') {
      const mapping = config.values_mapping || {};
      const text = v => t('settings_values', pyStr(mapping[pyStr(v)] ?? v));
      const slider = h('input', { type: 'range', min: config.min, max: config.max, step: config.step || 1 });
      slider.value = Math.trunc(parseFloat(value));
      this.asm.syncRange(slider);
      if (this.compact) slider.style.width = COMPACT_SLIDER_WIDTH + 'px';
      const label = h('span', { class: 'hs-slider-value' }, text(value));
      label.style.width = (this.compact ? 40 : 80) + 'px';
      let last = +slider.value;
      slider.addEventListener('input', () => {
        const v = +slider.value;
        if (v === last) return;
        last = v;
        label.textContent = text(v);
        this.onSettingsUpdated(config, v);
      });
      widget = h('div', { class: 'hs-slider' + (this.compact ? '' : ' wide') }, slider, label);
    } else if (config.type === 'button_group' && this.compact && this.tooLongForButtons(config)) {
      widget = this.buttonGroupAsCombo(config, value);
    } else if (config.type === 'button_group') {
      const current = intValue(value);
      const entries = [];
      widget = h('div', { class: 'hs-btn-group' });
      for (const [rawKey, labelKey] of mappingEntries(config)) {
        const v = parseKey(rawKey);
        const btn = h('button', { class: 'hs-seg' + (v === current ? ' active' : '') }, t('settings_values', labelKey));
        if (!this.optionAvailable(config, v)) {
          btn.disabled = true;
          btn.title = t('settings_values', 'option_unavailable_status');
        }
        btn.addEventListener('click', () => {
          this.onSettingsUpdated(config, v);
          for (const [ev, eb] of entries) eb.classList.toggle('active', ev === v);
        });
        entries.push([v, btn]);
        widget.append(btn);
      }
    } else if (config.type === 'select') {
      const sel = h('select', { class: 'hs-select' });
      const options = this.optionLists[config.options_source] || [];
      if (options.length) {
        options.forEach(o => sel.append(h('option', {}, optionLabel(this.asm, o))));
        const idx = options.findIndex(o => pyEq(o.id, value));
        sel.selectedIndex = idx;
      } else sel.selectedIndex = -1;
      sel.addEventListener('change', () => {
        const opts = this.optionLists[config.options_source] || [];
        const i = sel.selectedIndex;
        if (i >= 0 && i < opts.length) this.onSettingsUpdated(config, opts[i].id);
      });
      if (this.compact) { sel.style.minWidth = '200px'; sel.style.maxWidth = COMPACT_SELECT_WIDTH + 'px'; }
      widget = sel;
    } else {
      widget = h('span', {}, `UNKNOWN TYPE: ${config.type}`);
    }

    if (this.controlsOnly) return widget;

    const row = h('div', { class: 'hs-row' });
    const label = h('span', { class: 'hs-row-label' }, this.labels[config.name] || t('settings', config.name));
    label.style.width = (this.compact ? COMPACT_LABEL_WIDTH : 260) + 'px';
    row.append(label);
    if (config.type === 'toggle') {
      row.append(widget);
      if (config.inert_without != null) {
        const note = h('span', { class: 'hs-inert-note' });
        note.hidden = true;
        row.append(note);
      } else row.append(h('span', { class: 'hs-stretch' }));
    } else if (this.compact) {
      row.append(widget, h('span', { class: 'hs-stretch' }));
    } else {
      widget.classList.add('hs-grow');
      row.append(widget);
    }
    const effect = config.effect;
    if (effect && effect !== 'instant') row.append(h('span', { class: 'hs-effect-note' }, t('ui', `setting_effect_${effect}`)));
    return row;
  }

  // A choice with too many options for a row of buttons, as a drop-down.
  buttonGroupAsCombo(config, value) {
    const { h, t } = this.asm;
    const entries = mappingEntries(config);
    const values = entries.map(([k]) => parseKey(k));
    const combo = h('select', { class: 'hs-select hs-combo' });
    entries.forEach(([, label], i) => {
      const o = h('option', {}, t('settings_values', label));
      if (!this.optionAvailable(config, values[i])) o.disabled = true;
      combo.append(o);
    });
    const current = intValue(value);
    combo.selectedIndex = values.indexOf(current);
    combo.addEventListener('change', () => {
      if (combo.selectedIndex >= 0) this.onSettingsUpdated(config, values[combo.selectedIndex]);
    });
    return h('div', { class: 'hs-combo-holder' }, combo, h('span', { class: 'hs-stretch' }));
  }
}

// _option_label: an HRIR's CPU cost after its name (#183).
function optionLabel(asm, option) {
  const label = option.name ?? '';
  const cost = option.cpu_cost;
  if (!pyTruthy(cost)) return pyStr(label);
  return `${pyStr(label)} · ${asm.t('settings_values', `hrir_cpu_${pyStr(cost)}`)}`;
}

// settings_widget.status_key_names.
export function statusKeyNames(status) {
  const keys = new Set();
  if (status && typeof status === 'object' && !Array.isArray(status)) {
    for (const cat of Object.values(status)) {
      if (cat && typeof cat === 'object' && !Array.isArray(cat)) Object.keys(cat).forEach(k => keys.add(k));
    }
  }
  return keys;
}
