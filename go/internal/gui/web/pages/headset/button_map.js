// button_map_widget.QButtonMapWidget: button mappings as a grid, one column
// per side (headed by the earbud or headphone), one row per gesture.

import { pyTruthy } from './common.js';
import { SettingsWidget } from './settings_widget.js';

const PATTERN = /^(left|right)_(1_tap|2_tap|3_tap|med_hold|hold)$/;
const SIDES = ['left', 'right'];
const GESTURES = ['1_tap', '2_tap', '3_tap', 'med_hold', 'hold'];
const ICON = 20;

export function fits(names) {
  names = [...names];
  return names.length > 0 && names.every(n => PATTERN.test(n));
}

// An SvgIconWidget: the image tinted with a theme colour (CSS variable).
export function icon(asm, file, colorVar, size, mirrored = false) {
  return asm.h('span', {
    class: 'hs-icon' + (mirrored ? ' mirrored' : ''),
    style: {
      width: size + 'px', height: size + 'px', background: `var(--${colorVar})`,
      webkitMaskImage: `url(img/${file})`, maskImage: `url(img/${file})`,
    },
  });
}

export class ButtonMapWidget extends SettingsWidget {
  constructor(asm, keys) {
    super(asm, { title: null, section: 'device', keys, compact: true });
    this.controlsOnly = true;
    this.buds = false;
    this.grid = asm.h('div', { class: 'hs-btnmap' });
    this.main.append(this.grid);
  }

  // A row of buttons per cell would not fit two columns: always a drop-down.
  tooLongForButtons() { return true; }

  setAvailableStatusKeys(keys) {
    super.setAvailableStatusKeys(keys);
    const ks = new Set(keys);
    const buds = ks.has('left_bud_battery') || ks.has('right_bud_battery');
    if (buds !== this.buds) {
      this.buds = buds;
      this.refreshPanel();
    }
  }

  refreshPanel() {
    const { h, t } = this.asm;
    this.grid.replaceChildren();
    this.widgets.clear();
    const cells = new Map();
    for (const [name, value] of this.orderedSettings()) {
      const config = this.settingsConfig?.[name];
      const m = PATTERN.exec(name);
      if (!config || !m || pyTruthy(config.hidden) || config.type === null) continue;
      const control = this.getWidget(config, value);
      if (!control) continue;
      if (config.type === 'button_group') control.title = t('settings', name);
      this.widgets.set(name, control);
      cells.set(m[1] + '|' + m[2], control);
    }
    const keys = [...cells.keys()].map(k => k.split('|'));
    const sides = SIDES.filter(s => keys.some(([side]) => side === s));
    const gestures = GESTURES.filter(g => keys.some(([, gesture]) => gesture === g));
    this.grid.style.gridTemplateColumns = `auto ${sides.map(() => 'auto').join(' ')} 1fr`;
    const place = (el, row, col) => { el.style.gridRow = row + 1; el.style.gridColumn = col + 1; this.grid.append(el); };
    sides.forEach((side, i) => place(this.sideHeader(side), 0, i + 1));
    gestures.forEach((gesture, r) => {
      place(this.gestureHeader(gesture), r + 1, 0);
      sides.forEach((side, i) => {
        const c = cells.get(side + '|' + gesture);
        if (c) place(c, r + 1, i + 1);
      });
    });
    this.applyConditionalVisibility();
  }

  sideHeader(side) {
    const { h, t } = this.asm;
    const file = this.buds ? 'earbud_icon.svg' : 'headphone_icon.svg';
    // The earbud icon is drawn as a left bud; the right one faces it.
    return h('div', { class: 'hs-btnmap-side' },
      icon(this.asm, file, 'ACCENT', ICON, this.buds && side === 'right'),
      h('span', {}, t('ui', `button_side_${side}`)));
  }

  gestureHeader(gesture) {
    const { h, t } = this.asm;
    const el = h('div', { class: 'hs-btnmap-gesture' });
    if (gesture.endsWith('_tap')) {
      const taps = +gesture[0];
      for (let i = 0; i < taps; i++) {
        if (i) el.append(h('span', { class: 'plus' }, '+'));
        el.append(icon(this.asm, 'tap_icon.svg', 'TEXT_PRIMARY', ICON));
      }
      el.title = t('ui', 'button_gesture_taps', { count: taps });
    } else {
      el.append(icon(this.asm, 'tap_icon.svg', 'TEXT_PRIMARY', ICON), h('span', {}, t('ui', `button_gesture_${gesture}`)));
    }
    return el;
  }
}
