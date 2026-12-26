// anc_widget.QAncWidget: noise cancelling mode pills (Off / Transparent /
// ANC), the transparency level fallback slider and the ANC strength pills,
// held disabled until the headset's status confirms a change (5 s at most).

import { changeSetting } from './common.js';

const MODE_LABELS = [['off', 'Off', 0], ['transparent', 'Transparent', 1], ['on', 'ANC', 2]];
const ANC_LEVELS = { low: 1, medium: 2, high: 3 };
const isDict = v => v !== null && typeof v === 'object' && !Array.isArray(v);

export class AncWidget {
  constructor(asm, { onModeChanged } = {}) {
    const { h, t } = asm;
    this.asm = asm;
    this.onModeChanged = onModeChanged || (() => {});
    this.currentMode = 'off';
    this.reportsMode = true;
    this.savedValue = null;
    this.pendingMode = null;
    this.pendingLevel = null;
    this.pendingAncLevel = null;
    this.currentAncLevel = null;
    this.hasAncLevel = false;
    this.levelRowFallback = false;
    this.timer = null;

    this.pills = {};
    const pillsRow = h('div', { class: 'hs-anc-pills' });
    for (const [key, label, value] of MODE_LABELS) {
      const p = h('button', { class: 'hs-pill', onclick: () => this.onModeClicked(key, value) }, label);
      this.pills[key] = p;
      pillsRow.append(p);
    }

    this.levelSlider = h('input', { type: 'range', min: 1, max: 10, class: 'hs-anc-slider' });
    this.levelSlider.value = 5;
    asm.syncRange(this.levelSlider);
    this.levelLabel = h('span', { class: 'hs-anc-level-value' }, '50%');
    let last = 5;
    this.levelSlider.addEventListener('input', () => {
      const v = +this.levelSlider.value;
      if (v === last) return;
      last = v;
      this.onLevelChanged(v);
    });
    this.levelSlider.syncLast = v => { last = v; };
    this.levelRow = h('div', { class: 'hs-anc-row' }, h('span', { class: 'hs-anc-title' }, 'Level:'), this.levelSlider, this.levelLabel);
    this.levelRow.hidden = true;

    this.ancLevelPills = {};
    this.ancLevelRow = h('div', { class: 'hs-anc-row' }, h('span', { class: 'hs-anc-title' }, t('status', 'anc_level') + ':'));
    for (const [key, value] of Object.entries(ANC_LEVELS)) {
      const p = h('button', { class: 'hs-pill', onclick: () => this.onAncLevelClicked(key, value) }, t('status_values', key));
      this.ancLevelPills[key] = p;
      this.ancLevelRow.append(p);
    }
    this.ancLevelRow.hidden = true;

    this.el = h('div', { class: 'hs-anc' }, pillsRow, this.levelRow, this.ancLevelRow);
    this.paint();
  }

  paint() {
    for (const [k, p] of Object.entries(this.pills)) p.classList.toggle('active', k === this.currentMode);
    for (const [k, p] of Object.entries(this.ancLevelPills)) p.classList.toggle('active', k === this.currentAncLevel);
  }

  startTimeout() {
    clearTimeout(this.timer);
    this.timer = setTimeout(() => this.onTimeout(), 5000);
  }
  stopTimeout() { clearTimeout(this.timer); this.timer = null; }

  updateStatus(status) {
    const headset = status?.headset;
    if (!isDict(headset) || !Object.keys(headset).length) return;
    if (!isDict(headset.noise_cancelling)) {
      const first = this.reportsMode;
      this.reportsMode = false;
      this.pendingMode = null;
      this.pendingLevel = null;
      this.stopTimeout();
      this.setWidgetsEnabled(true);
      if (first) this.applySavedMode(this.savedValue);
      return;
    }
    this.reportsMode = true;
    const nc = headset.noise_cancelling;
    const mode = Object.hasOwn(nc, 'value') ? nc.value : 'off';
    const tr = headset.transparent_noise_cancelling_level;
    const level = isDict(tr) && Object.hasOwn(tr, 'value') ? tr.value : null;
    const anc = headset.anc_level;
    this.hasAncLevel = isDict(anc);
    let ancLevel = this.hasAncLevel ? anc.value : null;
    if (!Object.hasOwn(ANC_LEVELS, ancLevel)) ancLevel = null;

    let waiting = false;
    if (this.pendingMode !== null) {
      if (mode === this.pendingMode) this.pendingMode = null; else waiting = true;
    }
    if (this.pendingLevel !== null && level !== null) {
      if (Math.trunc(level) === this.pendingLevel) this.pendingLevel = null; else waiting = true;
    }
    if (this.pendingAncLevel !== null && ancLevel !== null) {
      if (ancLevel === this.pendingAncLevel) this.pendingAncLevel = null; else waiting = true;
    }
    if (waiting) return;
    this.stopTimeout();
    this.setWidgetsEnabled(true);
    this.setState(mode, level);
    this.setAncLevel(ancLevel);
  }

  setWidgetsEnabled(on) {
    for (const p of Object.values(this.pills)) p.disabled = !on;
    this.levelSlider.disabled = !on;
    for (const p of Object.values(this.ancLevelPills)) p.disabled = !on;
  }

  onTimeout() {
    this.pendingMode = null;
    this.pendingLevel = null;
    this.pendingAncLevel = null;
    this.setWidgetsEnabled(true);
  }

  setLevelRowFallback(on) {
    this.levelRowFallback = !!on;
    this.levelRow.hidden = !(this.levelRowFallback && this.reportsMode && this.currentMode === 'transparent');
  }

  applySavedMode(value) {
    this.savedValue = value;
    if (this.reportsMode || this.pendingMode !== null) return;
    const m = MODE_LABELS.find(([, , v]) => v === value || (typeof value === 'boolean' && v === +value));
    if (m) this.setState(m[0], null);
  }

  setState(mode, level) {
    this.currentMode = mode;
    this.paint();
    const transparent = mode === 'transparent';
    this.levelRow.hidden = !(this.levelRowFallback && transparent && this.reportsMode);
    this.onModeChanged(mode);
    if (transparent && level !== null) {
      const perc = Math.trunc(level);
      const v = Math.max(1, Math.floor(perc / 10));
      this.levelSlider.value = v;
      this.levelSlider.syncLast(+this.levelSlider.value);
      this.asm.syncRange(this.levelSlider);
      this.levelLabel.textContent = `${perc}%`;
    }
    this.ancLevelRow.hidden = !(mode === 'on' && this.hasAncLevel);
  }

  setAncLevel(level) {
    if (level === null) return;
    this.currentAncLevel = level;
    this.paint();
  }

  onModeClicked(key, value) {
    if (key === this.currentMode) return;
    this.currentMode = key;
    this.pendingMode = key;
    this.paint();
    this.levelRow.hidden = !(this.levelRowFallback && key === 'transparent' && this.reportsMode);
    this.ancLevelRow.hidden = !(key === 'on' && this.hasAncLevel);
    this.onModeChanged(key);
    if (this.reportsMode) {
      this.setWidgetsEnabled(false);
      this.startTimeout();
    } else this.pendingMode = null;
    changeSetting('noise_cancelling', value);
  }

  onLevelChanged(value) {
    this.levelLabel.textContent = `${value * 10}%`;
    this.pendingLevel = value * 10;
    this.setWidgetsEnabled(false);
    this.startTimeout();
    changeSetting('transparent_level', value);
  }

  onAncLevelClicked(key, value) {
    if (key === this.currentAncLevel) return;
    this.setAncLevel(key);
    this.pendingAncLevel = key;
    this.setWidgetsEnabled(false);
    this.startTimeout();
    changeSetting('anc_level', value);
  }
}
