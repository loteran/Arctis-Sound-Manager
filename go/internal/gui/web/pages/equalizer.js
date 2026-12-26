// Equalizer page (gui/equalizer_page.EqualizerPage): the EQ mode card
// (Sonar ↔ Custom, _ToggleWorker on the server), the custom 10-band EQ of
// the headset, and the embedded Sonar page.

import { loadCSS, onSettings, startFeed } from './headset/common.js';
import { CustomEq } from './equalizer/custom.js';
import { SonarPage } from './equalizer/sonar.js';

let A, page;

class EqualizerPage {
  constructor(asm, el) {
    const h = asm.h, t = k => asm.t('ui', k);
    this.A = asm;
    this.hwAvailable = null; // set_hardware_eq_available not called yet
    this.busy = false;
    this.title = h('div', { class: 'eq-section-title' }, t('equalizer'));
    this.modeCaption = h('span', { class: 'eq-mode-caption' }, t('current_mode'));
    this.modeLabel = h('span', { class: 'eq-mode-label' });
    this.button = h('button', { class: 'eq-mode-btn', onclick: () => this.onToggle() });
    this.desc = h('div', { class: 'eq-mode-desc' });
    this.custom = new CustomEq(asm);
    this.sonar = new SonarPage(asm);
    this.root = h('div', { class: 'eq-page' }, this.title,
      h('div', { class: 'eq-card eq-mode-card' }, h('div', { class: 'eq-row' }, this.modeCaption, this.modeLabel, this.button), this.desc),
      this.custom.el, this.sonar.el);
    el.append(this.root);
    this.mode = 'custom';
    this.visible = false;
    this.openEvents();
  }

  // The "equalizer" server events (toggle countdown / done).
  openEvents() {
    const es = new EventSource('/events');
    es.addEventListener('equalizer', ev => {
      const d = JSON.parse(ev.data);
      if (d.kind === 'toggle') this.button.textContent = this.A.t('ui', 'please_wait').replace('%d', d.countdown);
      else if (d.kind === 'toggle-done') this.onToggleDone(d.ok, d.mode);
    });
    es.onerror = () => { es.close(); setTimeout(() => this.openEvents(), 2000); };
  }

  async refresh(failed) {
    const t = k => this.A.t('ui', k);
    const r = await this.A.api('equalizer.mode');
    let mode = r.mode;
    if (this.hwAvailable === false) mode = 'sonar';
    this.mode = mode;
    const sonar = mode === 'sonar';
    this.title.textContent = t(sonar ? 'sonar' : 'equalizer');
    this.modeLabel.textContent = t(sonar ? 'sonar' : 'custom_eq');
    this.desc.textContent = t(sonar ? 'sonar_active_desc' : 'custom_active_desc');
    this.desc.classList.remove('failed');
    if (failed) { this.desc.textContent = t('switch_failed'); this.desc.classList.add('failed'); }
    if (!this.busy) this.button.textContent = t(sonar ? 'switch_to_custom' : 'switch_to_sonar');
    this.custom.el.hidden = sonar;
    this.sonar.el.hidden = !sonar;
    this.modeLabel.classList.toggle('custom', !(sonar || this.hwAvailable === false));
  }

  async onToggle() {
    if (this.busy) return;
    this.busy = true;
    this.button.disabled = true;
    this.button.textContent = this.A.t('ui', 'restarting_audio');
    const r = await this.A.api('equalizer.mode.toggle').catch(() => false);
    if (!r) { this.busy = false; this.button.disabled = false; this.refresh(); }
  }
  onToggleDone(ok) {
    this.busy = false;
    this.button.disabled = false;
    this.refresh(!ok);
  }

  // main_app._apply_hardware_eq_settings
  async updateSettings(s) {
    if (!s || typeof s !== 'object') return;
    this.sonar.updateSettings(s);
    if ('has_hardware_eq' in s) await this.setHardwareEqAvailable(!!s.has_hardware_eq);
    if ('hardware_eq_range_db' in s) this.custom.setRange(Math.trunc(Number(s.hardware_eq_range_db)));
  }
  async setHardwareEqAvailable(on) {
    if (this.hwAvailable === on) return;
    this.hwAvailable = on;
    this.button.hidden = !on;
    if (!on) await this.A.api('equalizer.mode.force_sonar');
    this.refresh();
  }

  show() {
    this.visible = true;
    this.custom.startPoll();
    this.sonar.show();
    this.refresh();
  }
  hide() {
    this.visible = false;
    this.custom.stopPoll();
    this.sonar.hide();
  }
}

export async function mount(el, asm) {
  A = asm;
  loadCSS('pages/headset.css');
  loadCSS('pages/equalizer.css');
  page = new EqualizerPage(asm, el);
  asm.on('eq-preset-applied', d => page.sonar.notifyExternalPresetChange(d.channel, d.name));
  await page.refresh();
  startFeed(asm);
  onSettings(s => page.updateSettings(s));
}

// A preset's arctis-asm:// link.
export function importLink(url) { return page?.sonar.importLink(url); }

export function show() { page?.show(); }
export function hide() { page?.hide(); }
