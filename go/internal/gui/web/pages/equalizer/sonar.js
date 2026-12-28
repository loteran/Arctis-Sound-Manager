// gui/sonar_page.py: SonarPage embedded in the Equalizer page — safe-mode
// banner, stream guard, automatic game preset, and the six channel tabs
// (SonarChannelWidget / SonarMicroWidget with _PresetBar, the EQ curve,
// macro sliders and the settings cards), plus the per-channel output pickers.

import { EqCurve, band, bandsEqual } from './curve.js';
import { SpatialAudio, BoostVolume, SmartVolume, MicroCards, slider } from './widgets.js';
import { COMMUNITY_COLOR, popupMenu, searchPreset, savePresetDialog, importDialog, exportDialog } from './dialogs.js';
import { SettingsWidget } from '../headset/settings_widget.js';
import { SoftEqBar } from './soft_eq.js';

const APPLY_DELAY = 600;        // _APPLY_DELAY
const BAND_APPLY_DELAY = 120;   // _BAND_APPLY_DELAY
const SPATIAL_APPLY_DELAY = 300;
const FAV_ROW_SIZE = 9;
const MACRO_PARAMS = { basses: [80.0, 0.5], voix: [2000.0, 0.6], aigus: [9000.0, 0.8] };
const CHANNELS = ['game', 'media', 'aux', 'chat', 'micro', 'output'];
const MAC_CHANNELS = ['game', 'micro']; // the Mac's sound and its microphone

const fmtMacro = db => (db !== 0 ? `${db >= 0 ? '+' : ''}${db.toFixed(1)} dB` : '0 dB');

// _MacroSliders: Bass / Voice / Treble, -12…+12 dB in 0.1 dB steps.
class MacroSliders {
  constructor(asm, channel, values, onChange) {
    const A = this.A = asm, h = A.h;
    this.channel = channel; this.onChange = onChange;
    this.s = {}; this.l = {};
    this.el = h('div', { class: 'eq-macros' });
    for (const [i18n, key] of [['bass', 'basses'], ['voice', 'voix'], ['treble', 'aigus']]) {
      const lbl = h('div', { class: 'eq-macro-val' });
      const s = slider(A, { min: -120, max: 120, value: 0, width: 140, oninput: v => this.changed(key, v) });
      this.s[key] = s; this.l[key] = lbl;
      this.el.append(h('div', { class: 'eq-macro-col' }, h('div', { class: 'eq-macro-title' }, A.t('ui', i18n)), s, lbl));
    }
    this.show(values);
  }
  get() { return ['basses', 'voix', 'aigus'].map(k => Number(this.s[k].value) / 10); }
  show(v) {
    for (const k of ['basses', 'voix', 'aigus']) {
      const x = Number(v?.[k] ?? 0);
      this.s[k].setSilently(Math.trunc(x * 10));
      this.l[k].textContent = fmtMacro(x);
    }
  }
  changed(key, raw) {
    this.l[key].textContent = fmtMacro(raw / 10);
    const [basses, voix, aigus] = this.get();
    this.A.api('equalizer.sonar.macro', { channel: this.channel, basses, voix, aigus });
    this.onChange();
  }
  setEnabled(on) { for (const s of Object.values(this.s)) s.disabled = !on; this.el.classList.toggle('disabled', !on); }
}

// OutputSelector / ChannelOutputSelector rows (the server keeps the state).
class OutputRow {
  constructor(asm, onPick) {
    const h = asm.h;
    this.A = asm;
    this.sel = h('select', { class: 'eq-output-select' });
    this.note = h('span', { class: 'eq-output-note' });
    this.sel.addEventListener('change', () => onPick(this.sel.value));
    this.el = h('div', { class: 'eq-row eq-output-row' }, h('span', { class: 'eq-output-lbl' }, asm.t('ui', 'output_device')), this.sel, this.note);
    this.key = '';
  }
  show(devices, current, note, emptyLabel) {
    const key = JSON.stringify(devices);
    if (key !== this.key) {
      this.key = key;
      this.sel.replaceChildren(...devices.map(([id, label]) => this.A.h('option', { value: id }, label || emptyLabel)));
      if (!devices.length) this.sel.append(this.A.h('option', { value: '' }, this.A.t('ui', 'output_none')));
    }
    if (devices.some(d => d[0] === current)) this.sel.value = current;
    this.note.textContent = note ? this.A.t('ui', 'output_fallback').replace('{device}', note) : '';
  }
}

// SonarChannelWidget (and SonarMicroWidget for "micro").
class ChannelTab {
  constructor(page, st, ctx) {
    const A = this.A = page.A, h = A.h, t = k => A.t('ui', k);
    this.page = page; this.channel = st.channel;
    this.active = st.active; this.favs = st.favs;
    this.curBands = st.bands.map(b => band(b));
    this.presetBands = this.curBands.map(b => ({ ...b }));
    this.applyTimer = null; this.running = false; this.pendingApply = false;
    this.el = h('div', { class: 'eq-tab' });

    // ── preset card
    const icon = (file, tip, fn) => h('button', { class: 'eq-icon-btn', title: t(tip), onclick: fn },
      h('span', { class: 'eq-icon', style: { webkitMaskImage: `url(img/${file})`, maskImage: `url(img/${file})` } }));
    this.nameLbl = h('span', { class: 'eq-preset-name' });
    this.exportStatus = h('span', { class: 'eq-export-status-inline' });
    this.favCount = h('span', { class: 'eq-fav-count' });
    this.slots = h('div', { class: 'eq-slots' });
    const presetCard = h('div', { class: 'eq-card eq-preset-card' },
      h('div', { class: 'eq-row' }, this.nameLbl, h('span', { class: 'eq-stretch' }),
        icon('save_icon.svg', 'save_overwrite', () => this.onQuickSave()),
        icon('save_as_icon.svg', 'save_as', () => this.onSaveAs()),
        icon('star_icon.svg', 'add_to_favorites', () => this.onStar()),
        icon('reset_icon.svg', 'reset_to_flat', () => this.loadAndEmit('Flat')),
        icon('import_icon.svg', 'import_preset', () => this.onImport('')),
        icon('export_icon.svg', 'export_preset', () => this.onExport()),
        this.exportStatus),
      h('div', { class: 'eq-row' }, h('button', { class: 'eq-search-btn', onclick: () => this.onSearch() }, `🔍  ${t('search_preset')}`),
        h('span', { class: 'eq-stretch' }), this.favCount),
      this.slots);
    if (this.channel === 'output') {
      this.passthrough = h('input', { type: 'checkbox' });
      this.passthrough.checked = !!st.passthrough;
      this.passthrough.addEventListener('change', () => this.onPassthrough(this.passthrough.checked));
      presetCard.append(h('label', { class: 'eq-check', title: t('output_passthrough_hint') }, this.passthrough, t('output_passthrough')));
    }

    // ── EQ card
    this.revertBtn = h('button', { class: 'eq-revert', title: t('revert_hint'), hidden: true, onclick: () => this.onRevert() }, t('revert'));
    this.status = h('span', { class: 'eq-apply-status' });
    this.curve = new EqCurve(A, { onChange: b => this.onBandsChanged(b) });
    this.macros = new MacroSliders(A, this.channel, st.macros, () => { this.updateMacroCurve(); this.scheduleApply(); });
    const eqCard = h('div', { class: 'eq-card eq-eq-card' },
      h('div', { class: 'eq-row' }, h('span', {}, t('equalizer')), h('span', { class: 'eq-stretch' }), this.revertBtn, this.status),
      this.curve.el, h('div', { class: 'eq-macro-sep' }, t('macro')), this.macros.el);

    this.el.append(presetCard, eqCard);

    // ── settings card
    if (this.channel === 'output') {
      this.el.append(h('div', { class: 'eq-card eq-settings-card eq-empty' }));
    } else if (['game', 'chat', 'media', 'aux'].includes(this.channel)) {
      const card = h('div', { class: 'eq-card eq-settings-card' });
      if (this.channel !== 'chat') {
        const sp = this.channel === 'game' ? 'game' : 'media';
        this.spatial = new SpatialAudio(A, {
          channel: sp, sonarChannel: this.channel, state: st.spatial,
          activePreset: () => this.active, onChange: () => page.onSpatialChanged(this.channel),
        });
        this.spatial.el.hidden = !ctx.hasSpatial;
        card.append(this.spatial.el, h('div', { class: 'eq-sep', hidden: !ctx.hasSpatial }));
      }
      this.boost = new BoostVolume(A, { state: st.boost, onChange: () => page.onBoostChanged(this.channel) });
      this.smart = new SmartVolume(A, { state: st.smart, onChange: () => page.onBoostChanged(this.channel) });
      card.append(this.boost.el, h('div', { class: 'eq-sep' }), this.smart.el);
      this.el.append(card);
    }
    if (this.channel === 'micro') {
      this.micro = new MicroCards(A, { noiseCanceling: !A.mac, state: st.processing, plugins: ctx.plugins, onChange: ch => this.onMicroChanged(ch) });
      this.el.append(this.micro.el);
    }

    this.curve.setBands(this.curBands);
    this.updateMacroCurve();
    this.refreshDisplay();
    if (this.passthrough?.checked) this.setEqEnabled(false);
    if (this.channel === 'micro' && !ctx.microConfExists) this.scheduleApply();
  }

  // ── preset bar ───────────────────────────────────────────────────────────
  refreshDisplay() {
    const A = this.A, h = A.h, t = k => A.t('ui', k);
    this.nameLbl.textContent = this.active;
    this.favCount.textContent = `${t('favorites')} (${this.favs.length})`;
    this.slots.replaceChildren();
    for (let start = 0; start < Math.max(this.favs.length, 1); start += FAV_ROW_SIZE) {
      const row = h('div', { class: 'eq-slot-row' });
      for (let i = start; i < Math.min(start + FAV_ROW_SIZE, this.favs.length); i++) {
        const f = this.favs[i], name = f.name;
        const slot = h('button', { class: 'eq-slot', title: name }, name.length > 16 ? name.slice(0, 15) + '…' : name);
        slot.addEventListener('click', () => this.loadAndEmit(name));
        slot.addEventListener('contextmenu', ev => {
          ev.preventDefault();
          const items = [{ label: `Remove "${name}"`, action: () => this.onFavRemove(i) }];
          if (f.custom) items.push({ label: t('delete_custom_preset'), action: () => this.onDeleteCustom(name) });
          popupMenu(A, ev.clientX, ev.clientY, items);
        });
        row.append(slot);
      }
      this.slots.append(row);
      if (!this.favs.length) break;
    }
  }
  async loadAndEmit(name) {
    const r = await this.A.api('equalizer.sonar.load', { channel: this.channel, name });
    if (!r.ok) return;
    this.active = r.name;
    this.refreshDisplay();
    // preset_selected → _on_preset_selected (the macro curve is redrawn
    // before macros_loaded sets the new macro values, as in Python).
    this.curBands = r.bands.map(b => band(b));
    this.presetBands = this.curBands.map(b => ({ ...b }));
    this.curve.setBands(this.curBands);
    this.updateMacroCurve();
    this.revertBtn.hidden = true;
    this.scheduleApply();
    if (this.spatial && r.spatial) this.spatial.applyLoaded(r.spatial);
    this.macros.show(r.macros);
    if (r.boost) this.page.syncBoostSmart(r.boost, r.smart);
    if (this.micro && r.processing) { this.micro.reload(r.processing); this.scheduleApply(); }
  }
  async onSearch() {
    const name = await searchPreset(this.A, this.channel, null);
    if (name) this.loadAndEmit(name);
    else this.refreshDisplay();
  }
  async onStar() {
    this.favs = await this.A.api('equalizer.sonar.star', { channel: this.channel, name: this.active });
    this.refreshDisplay();
  }
  async onFavRemove(i) {
    const names = this.favs.map(f => f.name);
    names.splice(i, 1);
    this.favs = await this.A.api('equalizer.sonar.favorites', { channel: this.channel, favs: names });
    this.refreshDisplay();
  }
  async onDeleteCustom(name) {
    const r = await this.A.api('equalizer.sonar.delete_custom', { channel: this.channel, name });
    this.favs = r.favs; this.active = r.active;
    this.refreshDisplay();
  }
  async onImport(url) {
    const r = await importDialog(this.A, this.channel, url);
    if (r) this.loadAndEmit(r.name);
  }
  async onExport() {
    const ex = await this.A.api('equalizer.sonar.export', { channel: this.channel, name: this.active });
    if (!ex.ok) { this.exportStatus.textContent = this.A.t('ui', 'export_no_preset'); return; }
    exportDialog(this.A, ex);
  }

  // ── saving ───────────────────────────────────────────────────────────────
  async writePreset(name, quick) {
    const bands = this.curve.getBands();
    const r = await this.A.api('equalizer.sonar.save', { channel: this.channel, name, quick, bands, macros: this.macros.get() });
    if (!r.saved) return false;
    this.curBands = bands.map(b => ({ ...b }));
    this.presetBands = bands.map(b => ({ ...b }));
    this.revertBtn.hidden = true;
    this.active = r.name; this.favs = r.favs;
    this.refreshDisplay();
    return true;
  }
  async onQuickSave() {
    if (await this.writePreset(this.active, true)) {
      this.status.textContent = this.A.t('ui', 'preset_saved');
      clearTimeout(this._st); this._st = setTimeout(() => { this.status.textContent = ''; }, 2000);
    } else this.onSaveAs();
  }
  async onSaveAs() {
    const name = await savePresetDialog(this.A);
    if (name) this.writePreset(name, false);
  }

  // ── EQ ───────────────────────────────────────────────────────────────────
  onBandsChanged(bands) {
    this.curBands = bands;
    this.revertBtn.hidden = bandsEqual(bands, this.presetBands);
    this.scheduleApply(BAND_APPLY_DELAY);
  }
  onRevert() {
    this.curBands = this.presetBands.map(b => ({ ...b }));
    this.curve.setBands(this.presetBands);
    this.revertBtn.hidden = true;
    this.scheduleApply(BAND_APPLY_DELAY);
  }
  updateMacroCurve() {
    const [b, v, a] = this.macros.get(), extra = [];
    for (const [key, db] of [['basses', b], ['voix', v], ['aigus', a]]) {
      if (Math.abs(db) >= 0.01) extra.push(band({ freq: MACRO_PARAMS[key][0], gain: db, q: MACRO_PARAMS[key][1] }));
    }
    this.curve.setExtraBands(extra);
  }
  setEqEnabled(on) { this.curve.setEnabled(on); this.macros.setEnabled(on); }
  async onPassthrough(on) {
    await this.A.api('equalizer.output.passthrough', { enabled: on });
    this.setEqEnabled(!on);
    this.doApply();
    this.A.api('equalizer.reapply_overrides', { timeout: 1.0 }).catch(() => {});
  }
  async onMicroChanged(changes) {
    await this.A.api('equalizer.micro.set', { changes });
    this.scheduleApply();
  }
  scheduleApply(delay) {
    this.status.textContent = this.A.t('ui', 'pending');
    clearTimeout(this.applyTimer);
    this.applyTimer = setTimeout(() => this.doApply(), delay ?? APPLY_DELAY);
  }
  async doApply() {
    clearTimeout(this.applyTimer);
    if (this.running) { this.pendingApply = true; return; }
    this.pendingApply = false;
    this.running = true;
    const [basses, voix, aigus] = this.macros.get();
    this.status.textContent = this.A.t('ui', 'applying');
    let ok = false;
    try {
      ok = await this.A.api('equalizer.apply', { channel: this.channel, bands: this.curBands, basses, voix, aigus });
    } catch (e) { console.error(e); }
    this.status.textContent = this.A.t('ui', ok ? 'applied' : 'error');
    clearTimeout(this._st); this._st = setTimeout(() => { this.status.textContent = ''; }, 2000);
    this.running = false;
    if (this.pendingApply) { this.pendingApply = false; this.doApply(); }
  }
}

export class SonarPage {
  constructor(asm) {
    const A = this.A = asm, h = A.h;
    this.el = h('div', { class: 'eq-sonar' }, h('div', { class: 'placeholder' }, '…'));
    this.applyAllRunning = false; this.pendingApplyAll = false;
    this.spatialTimer = null;
    this.physicalOut = '';
    this.ready = this.build();
  }

  async build() {
    const A = this.A, h = A.h, t = k => A.t('ui', k);
    const init = await A.api('equalizer.sonar.init');
    this.el.replaceChildren();

    // safe-mode banner
    this.safeLabel = h('div', { class: 'eq-safe-text' }, t('safe_mode_banner'));
    this.safeBtn = h('button', { class: 'eq-safe-btn', onclick: () => this.onResetSafeMode() }, t('safe_mode_reset_btn'));
    this.banner = h('div', { class: 'eq-safe-banner', hidden: !init.safe_mode }, this.safeLabel, this.safeBtn);
    this.safeWorking = false;

    // stream guard
    const g = init.guard;
    this.guardToggle = A.toggle(g.enabled, () => this.onGuard());
    this.guardBoxes = {};
    const guardBar = h('div', { class: 'eq-bar' }, this.guardToggle, h('span', { class: 'eq-bar-title' }, t('stream_guard')));
    for (const ch of ['game', 'media', 'aux', 'chat']) {
      const cb = h('input', { type: 'checkbox' });
      cb.checked = (g.channels || []).includes(ch);
      cb.addEventListener('change', () => this.onGuard());
      this.guardBoxes[ch] = cb;
      guardBar.append(h('label', { class: 'eq-check eq-guard-check' }, cb, t(ch)));
    }
    guardBar.append(h('span', { class: 'eq-stretch' }), h('span', { class: 'eq-bar-hint' }, t('stream_guard_hint')));
    this.syncGuard();

    // automatic game preset
    const autoToggle = A.toggle(init.auto_game_preset, on => A.api('equalizer.autogame.set', { enabled: on }));
    const autoHint = t(A.mac ? 'auto_game_preset_hint_macos' : 'auto_game_preset_hint');
    const autoBar = h('div', { class: 'eq-bar', title: autoHint }, autoToggle,
      h('span', { class: 'eq-bar-title' }, t('auto_game_preset')), h('span', { class: 'eq-stretch' }),
      h('span', { class: 'eq-bar-hint eq-bar-hint-wrap' }, autoHint));

    // channel tabs
    const ctx = { hasSpatial: init.has_spatial, plugins: init.plugins, microConfExists: init.micro_conf_exists };
    this.tabs = {};
    this.outputRows = {};
    const bar = h('div', { class: 'eq-tabbar' });
    const pane = h('div', { class: 'eq-tabpane' });
    this.softEq = A.mac ? new SoftEqBar(A) : null;
    for (const ch of A.mac ? MAC_CHANNELS : CHANNELS) {
      const tab = new ChannelTab(this, init.channels[ch], ctx);
      this.tabs[ch] = tab;
      let top = null;
      if (A.mac) { /* the bar above has the devices */ } else if (ch === 'micro') {
        this.microSource = new SettingsWidget(A, { section: 'general', keys: ['micro_input_source'], compact: true });
        top = h('div', { class: 'eq-micro-source' }, this.microSource.el);
      } else {
        const row = new OutputRow(A, id => (ch === 'output' ? this.onOutputPicked(id) : this.onChannelOutput(ch, id)));
        this.outputRows[ch] = row;
        top = row.el;
      }
      if (top) tab.el.prepend(top);
      tab.el.hidden = true;
      pane.append(tab.el);
      const b = h('button', { class: 'eq-tabbtn', onclick: () => this.select(ch) }, t(ch));
      tab.btn = b;
      bar.append(b);
    }
    if (A.mac) this.el.append(this.softEq.el, autoBar);
    else this.el.append(this.banner, guardBar, autoBar);
    this.el.append( h('div', { class: 'eq-tabs' }, bar, pane));
    this.select('game');
    if (!A.mac) this.refreshOutputs();
  }

  async importLink(url) {
    await this.ready;
    this.select('game');
    return this.tabs.game.onImport(url);
  }
  select(ch) {
    for (const [k, tab] of Object.entries(this.tabs)) {
      tab.el.hidden = k !== ch;
      tab.btn.classList.toggle('selected', k === ch);
    }
    this.current = ch;
    requestAnimationFrame(() => this.tabs[ch].curve.paint());
  }

  // timers that ran while the page was visible
  show() {
    this.ready.then(() => {
      clearInterval(this.safeTimer); clearInterval(this.outTimer);
      if (this.softEq) this.softEq.show();
      else {
        this.safeTimer = setInterval(() => { if (!document.hidden) this.refreshSafeMode(); }, 3000);
        this.outTimer = setInterval(() => { if (!document.hidden) this.refreshOutputs(); }, 5000);
        this.refreshSafeMode();
        this.refreshOutputs();
      }
      for (const tab of Object.values(this.tabs)) tab.spatial?.hrir.shown();
      this.microSource?.shown();
      this.tabs[this.current]?.curve.paint();
    });
  }
  hide() { clearInterval(this.safeTimer); clearInterval(this.outTimer); this.softEq?.hide(); }

  updateSettings(s) {
    if (!this.tabs) return;
    this.physicalOut = s.physical_out || '';
    this.microSource?.updateSettings(s);
    for (const ch of ['game', 'media', 'aux']) this.tabs[ch]?.spatial?.hrir.updateSettings(s);
  }

  // ── safe mode ────────────────────────────────────────────────────────────
  async refreshSafeMode() {
    let armed = false;
    try { armed = await this.A.api('equalizer.safemode'); } catch { armed = false; }
    if (this.safeWorking) return;
    this.banner.hidden = !armed;
  }
  async onResetSafeMode() {
    if (this.safeWorking) return;
    this.safeWorking = true;
    this.safeBtn.disabled = true;
    this.safeBtn.textContent = this.A.t('ui', 'safe_mode_reset_btn_working');
    let r = { ok: false, armed: true };
    try { r = await this.A.api('equalizer.safemode.reset'); } catch (e) { console.error(e); }
    this.safeBtn.disabled = false;
    this.safeBtn.textContent = this.A.t('ui', 'safe_mode_reset_btn');
    if (r.ok && !r.armed) this.banner.hidden = true;
    this.safeWorking = false;
    this.refreshSafeMode();
  }

  // ── stream guard ─────────────────────────────────────────────────────────
  syncGuard() { for (const cb of Object.values(this.guardBoxes)) cb.disabled = !this.guardToggle.input.checked; }
  onGuard() {
    this.syncGuard();
    const channels = Object.entries(this.guardBoxes).filter(([, cb]) => cb.checked).map(([ch]) => ch);
    this.A.api('equalizer.guard.set', { enabled: this.guardToggle.input.checked, channels });
  }

  // ── outputs ──────────────────────────────────────────────────────────────
  async refreshOutputs() {
    if (!this.outputRows) return;
    let r;
    try { r = await this.A.api('equalizer.outputs.refresh', { physical_out: this.physicalOut }); } catch { return; }
    const hl = this.A.t('ui', 'headset_output');
    this.outputRows.output.show(r.output.devices, r.output.current, r.output.fallback_note, hl);
    for (const ch of ['game', 'media', 'aux', 'chat']) this.outputRows[ch].show(r.channels[ch].devices, r.channels[ch].current, '', hl);
    if (r.schedule_output_apply) this.tabs.output.scheduleApply();
  }
  async onOutputPicked(id) {
    if (!id) return;
    const r = await this.A.api('equalizer.outputs.pick', { id });
    const o = r.output;
    if (o) this.outputRows.output.show(o.devices, o.current, o.fallback_note, this.A.t('ui', 'headset_output'));
    if (r.schedule_output_apply) this.tabs.output.scheduleApply();
  }
  onChannelOutput(ch, id) { this.A.api('equalizer.outputs.channel', { channel: ch, id }); }

  // ── cross-channel signals ────────────────────────────────────────────────
  onSpatialChanged(channel) {
    // Only the Game and Media sections were wired in SonarPage (Aux's
    // Spatial section saves its state without applying it).
    if (channel !== 'game' && channel !== 'media') return;
    this.tabs[channel].scheduleApply();
    clearTimeout(this.spatialTimer);
    this.spatialTimer = setTimeout(() => this.A.dbus('Config', 'ApplySpatialAudio')
      .catch(e => console.error('Error in apply_spatial_audio:', e)), SPATIAL_APPLY_DELAY);
  }
  onBoostChanged(channel) {
    // Game, Media and Chat Boost/Smart Volume are wired; Aux's only save.
    if (channel === 'aux') return;
    this.scheduleApplyAll();
  }
  async scheduleApplyAll() {
    if (this.applyAllRunning) { this.pendingApplyAll = true; return; }
    this.pendingApplyAll = false;
    this.applyAllRunning = true;
    try {
      const ok = await this.A.api('equalizer.apply_all');
      if (!ok) console.warn('_ApplyAllWorker reported failure');
    } catch (e) { console.warn('_ApplyAllWorker reported failure', e); }
    this.applyAllRunning = false;
    if (this.pendingApplyAll) { this.pendingApplyAll = false; this.scheduleApplyAll(); }
  }
  // A preset's Boost / Smart Volume settings (shared files): every tab that
  // shows them reads them again.
  syncBoostSmart(boost, smart) {
    for (const tab of Object.values(this.tabs)) {
      tab.boost?.setState(boost);
      tab.smart?.setState(smart);
    }
  }
  // Channels page / tray applied a preset elsewhere: show it, no re-apply.
  async notifyExternalPresetChange(channel, name) {
    const tab = this.tabs?.[channel];
    if (!tab || channel === 'micro') return;
    const st = await this.A.api('equalizer.sonar.channel', { channel });
    if (st.active !== name) return;
    clearTimeout(tab.applyTimer); // bands of the preset that was replaced
    tab.status.textContent = '';
    tab.active = st.active; tab.favs = st.favs;
    tab.refreshDisplay();
    tab.macros.show(st.macros);
    tab.revertBtn.hidden = true;
    tab.curBands = st.bands.map(b => band(b));
    tab.presetBands = tab.curBands.map(b => ({ ...b }));
    tab.curve.setBands(tab.curBands);
    tab.updateMacroCurve();
  }
}

export { COMMUNITY_COLOR };
