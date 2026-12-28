// The Sonar tab's settings cards: SpatialAudioWidget (with
// SpatialSpeakerDisc / _SpeakerGainPopup), BoostVolumeWidget,
// SmartVolumeWidget and the Micro tab's processing cards. State lives in
// files written by the server; each card keeps the last state it was sent.

import { popupMenu } from './dialogs.js';
import { SettingsWidget } from '../headset/settings_widget.js';

const SPEAKERS = [['FC', 0], ['FL', 30], ['FR', -30], ['SL', 90], ['SR', -90], ['RL', 150], ['RR', -150]];
const GAIN_MIN_DB = -12, GAIN_MAX_DB = 6;

const signed1 = v => (v >= 0 ? '+' : '') + v.toFixed(1);
const dbText = v => (Math.abs(v) < 0.05 ? '0 dB' : `${signed1(v)} dB`);

// A QSlider-like range input. opts: {min, max, value, width, oninput(v)}.
export function slider(asm, { min, max, value, width, cls, oninput }) {
  const s = asm.h('input', { type: 'range', min, max, step: 1, class: 'eq-range ' + (cls || '') });
  s.value = String(value);
  if (width) s.style.width = width + 'px';
  asm.syncRange(s);
  s.addEventListener('input', () => oninput?.(Number(s.value)));
  s.setSilently = v => { s.value = String(v); asm.syncRange(s); };
  return s;
}

function trunc(v) { return Math.trunc(Number(v) || 0); }

// ── Spatial audio ─────────────────────────────────────────────────────────

class SpeakerDisc {
  constructor(asm, onGain) {
    this.A = asm; this.onGain = onGain;
    this.SIZE = 230; this.R = 13;
    this.gains = Object.fromEntries(SPEAKERS.map(([c]) => [c, 0]));
    this.hover = null; this.selected = null;
    this.canvas = asm.h('canvas', { class: 'eq-disc', width: this.SIZE, height: this.SIZE });
    this.canvas.title = asm.t('ui', 'spatial_speakers_hint');
    this.buildPopup();
    this.bind();
    asm.on('theme-applied', () => this.paint());
    this.paint();
  }
  pos(az) {
    const c = this.SIZE / 2, r = this.SIZE / 2 - this.R - 2, a = az * Math.PI / 180;
    return [c - r * Math.sin(a), c - r * Math.cos(a)];
  }
  at(x, y) {
    for (const [ch, az] of SPEAKERS) {
      const [sx, sy] = this.pos(az);
      if ((x - sx) ** 2 + (y - sy) ** 2 <= (this.R + 3) ** 2) return ch;
    }
    return null;
  }
  setGains(g) {
    for (const [ch] of SPEAKERS) { const v = Number(g?.[ch] ?? 0); this.gains[ch] = Number.isFinite(v) ? v : 0; }
    this.paint();
  }
  buildPopup() {
    const A = this.A, h = A.h;
    this.pTitle = h('span', { class: 'eq-pop-title' });
    this.pValue = h('span', { class: 'eq-pop-value' });
    this.pSlider = slider(A, { min: GAIN_MIN_DB * 2, max: GAIN_MAX_DB * 2, value: 0, width: 180, oninput: v => this.onPopup(v) });
    const reset = h('button', { class: 'eq-pop-reset', title: A.t('ui', 'spatial_speaker_reset'), onclick: () => { this.pSlider.setSilently(0); this.onPopup(0); } }, '0 dB');
    this.popup = h('div', { class: 'eq-speaker-pop', hidden: true },
      h('div', { class: 'eq-row' }, this.pTitle, h('span', { class: 'eq-stretch' }), this.pValue),
      h('div', { class: 'eq-row' }, this.pSlider, reset));
    document.body.append(this.popup);
    document.addEventListener('pointerdown', e => {
      if (!this.popup.hidden && !this.popup.contains(e.target) && e.target !== this.canvas) this.closePopup();
    }, true);
  }
  closePopup() { this.popup.hidden = true; this.selected = null; this.paint(); }
  onPopup(v) {
    const db = v / 2;
    this.pValue.textContent = dbText(db);
    this.gains[this.popCh] = db;
    this.paint();
    this.onGain(this.popCh, db);
  }
  bind() {
    const cv = this.canvas, A = this.A;
    const xy = e => { const r = cv.getBoundingClientRect(); return [e.clientX - r.left, e.clientY - r.top]; };
    cv.addEventListener('mousemove', e => {
      const ch = this.at(...xy(e));
      if (ch === this.hover) return;
      this.hover = ch;
      cv.style.cursor = ch ? 'pointer' : 'default';
      cv.title = ch ? `${A.t('ui', `spatial_ch_${ch.toLowerCase()}`)} — ${dbText(this.gains[ch])}` : A.t('ui', 'spatial_speakers_hint');
      this.paint();
    });
    cv.addEventListener('mouseleave', () => { this.hover = null; this.paint(); });
    cv.addEventListener('mousedown', e => {
      if (e.button !== 0) return;
      const ch = this.at(...xy(e));
      if (!ch) return;
      this.selected = ch; this.popCh = ch;
      this.paint();
      const [sx, sy] = this.pos(SPEAKERS.find(s => s[0] === ch)[1]);
      const r = cv.getBoundingClientRect();
      this.pTitle.textContent = A.t('ui', `spatial_ch_${ch.toLowerCase()}`);
      this.pSlider.setSilently(Math.round(this.gains[ch] * 2));
      this.pValue.textContent = dbText(this.gains[ch]);
      this.popup.hidden = false;
      this.popup.style.left = Math.round(r.left + sx + this.R + 6) + 'px';
      this.popup.style.top = Math.round(r.top + sy - 20) + 'px';
      this.pSlider.focus();
    });
  }
  paint() {
    const A = this.A, cv = this.canvas, S = this.SIZE, dpr = window.devicePixelRatio || 1;
    cv.width = S * dpr; cv.height = S * dpr; cv.style.width = S + 'px'; cv.style.height = S + 'px';
    const p = cv.getContext('2d');
    p.setTransform(dpr, 0, 0, dpr, 0, 0);
    p.clearRect(0, 0, S, S);
    const c = S / 2, accent = A.c('ACCENT'), card = A.c('BG_CARD'), text2 = A.c('TEXT_SECONDARY');
    const circle = (x, y, r) => { p.beginPath(); p.arc(x, y, r, 0, 2 * Math.PI); };
    const R = S / 2 - 1;
    p.fillStyle = A.c('BG_BUTTON'); circle(c, c, R); p.fill();
    p.fillStyle = card; circle(c, c, R * 0.48); p.fill();
    p.fillStyle = 'rgba(0,0,0,0.13)'; circle(c, c, R * 0.48); p.fill(); // QColor.darker(115)
    const hr = 15;
    p.fillStyle = text2;
    p.beginPath(); p.ellipse(c - hr, c, 4, 5, 0, 0, 2 * Math.PI); p.fill();
    p.beginPath(); p.ellipse(c + hr, c, 4, 5, 0, 0, 2 * Math.PI); p.fill();
    circle(c, c, hr); p.fill();
    p.beginPath(); p.moveTo(c - 5, c - hr + 2); p.lineTo(c, c - hr - 6); p.lineTo(c + 5, c - hr + 2); p.closePath(); p.fill();
    p.textAlign = 'center'; p.textBaseline = 'middle';
    for (const [ch, az] of SPEAKERS) {
      const [sx, sy] = this.pos(az), db = this.gains[ch] ?? 0, active = Math.abs(db) >= 0.05;
      const sel = ch === this.selected, hov = ch === this.hover, r = this.R;
      p.strokeStyle = active || sel || hov ? accent : text2; p.lineWidth = sel || hov ? 2 : 1.5;
      p.fillStyle = active ? accent : card;
      circle(sx, sy, r); p.fill(); p.stroke();
      p.font = 'bold 9px sans-serif';
      p.fillStyle = active ? A.c('TEXT_PRIMARY') : text2;
      p.fillText(ch, sx, sy);
      if (active) { p.font = '9px sans-serif'; p.fillStyle = accent; p.fillText(signed1(db), sx, sy + r + 7); }
    }
  }
}

// SpatialAudioWidget(channel "game" | "media") bound to a Sonar channel tab.
// onChange() is state_changed.
export class SpatialAudio {
  constructor(asm, { channel, sonarChannel, state, activePreset, onChange }) {
    const A = this.A = asm, h = A.h, t = k => A.t('ui', k);
    this.channel = channel; this.sonarChannel = sonarChannel;
    this.activePreset = activePreset; this.onChange = onChange;
    this.state = state;
    this.toggle = A.toggle(state.enabled, on => this.set('enabled', on));
    this.saveStatus = h('span', { class: 'eq-spatial-status' });
    this.modeBtns = {};
    const modeBox = h('div', { class: 'eq-seg' });
    for (const [key, label, tip] of [['headphones', 'spatial_mode_headphones', 'spatial_mode_headphones_hint'],
      ['speakers', 'spatial_mode_speakers', 'spatial_mode_speakers_hint']]) {
      const b = h('button', { class: 'eq-seg-btn', title: t(tip), onclick: () => this.onMode(key) }, t(label));
      this.modeBtns[key] = b; modeBox.append(b);
    }
    this.menuBtn = h('button', { class: 'eq-menu-btn', title: t('spatial_menu_tooltip'), onclick: () => this.openMenu() }, '⋮');
    this.auto = h('input', { type: 'checkbox' });
    this.auto.addEventListener('change', () => this.set('auto', this.auto.checked));
    this.disc = new SpeakerDisc(A, (ch, db) => this.set('gain', db, ch));
    this.rows = {};
    const row = (labelKey, key) => {
      const val = h('span', { class: 'eq-spatial-val' });
      const s = slider(A, { min: 0, max: 100, value: 50, width: 160, oninput: v => { val.textContent = String(v); this.set(key, v); } });
      this.rows[key] = { s, val };
      return h('div', { class: 'eq-row eq-spatial-row' }, h('span', { class: 'eq-spatial-lbl' }, t(labelKey)), s, val);
    };
    this.resetBtn = h('button', { class: 'eq-small-btn', onclick: () => this.set('reset_gains', null) }, t('spatial_channel_levels_reset'));
    this.hrir = new SettingsWidget(A, { section: 'general', keys: ['hrir_id'], compact: true, labels: { hrir_id: t('spatial_hrir') } });
    this.detail = h('div', { class: 'eq-spatial-detail' },
      h('label', { class: 'eq-check', title: t('spatial_auto_hint') }, this.auto, t('spatial_auto')),
      h('div', { class: 'eq-spatial-body' }, this.disc.canvas,
        h('div', { class: 'eq-spatial-tuning' },
          h('div', { class: 'eq-spatial-tuning-title' }, t('spatial_tuning')),
          h('div', { class: 'eq-hint' }, t('spatial_tuning_hint')),
          row('spatial_immersion', 'immersion'), row('spatial_distance', 'distance'),
          h('div', { class: 'eq-row' }, this.resetBtn))),
      this.hrir.el,
      h('div', { class: 'eq-hint' }, t('spatial_hrir_hint')));
    this.el = h('div', { class: 'eq-setting' },
      h('div', { class: 'eq-row' }, this.toggle, h('span', { class: 'eq-setting-title' }, t('spatial_audio')),
        h('span', { class: 'eq-stretch' }), this.saveStatus,
        h('span', { class: 'eq-note' }, t(channel === 'game' ? 'game_channel' : 'media_channel')), modeBox, this.menuBtn),
      this.detail);
    this.render();
  }
  render() {
    const s = this.state;
    this.toggle.input.checked = !!s.enabled;
    this.detail.hidden = !s.enabled;
    this.auto.checked = !!s.auto;
    for (const k of ['immersion', 'distance']) {
      const v = s[k] ?? 50;
      this.rows[k].s.setSilently(trunc(v));
      this.rows[k].val.textContent = String(v);
    }
    this.disc.setGains(s.channel_gains || {});
    this.resetBtn.disabled = !this.hasGains();
    this.syncMode();
  }
  hasGains() { return Object.values(this.state.channel_gains || {}).some(v => Math.abs(Number(v)) >= 0.05); }
  mode() { return this.state.mode === 'speakers' ? 'speakers' : 'headphones'; }
  syncMode() {
    const m = this.mode(), tip = m === 'headphones' ? '' : this.A.t('ui', 'spatial_speakers_no_tuning');
    for (const [k, b] of Object.entries(this.modeBtns)) b.classList.toggle('checked', k === m);
    for (const k of ['immersion', 'distance']) {
      this.rows[k].s.disabled = m !== 'headphones';
      this.rows[k].s.title = tip; this.rows[k].val.title = tip;
      this.rows[k].val.classList.toggle('disabled', m !== 'headphones');
    }
  }
  onMode(m) {
    if (m === this.mode()) { this.syncMode(); return; }
    this.set('mode', m);
  }
  async set(key, value, speaker) {
    const r = await this.A.api('equalizer.spatial.set', { channel: this.channel, key, value, speaker });
    this.state = r.state;
    if (key !== 'immersion' && key !== 'distance' && key !== 'gain') this.render();
    else this.resetBtn.disabled = !this.hasGains();
    if (r.changed) this.onChange();
  }
  // load_preset_tuning (server side) changed the state: show it, then emit.
  applyLoaded(sp) {
    this.state = sp.state;
    this.render();
    if (sp.changed) this.onChange();
  }
  flash(text) {
    this.saveStatus.textContent = text;
    clearTimeout(this._ft); this._ft = setTimeout(() => { this.saveStatus.textContent = ''; }, 2500);
  }
  async openMenu() {
    const A = this.A, t = k => A.t('ui', k);
    const name = this.activePreset();
    const { has_own: hasOwn } = await A.api('equalizer.spatial.menu', { channel: this.channel, sonar_channel: this.sonarChannel, name });
    const r = this.menuBtn.getBoundingClientRect();
    const op = async (o, msg) => {
      const res = await A.api('equalizer.spatial.tuning', { op: o, channel: this.channel, sonar_channel: this.sonarChannel, name: this.activePreset() });
      if (res.changed) { this.state = res.state; this.render(); this.onChange(); }
      this.flash(t(msg));
    };
    popupMenu(A, r.left, r.bottom, [
      { label: t('spatial_save_preset').replace('{0}', name || '—'), enabled: !!name, action: () => op('save_preset', 'spatial_saved_preset') },
      { label: t('spatial_save_all'), action: () => op('save_all', 'spatial_saved_all') },
      'sep',
      { label: t('spatial_forget_preset'), enabled: !!hasOwn, action: () => op('forget', 'spatial_forgot_preset') },
    ]);
  }
}

// ── Boost / Smart Volume ──────────────────────────────────────────────────

export class BoostVolume {
  constructor(asm, { state, onChange }) {
    const A = this.A = asm, h = A.h, t = k => A.t('ui', k);
    this.onChange = onChange;
    this.toggle = A.toggle(false, on => this.save({ enabled: on }));
    this.label = h('span', { class: 'eq-boost-val' });
    this.slider = slider(A, { min: 0, max: 120, value: 0, oninput: v => { this.label.textContent = this.fmt(v / 10); this.save({ db: v / 10 }); } });
    this.detail = h('div', { class: 'eq-row' }, h('span', { class: 'eq-minmax' }, '0 dB'), this.slider, h('span', { class: 'eq-minmax' }, '+12 dB'));
    this.slider.classList.add('eq-grow');
    this.el = h('div', { class: 'eq-setting' },
      h('div', { class: 'eq-row' }, this.toggle, h('span', { class: 'eq-setting-title' }, t('volume_boost')), h('span', { class: 'eq-stretch' }), this.label),
      h('div', { class: 'eq-hint' }, t('volume_boost_restart_hint')),
      this.detail);
    this.setState(state);
  }
  fmt(db) { return db > 0 ? `+${db.toFixed(1)} dB` : '0 dB'; }
  setState(s) {
    this.state = s;
    this.toggle.input.checked = !!s.enabled;
    this.slider.setSilently(trunc((s.db ?? 0) * 10));
    this.label.textContent = this.fmt(Number(s.db ?? 0));
    this.detail.hidden = !s.enabled;
  }
  async save(change) {
    if ('enabled' in change) this.detail.hidden = !change.enabled;
    this.state = await this.A.api('equalizer.boost.set', change);
    this.onChange();
  }
}

export class SmartVolume {
  constructor(asm, { state, onChange }) {
    const A = this.A = asm, h = A.h, t = k => A.t('ui', k);
    this.onChange = onChange;
    this.toggle = A.toggle(false, on => this.save({ enabled: on }));
    this.btns = {};
    const row = h('div', { class: 'eq-row' }, h('span', { class: 'eq-lbl' }, t('mode')));
    for (const v of ['quiet', 'balanced', 'loud']) {
      const b = h('button', { class: 'eq-loud-btn', onclick: () => this.save({ loudness: v }) }, t(v));
      this.btns[v] = b; row.append(b);
    }
    this.val = h('span', { class: 'eq-val28' });
    this.level = slider(A, { min: 0, max: 100, value: 50, oninput: v => { this.val.textContent = String(v); this.save({ level: v }); } });
    this.level.classList.add('eq-grow');
    this.detail = h('div', { class: 'eq-col' }, row, h('div', { class: 'eq-row' }, h('span', { class: 'eq-lbl' }, t('level')), this.level, this.val));
    this.el = h('div', { class: 'eq-setting' },
      h('div', { class: 'eq-row' }, this.toggle, h('span', { class: 'eq-setting-title' }, t('smart_volume'))),
      h('div', { class: 'eq-hint' }, t('smart_volume_restart_hint')),
      this.detail);
    this.setState(state);
  }
  setState(s) {
    this.state = s;
    this.toggle.input.checked = !!s.enabled;
    this.level.setSilently(trunc(s.level ?? 50));
    this.val.textContent = String(trunc(s.level ?? 50));
    this.detail.hidden = !s.enabled;
    const active = s.loudness ?? 'balanced';
    for (const [v, b] of Object.entries(this.btns)) b.classList.toggle('checked', v === active);
  }
  async save(change) {
    if ('enabled' in change) this.detail.hidden = !change.enabled;
    this.state = await this.A.api('equalizer.smart.set', change);
    if ('loudness' in change) this.setState(this.state);
    this.onChange();
  }
}

// ── Micro processing cards ────────────────────────────────────────────────

class Waveform {
  constructor(asm) {
    this.A = asm; this.phase = 0;
    this.canvas = asm.h('canvas', { class: 'eq-wave' });
    this.timer = null;
  }
  setVisible(on) {
    this.canvas.hidden = !on;
    clearInterval(this.timer); this.timer = null;
    if (on) this.timer = setInterval(() => this.tick(), 50);
  }
  tick() {
    if (!this.canvas.isConnected || !this.canvas.offsetParent) return;
    this.phase = (this.phase + 0.12) % (2 * Math.PI * 50);
    this.paint();
  }
  paint() {
    const cv = this.canvas, dpr = window.devicePixelRatio || 1, w = cv.clientWidth, hgt = 54;
    if (!w) return;
    cv.width = Math.round(w * dpr); cv.height = hgt * dpr;
    const p = cv.getContext('2d');
    p.setTransform(dpr, 0, 0, dpr, 0, 0);
    p.fillStyle = this.A.c('BG_CARD'); p.fillRect(0, 0, w, hgt);
    const mid = hgt / 2, n = 260, ph = this.phase;
    p.lineWidth = 1.5;
    p.strokeStyle = '#C04040'; p.beginPath();
    for (let i = 0; i < n; i++) {
      const t = i / (n - 1), x = t * w * 0.55, amp = 14.0 * (0.6 + 0.4 * Math.sin(t * Math.PI));
      const y = mid + amp * (Math.sin(ph + i * 0.19) + 0.4 * Math.sin(ph * 2.1 + i * 0.33) + 0.15 * Math.sin(ph * 3.7 + i * 0.57));
      if (i === 0) p.moveTo(x, y); else p.lineTo(x, y);
    }
    p.stroke();
    p.strokeStyle = '#5A7080'; p.beginPath();
    for (let i = 0; i < n; i++) {
      const t = i / (n - 1), x = w * 0.45 + t * w * 0.55, y = mid + 5.0 * Math.sin(ph * 0.6 + i * 0.09);
      if (i === 0) p.moveTo(x, y); else p.lineTo(x, y);
    }
    p.stroke();
  }
}

// SonarMicroWidget's four cards over one shared state; onChange(changes)
// is state_changed with the [key, field, value] edits to save.
export class MicroCards {
  constructor(asm, { state, plugins, onChange, noiseCanceling = true }) {
    const A = this.A = asm, h = A.h, t = k => A.t('ui', k);
    this.state = state; this.plugins = plugins; this.onChange = onChange;
    this.pending = [];
    // ── noise canceling
    const nc = () => this.state.noiseCanceling;
    this.engine = nc().engine ?? 'rnnoise';
    this.ncToggle = A.toggle(false, on => this.onNcToggle(on));
    this.engineSel = h('select', { class: 'eq-grow' },
      h('option', { value: 'rnnoise' }, 'RNNoise (ClearCast)'), h('option', { value: 'deepfilternet' }, 'DeepFilterNet'));
    this.engineSel.addEventListener('change', () => this.onEngine());
    this.ncStatus = h('div', { class: 'eq-nc-status' });
    this.wave = new Waveform(A);
    this.ncSlider = slider(A, { min: 0, max: 100, value: 0, oninput: v => this.change('noiseCanceling', 'value', v / 100) });
    this.ncSlider.classList.add('eq-grow');
    const ncCard = h('div', { class: 'eq-micro-card' },
      this.header(t('nc_title'), this.ncToggle),
      h('div', { class: 'eq-row' }, h('span', { class: 'eq-small' }, t('nc_engine')), this.engineSel),
      this.ncStatus, this.wave.canvas,
      h('div', { class: 'eq-row' }, h('span', { class: 'eq-small' }, t('min')), this.ncSlider, h('span', { class: 'eq-small' }, t('max'))));
    // ── noise reduction
    this.nr = {};
    const nrRow = (label, key) => {
      const tg = A.toggle(false, on => this.change(key, 'enabled', on));
      const val = h('span', { class: 'eq-val34' });
      const s = slider(A, { min: 0, max: 100, value: 0, oninput: v => { val.textContent = (v / 100).toFixed(2); this.change(key, 'value', v / 100); } });
      s.classList.add('eq-grow');
      this.nr[key] = { tg, s, val };
      return h('div', { class: 'eq-row' }, tg, h('span', { class: 'eq-small' }, label), s, val);
    };
    const nrCard = h('div', { class: 'eq-micro-card eq-flex6' },
      h('div', { class: 'eq-micro-title' }, t('noise_reduction').toUpperCase()),
      nrRow('Background', 'bgReduction'), nrRow('Impact', 'impactReduction'));
    // ── noise gate
    this.ngToggle = A.toggle(false, on => { this.change('noiseGate', 'enabled', on); this.syncGate(); });
    this.ngVal = h('span', { class: 'eq-val60' });
    this.ngSlider = slider(A, { min: -600, max: -100, value: -600, oninput: v => { this.ngVal.textContent = `${(v / 10).toFixed(1)} dB`; this.change('noiseGate', 'value', v / 10); } });
    this.ngSlider.classList.add('eq-grow');
    this.ngAuto = h('input', { type: 'checkbox' });
    this.ngAuto.addEventListener('change', () => { this.change('noiseGate', 'auto', this.ngAuto.checked); this.syncGate(); });
    const ngCard = h('div', { class: 'eq-micro-card eq-flex4' },
      this.header(t('noise_gate').toUpperCase(), this.ngToggle),
      h('div', { class: 'eq-row' }, h('span', { class: 'eq-small' }, t('threshold')), this.ngSlider, this.ngVal),
      h('label', { class: 'eq-check' }, this.ngAuto, t('noise_gate_auto')));
    // ── compressor
    this.cpToggle = A.toggle(false, on => { this.change('compressor', 'enabled', on); this.cpDetail.hidden = !on; });
    this.cpVal = h('span', { class: 'eq-val36' });
    this.cpSlider = slider(A, { min: 0, max: 100, value: 0, oninput: v => { this.cpVal.textContent = (v / 100).toFixed(2); this.change('compressor', 'value', v / 100); } });
    this.cpSlider.classList.add('eq-grow');
    this.cpDetail = h('div', { class: 'eq-row' }, h('span', { class: 'eq-small' }, t('level')), this.cpSlider, this.cpVal);
    const cpCard = h('div', { class: 'eq-micro-card' }, this.header(t('compressor').toUpperCase(), this.cpToggle), this.cpDetail);
    this.el = h('div', { class: 'eq-card eq-micro-settings' }, noiseCanceling && ncCard, noiseCanceling && h('hr'),
      h('div', { class: 'eq-row eq-top' }, nrCard, ngCard), h('hr'), cpCard);
    this.reload();
    new ResizeObserver(() => this.wave.paint()).observe(this.wave.canvas);
  }
  header(title, tg) { return this.A.h('div', { class: 'eq-row' }, tg, this.A.h('span', { class: 'eq-micro-title' }, title)); }
  change(key, field, value) {
    this.state[key] = this.state[key] || {};
    this.state[key][field] = value;
    if (key === 'noiseCanceling' && field === 'enabled') return; // sent by onNcToggle
    this.emitChanges([[key, field, value]]);
  }
  emitChanges(list) {
    const all = [...this.pending, ...list];
    this.pending = [];
    this.onChange(all);
  }
  available(engine) { return engine === 'deepfilternet' ? !!this.plugins.deepfilter : !!this.plugins.rnnoise; }
  refreshEngine() {
    const t = k => this.A.t('ui', k), nc = this.state.noiseCanceling, ok = this.available(this.engine);
    this.ncStatus.className = 'eq-nc-status';
    if (this.engine === 'rnnoise') {
      this.ncToggle.input.disabled = !ok;
      if (!ok) {
        this.ncToggle.input.checked = false;
        if (nc.enabled !== false) { nc.enabled = false; this.pending.push(['noiseCanceling', 'enabled', false]); }
      }
      this.ncStatus.textContent = ok ? '' : t('nc_rnnoise_missing');
    } else {
      this.ncToggle.input.disabled = false;
      this.ncStatus.textContent = ok ? '' : t('nc_dfn_not_installed');
    }
    this.setNcEnabled(!!nc.enabled && ok);
  }
  setNcEnabled(on) { this.ncSlider.disabled = !on; this.wave.setVisible(on); }
  onNcToggle(on) {
    if (on && this.engine === 'deepfilternet' && !this.available('deepfilternet')) {
      this.ncToggle.input.checked = false;
      this.promptInstall(true);
      return;
    }
    this.state.noiseCanceling.enabled = on;
    this.setNcEnabled(on && this.available(this.engine));
    this.emitChanges([['noiseCanceling', 'enabled', on]]);
  }
  async onEngine() {
    const eng = this.engineSel.value;
    if (eng === this.engine) return;
    if (eng === 'deepfilternet' && !this.available('deepfilternet')) {
      if (!(await this.promptInstall(false))) this.engineSel.value = this.engine;
      return;
    }
    this.engine = eng;
    this.state.noiseCanceling.engine = eng;
    this.refreshEngine();
    this.emitChanges([['noiseCanceling', 'engine', eng]]);
  }
  // _prompt_install_deepfilter → true when a download was started.
  async promptInstall(enableAfter) {
    const A = this.A, h = A.h, t = k => A.t('ui', k);
    if (!this.plugins.deepfilter_asset) {
      await A.dialog(h('div', { class: 'eq-dlg' }, h('div', { class: 'eq-dlg-title' }, 'DeepFilterNet'), h('div', {}, t('nc_dfn_no_prebuilt'))));
      return false;
    }
    const yes = await A.dialog(h('div', { class: 'eq-dlg' }, h('div', { class: 'eq-dlg-title' }, 'DeepFilterNet'), h('div', {}, t('nc_dfn_install_prompt'))),
      [{ label: 'No', value: false }, { label: t('nc_dfn_install_btn'), value: true, accent: true }]);
    if (!yes) return false;
    this.engineSel.disabled = true; this.ncToggle.input.disabled = true;
    this.ncStatus.className = 'eq-nc-status downloading';
    this.ncStatus.textContent = t('nc_dfn_downloading');
    A.api('equalizer.micro.install_deepfilter').then(r => this.installed(r.ok, enableAfter))
      .catch(() => this.installed(false, enableAfter));
    return true;
  }
  installed(ok, enableAfter) {
    const t = k => this.A.t('ui', k), nc = this.state.noiseCanceling;
    this.plugins.deepfilter = ok;
    this.engineSel.disabled = false;
    if (ok) {
      this.engine = 'deepfilternet'; nc.engine = 'deepfilternet'; this.engineSel.value = 'deepfilternet';
      const ch = [['noiseCanceling', 'engine', 'deepfilternet']];
      if (enableAfter) { nc.enabled = true; this.ncToggle.input.checked = true; ch.push(['noiseCanceling', 'enabled', true]); }
      this.refreshEngine();
      this.emitChanges(ch);
    } else {
      this.engine = 'rnnoise'; nc.engine = 'rnnoise'; this.engineSel.value = 'rnnoise';
      this.pending.push(['noiseCanceling', 'engine', 'rnnoise']);
      this.refreshEngine();
      this.ncStatus.className = 'eq-nc-status';
      this.ncStatus.textContent = t('nc_dfn_install_failed');
    }
  }
  syncGate() {
    const g = this.state.noiseGate;
    this.ngSlider.disabled = !(g.enabled && !g.auto);
    this.ngAuto.disabled = !g.enabled;
  }
  // reload(): show the state again after it changed under the cards.
  reload(state) {
    if (state) this.state = state;
    const s = this.state, nc = s.noiseCanceling;
    this.engine = nc.engine ?? this.engine;
    this.engineSel.value = this.engine;
    this.ncToggle.input.checked = !!nc.enabled;
    this.ncSlider.setSilently(trunc(nc.value * 100));
    this.refreshEngine();
    for (const k of ['bgReduction', 'impactReduction']) {
      this.nr[k].tg.input.checked = !!s[k].enabled;
      this.nr[k].s.setSilently(trunc(s[k].value * 100));
      this.nr[k].val.textContent = Number(s[k].value).toFixed(2);
    }
    const g = s.noiseGate;
    this.ngToggle.input.checked = !!g.enabled;
    this.ngSlider.setSilently(trunc(g.value * 10));
    this.ngAuto.checked = !!g.auto;
    this.ngVal.textContent = `${Number(g.value).toFixed(1)} dB`;
    this.syncGate();
    const c = s.compressor;
    this.cpToggle.input.checked = !!c.enabled;
    this.cpSlider.setSilently(trunc(c.value * 100));
    this.cpVal.textContent = Number(c.value).toFixed(2);
    this.cpDetail.hidden = !c.enabled;
  }
}
