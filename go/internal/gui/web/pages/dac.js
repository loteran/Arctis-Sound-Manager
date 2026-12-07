// DAC page (dac_page.DacPage): station (line out) settings, the OLED
// screen's own settings, which elements it shows in which order and size,
// and the weather.

import { changeSetting, loadCSS, onSettings, onStatus, pyTruthy, startFeed } from './headset/common.js';
import { SettingsWidget } from './headset/settings_widget.js';
import { initDacVisibility } from './dac/visibility.js';

// Fixed top elements: [setting_key, label_key, font_size_key, default_size].
const FIXED_DISPLAY_KEYS = [
  ['oled_show_time', 'oled_show_time', 'oled_font_time', 20],
  ['oled_show_battery', 'oled_show_battery', 'oled_font_battery', 16],
  ['oled_show_mic_status', 'oled_show_mic_status', 'oled_font_mic', 12],
];
// Orderable: [order_key, setting_key, label_key, font_size_key, default_size].
const ORDERABLE_ITEMS = [
  ['sonar_mode', 'oled_show_sonar_mode', 'oled_show_sonar_mode', 'oled_font_sonar_mode', 8],
  ['profile', 'oled_show_profile', 'oled_show_profile', 'oled_font_profile', 8],
  ['eq', 'oled_show_eq', 'oled_show_eq', 'oled_font_eq', 8],
  ['eq_chat', 'oled_show_eq_chat', 'oled_show_eq_chat', 'oled_font_eq_chat', 8],
  ['media', 'oled_show_media', 'oled_show_media', 'oled_font_media', 8],
  ['spare_battery', 'oled_show_spare_battery', 'oled_show_spare_battery', 'oled_font_spare_battery', 10],
  ['anc', 'oled_show_anc', 'oled_show_anc', 'oled_font_anc', 10],
  ['weather', 'weather_enabled', 'weather_enabled', 'oled_font_weather_temp', 20],
];
const DAC_WIDGET_EXCLUDE = new Set([
  'oled_custom_display',
  'oled_show_time', 'oled_time_24h', 'oled_show_battery', 'oled_show_profile',
  'oled_show_eq', 'oled_show_mic_status',
  'oled_show_sonar_mode', 'oled_show_eq_chat', 'oled_show_media',
  'oled_show_weather_city', 'oled_show_spare_battery', 'oled_show_anc',
]);
const FIXED_SUB_OPTIONS = { oled_show_time: [['oled_time_24h', 'oled_time_24h']] };
const ORDERABLE_SUB_OPTIONS = { weather: [['oled_show_weather_city', 'oled_show_weather_city']] };

let A, page;

// home_page.ToggleSwitch: a QToggle with the accent fill.
function toggleSwitch(onchange) {
  const input = A.h('input', { type: 'checkbox' });
  input.addEventListener('change', () => onchange(input.checked));
  const el = A.h('label', { class: 'hs-toggle accent' }, input, A.h('span'));
  el.input = input;
  return el;
}

class DacPage {
  constructor(el) {
    const { h, t } = A;
    this.checkboxes = {};
    this.displayRows = {};
    this.spinboxes = {};
    this.order = ORDERABLE_ITEMS.map(i => i[0]);
    this.orderRows = {};
    this.orderSubRows = {};
    this.units = 'celsius';

    this.sectionStation = h('div', { class: 'hs-section-title' }, t('ui', 'station_settings'));
    this.sectionStation.hidden = true;
    this.station = new SettingsWidget(A, { title: 'station_settings', section: 'device' });
    this.station.el.hidden = true;
    this.dacWidget = new SettingsWidget(A, { title: 'dac_settings', section: 'dac' });

    const gap = px => h('div', { style: { height: px + 'px' } });
    el.append(h('div', { class: 'dac-page hs-scope' },
      h('div', { class: 'hs-section-title' }, t('ui', 'dac_settings')), gap(12),
      this.sectionStation, gap(4), this.station.el, gap(16),
      this.buildCustomDisplayCard(), gap(16),
      this.dacWidget.el, gap(24),
      h('div', { class: 'hs-section-title' }, t('ui', 'oled_display_elements')), gap(12),
      this.buildDisplayElementsCard(), gap(24),
      h('div', { class: 'hs-section-title' }, t('ui', 'weather_settings')), gap(12),
      this.buildWeatherCard()));
  }

  buildCustomDisplayCard() {
    const { h, t } = A;
    this.customHint = h('span', { class: 'dac-hint' });
    this.customToggle = toggleSwitch(checked => {
      this.customHint.textContent = t('settings', checked ? 'oled_custom_display_on' : 'oled_custom_display_off');
      changeSetting('oled_custom_display', checked);
    });
    this.customToggle.input.checked = true;
    return h('div', { class: 'dac-card dac-row-card' },
      h('span', { class: 'dac-label hs-stretch' }, t('settings', 'oled_custom_display')), this.customHint, this.customToggle);
  }

  checkbox(settingKey, labelKey) {
    const input = A.h('input', { type: 'checkbox' });
    input.checked = true;
    input.addEventListener('change', () => changeSetting(settingKey, input.checked));
    this.checkboxes[settingKey] = input;
    return A.h('label', { class: 'dac-check hs-stretch' }, input, A.h('span', {}, A.t('settings', labelKey)));
  }

  spinbox(fontKey, def) {
    const sp = A.h('input', { type: 'number', class: 'dac-spin', min: 7, max: 30, step: 1 });
    sp.value = def;
    let last = def;
    const commit = () => {
      let v = parseInt(sp.value, 10);
      if (Number.isNaN(v)) return;
      v = Math.min(30, Math.max(7, v));
      if (v === last) return;
      last = v;
      changeSetting(fontKey, v);
    };
    sp.addEventListener('input', commit);
    sp.addEventListener('blur', () => { sp.value = last; });
    sp.setQuiet = v => { sp.value = v; last = v; };
    this.spinboxes[fontKey] = sp;
    return A.h('span', { class: 'dac-spin-box' }, sp, A.h('span', { class: 'dac-spin-suffix' }, 'pt'));
  }

  subOptionRow(settingKey, labelKey) {
    return A.h('div', { class: 'dac-sub-row' }, this.checkbox(settingKey, labelKey));
  }

  buildDisplayElementsCard() {
    const { h } = A;
    const col = h('div', { class: 'dac-card dac-elements' });
    for (const [key, label, font, def] of FIXED_DISPLAY_KEYS) {
      const row = h('div', { class: 'dac-fixed-row' }, this.checkbox(key, label), font ? this.spinbox(font, def) : null);
      col.append(row);
      this.displayRows[key] = row;
      for (const [sk, sl] of FIXED_SUB_OPTIONS[key] || []) col.append(this.subOptionRow(sk, sl));
    }
    col.append(h('div', { class: 'dac-sep' }), h('div', { style: { height: '4px' } }));
    this.orderBox = h('div', { class: 'dac-order' });
    col.append(this.orderBox);
    for (const [orderKey, settingKey, label, font, def] of ORDERABLE_ITEMS) {
      const up = h('button', { class: 'dac-move', onclick: () => this.move(orderKey, -1) }, '▲');
      const dn = h('button', { class: 'dac-move', onclick: () => this.move(orderKey, +1) }, '▼');
      const row = h('div', { class: 'dac-order-row' }, up, dn, this.checkbox(settingKey, label), this.spinbox(font, def));
      this.orderRows[orderKey] = row;
      this.orderSubRows[orderKey] = (ORDERABLE_SUB_OPTIONS[orderKey] || []).map(([sk, sl]) => this.subOptionRow(sk, sl));
    }
    this.rebuildOrder();
    return col;
  }

  move(key, dir) {
    const i = this.order.indexOf(key), j = i + dir;
    if (j < 0 || j >= this.order.length) return;
    [this.order[i], this.order[j]] = [this.order[j], this.order[i]];
    this.rebuildOrder();
    changeSetting('oled_display_order', [...this.order]);
  }

  rebuildOrder() {
    this.orderBox.replaceChildren(...this.order.flatMap(k => [this.orderRows[k], ...this.orderSubRows[k]]));
  }

  buildWeatherCard() {
    const { h, t } = A;
    this.weatherToggle = toggleSwitch(() => this.saveWeather());
    this.city = h('input', { type: 'text', class: 'dac-city hs-stretch', placeholder: t('settings', 'weather_city_placeholder') });
    this.city.addEventListener('keydown', e => { if (e.key === 'Enter') this.onWeatherSave(); });
    this.saveBtn = h('button', { class: 'dac-save', onclick: () => this.onWeatherSave() }, t('settings', 'weather_search'));
    this.unitBtns = {};
    const unitRow = h('div', { class: 'dac-weather-row' }, h('span', { class: 'dac-label hs-stretch' }, t('settings', 'weather_units')));
    for (const [unit, label] of [['celsius', '°C'], ['fahrenheit', '°F']]) {
      const b = h('button', { class: 'dac-unit', onclick: () => this.onUnit(unit) }, label);
      this.unitBtns[unit] = b;
      unitRow.append(b);
    }
    this.paintUnits();
    this.weatherStatus = h('div', { class: 'dac-hint dac-weather-status' });
    return h('div', { class: 'dac-card dac-weather' },
      h('div', { class: 'dac-weather-row' }, h('span', { class: 'dac-label hs-stretch' }, t('settings', 'weather_enabled')), this.weatherToggle),
      h('div', { class: 'dac-weather-row' }, this.city, this.saveBtn),
      unitRow, this.weatherStatus);
  }

  paintUnits() {
    for (const [u, b] of Object.entries(this.unitBtns)) b.classList.toggle('active', u === this.units);
  }

  onUnit(unit) {
    this.units = unit;
    this.paintUnits();
    this.saveWeather();
  }

  onWeatherSave() {
    this.saveBtn.disabled = true;
    this.weatherStatus.textContent = A.t('settings', 'weather_searching');
    this.weatherStatus.style.color = 'var(--TEXT_SECONDARY)';
    this.saveWeather();
  }

  // DbusWrapper.set_weather_settings → _apply_weather_result.
  async saveWeather() {
    const { t } = A;
    let r;
    try {
      r = await A.api('dac.weather', { enabled: this.weatherToggle.input.checked, location: this.city.value.trim(), units: this.units });
    } catch (e) { r = { ok: false, error: String(e.message || e) }; }
    r = r || {};
    this.saveBtn.disabled = false;
    if (pyTruthy(r.ok)) {
      const city = r.city ?? '';
      this.weatherStatus.style.color = 'var(--ACCENT)';
      this.weatherStatus.textContent = pyTruthy(city) ? t('settings', 'weather_found', { city }) : t('settings', 'weather_saved');
    } else {
      this.weatherStatus.style.color = '#FF5555';
      this.weatherStatus.textContent = `${t('settings', 'weather_not_found')}: ${r.error ?? 'Unknown error'}`;
    }
  }

  // Take the Battery row away once a populated status shows no battery.
  updateStatus(status) {
    if (!pyTruthy(status)) return;
    const row = this.displayRows.oled_show_battery;
    if (!row) return;
    row.hidden = !Object.values(status).some(c => c && typeof c === 'object' && !Array.isArray(c)
      && c.headset_battery_charge && typeof c.headset_battery_charge === 'object' && !Array.isArray(c.headset_battery_charge));
  }

  updateSettings(settings) {
    const { t } = A;
    const dac = settings.dac || {};
    const custom = pyTruthy(dac.oled_custom_display ?? true);
    this.customToggle.input.checked = custom;
    this.customHint.textContent = t('settings', custom ? 'oled_custom_display_on' : 'oled_custom_display_off');

    for (const [key, cb] of Object.entries(this.checkboxes)) cb.checked = pyTruthy(dac[key] ?? true);
    for (const [key, sp] of Object.entries(this.spinboxes)) {
      const v = dac[key];
      if (Number.isInteger(v) && v >= 7 && v <= 30 && document.activeElement !== sp) sp.setQuiet(v);
    }
    const saved = dac.oled_display_order;
    if (Array.isArray(saved) && saved.length) {
      const valid = saved.filter(k => Object.hasOwn(this.orderRows, k));
      for (const k of this.order) if (!valid.includes(k)) valid.push(k);
      if (valid.join() !== this.order.join()) { this.order = valid; this.rebuildOrder(); }
    }

    this.weatherToggle.input.checked = pyTruthy(dac.weather_enabled ?? false);
    if (document.activeElement !== this.city) this.city.value = dac.weather_location ?? '';
    const cityDisplay = dac.weather_city_display ?? '';
    if (pyTruthy(cityDisplay)) {
      this.weatherStatus.style.color = 'var(--ACCENT)';
      this.weatherStatus.textContent = t('settings', 'weather_found', { city: cityDisplay });
    }
    this.units = dac.weather_units ?? 'celsius';
    this.paintUnits();

    const stationCfg = settings.station_settings_config || {};
    const hasStation = pyTruthy(stationCfg);
    this.sectionStation.hidden = !hasStation;
    this.station.el.hidden = !hasStation;
    if (hasStation) this.station.updateSettings({ settings_config: stationCfg, device: settings.device || {} });

    const sliders = {};
    for (const [k, v] of Object.entries(settings.dac_settings_config || {})) if (!DAC_WIDGET_EXCLUDE.has(k)) sliders[k] = v;
    this.dacWidget.updateSettings({ settings_config: sliders, dac });
  }
}

// init(asm): called by app.js at startup, so the sidebar's DAC entry follows
// has_dac before the page is ever opened.
export function init(asm) {
  initDacVisibility(asm);
}

export function mount(el, asm) {
  A = asm;
  loadCSS('pages/headset.css');
  loadCSS('pages/dac.css');
  startFeed(asm);
  initDacVisibility(asm);
  page = new DacPage(el);
  onSettings(s => page.updateSettings(s));
  onStatus(s => page.updateStatus(s));
}

export function show() {
  page.station.shown();
  page.dacWidget.shown();
}
