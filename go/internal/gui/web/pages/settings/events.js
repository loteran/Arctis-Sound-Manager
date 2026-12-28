// events_section.QEventsSection: what happens automatically, by event
// (connecting, disconnecting, mic muted, idle, wear, logging in). Each event
// is a tile; clicking one opens its detail — every outcome worded from the
// current settings, and the controls that change them — under the grid.

import { SettingsWidget, dualState } from '../headset/settings_widget.js';
import { changeSetting, pyStr, pyTruthy, requestListOptions } from '../headset/common.js';
import { esc } from './common.js';

// Shown here and nowhere else (the Settings page's other cards leave them out).
export const EVENT_GENERAL_KEYS = [
  'redirect_audio_on_connect', 'redirect_audio_on_connect_channel',
  'redirect_audio_on_disconnect', 'redirect_audio_on_disconnect_device',
  'micro_autoswitch', 'micro_alt_source', 'preset_sync_enabled',
  'headset_idle_off_minutes',
];
export const EVENT_DEVICE_KEYS = ['pm_shutdown', 'auto_off_time_minutes', 'wear_sense'];

const MIC_CONNECTION_BIT = 1, MIC_MUTE_BIT = 2;
const MIC_ON_CONNECTION = [1, 3], MIC_ON_MUTE = [2, 3];
const REDIRECT_CHANNELS = { 0: 'redirect_channel_media', 1: 'redirect_channel_game', 2: 'redirect_channel_chat' };
const ICON = {
  headphone: 'headphone_icon.svg', power: 'power_icon.svg', mic: 'mic_icon.svg',
  clock: 'clock_icon.svg', earbud: 'earbud_icon.svg', login: 'login_icon.svg',
};

// int(x): Python's int() of a str / number / bool, or NaN when it raises.
function pyIntStrict(v) {
  if (typeof v === 'boolean') return +v;
  if (typeof v === 'number') return Number.isFinite(v) ? Math.trunc(v) : NaN;
  if (typeof v === 'string' && /^\s*[+-]?\d+(_\d+)*\s*$/.test(v)) return parseInt(v.replace(/_/g, ''), 10);
  return NaN;
}
// int(value or 0), 0 when it raises (_int_or_zero).
function intOrZero(v) {
  const n = pyIntStrict(pyTruthy(v) ? v : 0);
  return Number.isNaN(n) ? 0 : n;
}
// _mapped: values_mapping[value] whatever the keys' type.
function mapped(mapping, value) {
  if (!pyTruthy(mapping)) return null;
  for (const [k, label] of Object.entries(mapping)) {
    const a = pyIntStrict(k), b = pyIntStrict(value);
    if (!Number.isNaN(a) && !Number.isNaN(b) && a === b) return label;
  }
  return null;
}

function icon(file, size) {
  const el = document.createElement('span');
  el.className = 'ev-icon';
  el.style.width = el.style.height = size + 'px';
  el.style.webkitMaskImage = el.style.maskImage = `url(img/${file})`;
  return el;
}

class EventRow {
  constructor(asm, iconFile, panels, onclick) {
    const { h } = asm;
    this.asm = asm;
    this.state = null;
    this.tileState = null;
    this.active = true;
    this.selected = false;
    this.iconFile = iconFile;
    this.tileIcon = icon(iconFile, 20);
    this.titleEl = h('span', { class: 'ev-tile-title' });
    this.dot = h('span', { class: 'ev-dot on' }, '●');
    this.lines = h('div', { class: 'ev-tile-lines' });
    this.el = h('div', { class: 'ev-tile', tabindex: '0' },
      h('div', { class: 'ev-tile-head' }, this.tileIcon, this.titleEl, this.dot), this.lines);
    this.el.addEventListener('click', onclick);
    this.el.addEventListener('keydown', e => {
      if ([' ', 'Enter'].includes(e.key)) { e.preventDefault(); onclick(); }
    });
    this.el.hidden = true;
    // _EventDetail
    this.detailIcon = icon(iconFile, 24);
    this.dTitle = h('div', { class: 'ev-title' });
    this.dWhen = h('div', { class: 'ev-when' });
    this.outcomes = h('div', { class: 'ev-outcomes' });
    const body = h('div', { class: 'ev-detail-body' }, this.outcomes, h('div', { class: 'ev-sep' }));
    for (const p of panels) body.append(p instanceof Node ? p : p.el);
    this.detail = h('div', { class: 'ev-detail' },
      h('div', { class: 'ev-detail-head' }, this.detailIcon, h('div', { class: 'ev-titles' }, this.dTitle, this.dWhen)), body);
    this.detail.hidden = true;
  }

  get visible() { return !this.el.hidden; }
  setVisible(v) { this.el.hidden = !v; if (!v) this.detail.hidden = true; else this.detail.hidden = !this.selected; }

  setSelected(sel) {
    this.selected = sel;
    this.detail.hidden = !(sel && this.visible);
    this.el.classList.toggle('selected', sel);
  }

  // set_content: outcomes (sentence, happens) for the detail, tile lines
  // (few words, happens) for the tile — only those that happen are listed.
  setContent(title, when, outcomes, tileTitle = '', tileLines = []) {
    const state = JSON.stringify([title, when, outcomes]);
    const tileState = JSON.stringify([tileTitle || title, tileLines]);
    if (state === this.state && tileState === this.tileState) return;
    this.state = state;
    this.tileState = tileState;
    this.active = outcomes.some(([, on]) => on);
    const { h } = this.asm;
    this.dTitle.innerHTML = title;
    this.dWhen.innerHTML = when;
    this.dWhen.hidden = !when;
    this.outcomes.replaceChildren(...outcomes.map(([text, on]) => {
      const label = h('span', { class: 'ev-text' + (on ? ' on' : '') });
      label.innerHTML = text;
      return h('div', { class: 'ev-outcome' }, h('span', { class: 'ev-arrow' + (on ? ' on' : '') }, '→'), label);
    }));
    this.titleEl.innerHTML = tileTitle || title;
    this.dot.textContent = this.active ? '●' : '○';
    this.dot.className = 'ev-dot' + (this.active ? ' on' : '');
    let lines = tileLines.filter(([, on]) => on);
    if (!lines.length) lines = [[this.asm.t('ui', 'event_tile_nothing'), false]];
    this.lines.replaceChildren(...lines.map(([text, on]) => {
      const l = h('div', { class: 'ev-tile-line' + (on ? ' on' : '') });
      l.innerHTML = text;
      return l;
    }));
    this.recolor();
  }

  setIcon(file) {
    if (file === this.iconFile) return;
    this.iconFile = file;
    for (const el of [this.tileIcon, this.detailIcon]) el.style.webkitMaskImage = el.style.maskImage = `url(img/${file})`;
  }

  recolor() {
    this.tileIcon.classList.toggle('off', !this.active);
    this.detailIcon.classList.toggle('off', !this.active);
  }
}

export class EventsSection {
  constructor(asm) {
    this.asm = asm;
    const { h, t } = asm;
    this.settings = {};
    this.buds = false;
    this.hasMicStatus = false;
    this.options = {};
    this.requested = new Set();
    this.panels = [];
    this.autostart = false;
    this.selectedName = null;
    this.columns = 3;
    const _t = (key, values) => this._t(key, values);

    const panel = (section, keys, labels) => {
      const w = new SettingsWidget(asm, { section, keys, compact: true, labels });
      this.panels.push(w);
      return w;
    };
    const switchRow = (caption, onToggled) => {
      const toggle = dualState(asm, { offText: t('settings_values', 'off'), onText: t('settings_values', 'on'),
        on: false, accent: true, onchange: onToggled });
      const label = h('span', { class: 'hs-row-label' }, caption);
      label.style.width = '200px';
      return [h('div', { class: 'hs-row' }, label, toggle, h('span', { class: 'hs-stretch' })), toggle];
    };
    const move = _t('event_ctl_move_sound'), to = _t('event_ctl_to'), toChannel = _t('event_ctl_to_channel');
    this.micToggles = [];
    const micRows = bit => {
      const [row, toggle] = switchRow(_t('event_ctl_switch_mic'), on => this.onMicToggled(bit, on));
      this.micToggles.push([toggle, bit]);
      return [row, panel('general', ['micro_alt_source'], { micro_alt_source: to })];
    };
    const [autostartRow, autostartToggle] = switchRow(_t('event_ctl_start_asm'), on => this.onAutostartToggled(on));
    this.autostartToggle = autostartToggle;
    asm.api('settings.autostart.get').then(v => {
      this.autostart = !!v;
      autostartToggle.setState(this.autostart);
      this.refresh();
    }).catch(() => {});

    const row = (name, file, panels) => new EventRow(asm, file, panels, () => this.select(name));
    this.rows = {
      connect: row('connect', ICON.headphone, [
        panel('general', ['redirect_audio_on_connect', ...(asm.mac ? [] : ['redirect_audio_on_connect_channel'])],
          { redirect_audio_on_connect: move, redirect_audio_on_connect_channel: toChannel }),
        ...micRows(MIC_CONNECTION_BIT)]),
      disconnect: row('disconnect', ICON.power, [
        panel('general', ['redirect_audio_on_disconnect', 'redirect_audio_on_disconnect_device'],
          { redirect_audio_on_disconnect: move, redirect_audio_on_disconnect_device: to }),
        ...micRows(MIC_CONNECTION_BIT)]),
      mute: row('mute', ICON.mic, micRows(MIC_MUTE_BIT)),
      idle: row('idle', ICON.clock, [
        panel('device', ['pm_shutdown', 'auto_off_time_minutes'],
          { pm_shutdown: _t('event_ctl_turn_off_after'), auto_off_time_minutes: _t('event_ctl_turn_off_after') }),
        panel('general', ['headset_idle_off_minutes'], { headset_idle_off_minutes: _t('event_ctl_idle_release') })]),
      wear: row('wear', ICON.headphone, [panel('device', ['wear_sense'], { wear_sense: _t('event_ctl_wear') })]),
      login: row('login', ICON.login, [autostartRow,
        panel('general', ['preset_sync_enabled'], { preset_sync_enabled: _t('event_ctl_download_presets') })]),
    };
    this.grid = h('div', { class: 'ev-grid' });
    this.el = h('div', { class: 'ev-section' }, h('div', { class: 'ev-intro' }, _t('events_intro_tiles')), this.grid);
    for (const r of Object.values(this.rows)) this.el.append(r.detail);
    this.relayout();
    // resizeEvent: 3 columns from 600 px, else 2.
    new ResizeObserver(entries => {
      const w = entries[0].contentRect.width;
      if (!w) return;
      const cols = w >= 600 ? 3 : 2;
      if (cols !== this.columns) { this.columns = cols; this.relayout(); }
    }).observe(this.el);
  }

  // _t: a ui string, its {values} HTML-escaped.
  _t(key, values) {
    const text = this.asm.t('ui', key);
    if (!values) return text;
    return text.replace(/\{(\w+)\}/g, (m, k) => (k in values ? esc(values[k]).replace(/&quot;/g, '"') : m));
  }

  visibleRows() { return Object.values(this.rows).filter(r => r.visible); }

  relayout() {
    this.grid.style.gridTemplateColumns = `repeat(${this.columns}, minmax(170px, 1fr))`;
    this.grid.replaceChildren(...this.visibleRows().map(r => r.el));
    if (this.selectedName && !this.rows[this.selectedName].visible) this.select(null);
  }

  select(name) {
    if (name !== null && name === this.selectedName) name = null;
    this.selectedName = name;
    for (const [k, r] of Object.entries(this.rows)) r.setSelected(k === name);
    if (name !== null) {
      requestAnimationFrame(() => {
        if (this.selectedName === name) this.rows[name].detail.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
      });
    }
  }

  shown() { for (const p of this.panels) p.shown(); }

  updateSettings(settings) {
    for (const p of this.panels) p.updateSettings(settings);
    this.settings = settings;
    this.refresh();
  }

  updateStatus(status) {
    const headset = (status && status.headset) || {};
    const buds = 'left_bud_battery' in headset || 'right_bud_battery' in headset;
    const mic = Object.values(status || {}).some(c => c && typeof c === 'object' && !Array.isArray(c) && 'mic_status' in c);
    if (buds !== this.buds || mic !== this.hasMicStatus) {
      this.buds = buds;
      this.hasMicStatus = mic;
      this.refresh();
    }
  }

  // _label: the name a settings list shows for an id (asked for once).
  label(list, id) {
    const names = this.options[list] || {};
    if (id in names) return names[id];
    const key = list + '\0' + id;
    if (!this.requested.has(key)) {
      this.requested.add(key);
      requestListOptions(list).then(r => r && this.onOptions(r));
    }
    return id;
  }

  onOptions({ name, list }) {
    const names = {};
    for (const item of list || []) {
      if (item && typeof item === 'object' && 'id' in item) {
        names[pyStr(item.id)] = pyStr(pyTruthy(item.description) ? item.description : (pyTruthy(item.name) ? item.name : item.id));
      }
    }
    this.options[name ?? ''] = names;
    this.refresh();
  }

  refresh() {
    const { t } = this.asm;
    const _t = (k, v) => this._t(k, v);
    const settings = this.settings || {};
    const general = settings.general || {};
    const device = settings.device || {};
    const config = settings.settings_config || {};
    if (!pyTruthy(general)) return;
    const who = this.buds ? 'buds' : 'headset';
    const rows = this.rows;
    const deviceIcon = this.buds ? ICON.earbud : ICON.headphone;
    rows.connect.setIcon(deviceIcon);
    rows.wear.setIcon(deviceIcon);

    const mode = intOrZero(general.micro_autoswitch);
    for (const [toggle, bit] of this.micToggles) toggle.setState(!!(mode & bit));
    const alt = pyTruthy(general.micro_alt_source) ? pyStr(general.micro_alt_source) : '';
    const altName = alt ? this.label('pulse_audio_sources', alt) : '';
    const micOutcome = (modes, text) => {
      if (!modes.includes(mode)) return [_t('event_mic_unchanged'), false];
      if (!alt) return [_t('event_mic_no_alt'), false];
      return [text, true];
    };
    const short = (outcome, text) => [text, outcome[1]];

    // Connects
    let sound, channel;
    if (this.asm.mac && pyTruthy(general.redirect_audio_on_connect ?? true)) {
      channel = pyTruthy(settings.device_name) ? pyStr(settings.device_name) : 'Arctis';
      sound = [_t('event_sound_to', { device: channel }), true];
    } else if (pyTruthy(general.redirect_audio_on_connect ?? true)) {
      channel = t('settings_values', REDIRECT_CHANNELS[intOrZero(general.redirect_audio_on_connect_channel)] || 'redirect_channel_media');
      sound = [_t('event_sound_to_channel', { device: pyTruthy(settings.device_name) ? pyStr(settings.device_name) : 'Arctis', channel }), true];
    } else {
      channel = '';
      sound = [_t('event_sound_stays'), false];
    }
    let mic = micOutcome(MIC_ON_CONNECTION, _t(`event_mic_to_headset_${who}`));
    rows.connect.setContent(_t(`event_connect_title_${who}`), _t(`event_connect_when_${who}`), [sound, mic],
      _t('event_tile_connect'), [short(sound, _t('event_tile_sound_to', { target: channel })), short(mic, _t(`event_tile_mic_to_${who}`))]);
    rows.connect.setVisible(true);

    // Disconnects
    const target = pyTruthy(general.redirect_audio_on_disconnect_device) ? pyStr(general.redirect_audio_on_disconnect_device) : '';
    if (!pyTruthy(general.redirect_audio_on_disconnect ?? false)) sound = [_t('event_sound_not_moved'), false];
    else if (!target) sound = [_t('event_sound_no_device'), false];
    else sound = [_t('event_sound_to', { device: this.label('pulse_audio_devices', target) }), true];
    mic = micOutcome(MIC_ON_CONNECTION, _t('event_mic_to', { mic: altName }));
    const targetName = target ? this.label('pulse_audio_devices', target) : '';
    rows.disconnect.setContent(_t(`event_disconnect_title_${who}`), _t(`event_disconnect_when_${who}`), [sound, mic],
      _t('event_tile_disconnect'), [short(sound, _t('event_tile_sound_to', { target: targetName })), short(mic, _t('event_tile_mic_to', { mic: altName }))]);
    rows.disconnect.setVisible(true);

    // Mic muted: only where the headset reports it
    rows.mute.setVisible(this.hasMicStatus);
    if (this.hasMicStatus) {
      mic = micOutcome(MIC_ON_MUTE, _t('event_mic_to_while_muted', { mic: altName }));
      rows.mute.setContent(_t('event_mute_title'), _t('event_mute_when'), [mic],
        _t('event_tile_mute'), [short(mic, _t('event_tile_mic_to', { mic: altName }))]);
    }

    // Not used for a while
    const key = ['pm_shutdown', 'auto_off_time_minutes'].find(k => k in device) ?? null;
    rows.idle.setVisible(true);
    const asmMinutes = intOrZero(general.headset_idle_off_minutes ?? 0);
    const minutesText = m => t('settings_values', m === 1 ? '1_minute' : `${m}_minutes`).toLowerCase();
    const asmTime = asmMinutes > 0 ? minutesText(asmMinutes) : '';
    const asmOutcome = asmMinutes > 0 ? [[_t('event_idle_asm_releases', { time: asmTime }), true]] : [];
    const asmTile = asmMinutes > 0 ? [[_t('event_tile_idle_asm', { time: asmTime }), true]] : [];
    const label = key !== null ? mapped((config[key] || {}).values_mapping, device[key]) : null;
    if (key !== null && pyTruthy(label) && label !== 'never' && pyTruthy(device[key])) {
      const time = t('settings_values', pyStr(label)).toLowerCase();
      rows.idle.setContent(_t(`event_idle_title_${who}`, { time }), _t('event_idle_when'),
        [[_t(`event_idle_off_${who}`), true], ...asmOutcome],
        _t('event_tile_idle', { time }), [[_t('event_tile_turns_off'), true], ...asmTile]);
    } else if (key !== null) {
      rows.idle.setContent(_t(`event_idle_title_never_${who}`), '',
        [[_t(`event_idle_stays_on_${who}`), false], ...asmOutcome], _t('event_tile_idle_never'), asmTile);
    } else if (asmMinutes > 0) {
      rows.idle.setContent(_t('event_idle_title_asm', { time: asmTime }), _t('event_idle_when_asm'), asmOutcome,
        _t('event_tile_idle', { time: asmTime }), asmTile);
    } else {
      rows.idle.setContent(_t(`event_idle_title_never_${who}`), '', [[_t('event_idle_asm_off'), false]],
        _t('event_tile_idle_never'), []);
    }

    // Wear detection
    rows.wear.setVisible('wear_sense' in device);
    if ('wear_sense' in device) {
      const on = pyTruthy(device.wear_sense);
      const btOnly = (config.wear_sense || {}).only_over === 'bluetooth';
      let outcome;
      if (!on) outcome = [_t('event_wear_nothing'), false];
      else if (btOnly) outcome = [_t('event_wear_bt_only'), false];
      else outcome = [_t('event_wear_pause'), true];
      const tileLines = !on ? [] : [[_t(btOnly ? 'event_tile_pauses_bt' : 'event_tile_pauses'), true]];
      rows.wear.setContent(_t(`event_wear_title_${who}`), _t(on ? 'event_wear_when_on' : 'event_wear_when_off'),
        [outcome], _t(`event_tile_wear_${who}`), tileLines);
    }

    // Logging in
    const presets = pyTruthy(general.preset_sync_enabled ?? true);
    rows.login.setContent(_t('event_login_title'), _t('event_login_when'), [
      this.autostart ? [_t('event_login_asm_starts'), true] : [_t('event_login_asm_no_start'), false],
      presets ? [_t('event_login_presets'), true] : [_t('event_login_no_presets'), false],
    ], _t('event_tile_login'), [[_t('event_tile_asm_starts'), this.autostart], [_t('event_tile_presets'), presets]]);
    rows.login.setVisible(true);

    // No-headset mode: nothing to connect, mute, idle or take off.
    if (settings.generic_device != null) {
      for (const k of ['connect', 'disconnect', 'mute', 'idle', 'wear']) rows[k].setVisible(false);
    }
    const visible = Object.entries(rows).filter(([, r]) => r.visible).map(([k]) => k).join(',');
    if (visible !== this.laidOut) { this.laidOut = visible; this.relayout(); }
  }

  // micro_autoswitch: one bit per event row.
  onMicToggled(bit, on) {
    const general = this.settings.general || {};
    let mode = intOrZero(general.micro_autoswitch);
    mode = on ? (mode | bit) : (mode & ~bit);
    changeSetting('micro_autoswitch', mode);
    if (pyTruthy(general)) {
      this.settings = { ...this.settings, general: { ...general, micro_autoswitch: mode } };
      this.refresh();
    }
  }

  onAutostartToggled(on) {
    this.asm.api('settings.autostart.set', { enabled: on }).catch(e => console.error(e));
    this.autostart = on;
    this.refresh();
  }
}
