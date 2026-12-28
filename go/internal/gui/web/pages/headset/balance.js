// output_balance_widget.QOutputBalanceWidget: separate left / right output
// level behind a toggle, at the bottom of the General card.

import { changeSetting, pyIsInt, pyTruthy } from './common.js';
import { dualState } from './settings_widget.js';

const SEND_DELAY_MS = 200; // coalesce a drag into a few writes

export class OutputBalance {
  constructor(asm) {
    const { h, t } = asm;
    this.asm = asm;
    this.pending = {};
    this.timer = null;
    this.toggle = dualState(asm, {
      offText: t('settings_values', 'off'), onText: t('settings_values', 'on'), on: false, accent: true,
      onchange: on => { this.slidersBox.hidden = !on; changeSetting('output_balance_enabled', on); },
    });
    const label = h('span', { class: 'hs-row-label' }, t('ui', 'output_balance_toggle'));
    label.style.width = '200px';
    this.rows = {};
    this.slidersBox = h('div', { class: 'hs-balance-sliders' });
    for (const side of ['left', 'right']) {
      const slider = h('input', { type: 'range', min: 0, max: 100 });
      slider.value = 100;
      asm.syncRange(slider);
      const value = h('span', { class: 'hs-balance-value' }, '100%');
      slider.down = false;
      slider.addEventListener('pointerdown', () => { slider.down = true; });
      slider.addEventListener('pointerup', () => { slider.down = false; });
      slider.addEventListener('pointercancel', () => { slider.down = false; });
      slider.addEventListener('input', () => this.onSlider(side, +slider.value));
      this.slidersBox.append(h('div', { class: 'hs-balance-row' },
        h('span', { class: 'hs-balance-name' }, t('ui', `output_volume_${side}`)), slider, value));
      this.rows[side] = { slider, value };
    }
    this.slidersBox.hidden = true;
    this.el = h('div', { class: 'hs-balance' },
      h('div', { class: 'hs-divider' }),
      h('div', { class: 'hs-row' }, label, this.toggle, h('span', { class: 'hs-stretch' })),
      h('div', { class: 'hs-balance-hint' }, t('ui', asm.mac ? 'output_balance_hint_macos' : 'output_balance_hint')),
      this.slidersBox);
    this.el.hidden = true;
  }

  // Mirror the saved settings, except for a control the user is moving.
  updateFromSettings(general) {
    const enabled = pyTruthy(general.output_balance_enabled ?? false);
    this.toggle.setState(enabled);
    this.slidersBox.hidden = !enabled;
    for (const side of ['left', 'right']) {
      const { slider, value } = this.rows[side];
      if (slider.down || side in this.pending) continue;
      const pct = general[`output_volume_${side}`] ?? 100;
      if (pyIsInt(pct) && +slider.value !== +pct) {
        slider.value = +pct;
        this.asm.syncRange(slider);
        value.textContent = `${pct === true ? 'True' : pct === false ? 'False' : pct}%`;
      }
    }
  }

  onSlider(side, v) {
    this.rows[side].value.textContent = `${v}%`;
    this.pending[side] = v;
    clearTimeout(this.timer);
    this.timer = setTimeout(() => this.sendPending(), SEND_DELAY_MS);
  }

  sendPending() {
    const p = this.pending;
    this.pending = {};
    for (const [side, v] of Object.entries(p)) changeSetting(`output_volume_${side}`, v);
  }
}
