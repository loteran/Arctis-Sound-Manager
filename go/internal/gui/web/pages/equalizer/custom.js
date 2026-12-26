// equalizer_page.py, custom mode: the headset's on-device 10-band EQ
// (_EqSlider / _TickSlider / _ScaleWidget) and its presets (eq_presets.json,
// _LoadPresetDialog). Bands travel as raw values: 20 = 0 dB, 0.5 dB steps.

const EQ_BANDS = ['31', '62', '125', '250', '500', '1K', '2K', '4K', '8K', '16K'];
const SLIDER_H = 220;
const CAP_W = 26, CAP_H = 24;
const SLIDER_M = CAP_H / 2;
const FREQ_LBL_H = 24, VAL_LBL_H = 26;
const GROOVE_W = 6, TICK_SHORT = 5, TICK_LONG = 12;

// _round_to_half: clamp to ±range, round to the nearest 0.5 dB.
export function roundToHalf(db, range = 10) {
  db = Math.max(-range, Math.min(range, db));
  return pyRoundInt(db * 2) / 2;
}
// round() → banker's rounding.
function pyRoundInt(x) {
  const f = Math.floor(x), d = x - f;
  if (d > 0.5) return f + 1;
  if (d < 0.5) return f;
  return f % 2 === 0 ? f : f + 1;
}
export function formatDb(sliderVal) {
  const db = sliderVal * 0.5;
  if (db === 0) return '0';
  return (db > 0 ? '+' : '') + db.toFixed(1);
}
// f"{db:+g}" for the scale (whole or half dB).
function fmtG(db) { return db ? (db > 0 ? '+' : '') + String(db) : '0'; }

// paint_fader_cap: the mixing-desk cap.
export function paintCap(p, x, y, w, hgt, enabled = true) {
  const rr = (x0, y0, ww, hh, r) => { p.beginPath(); p.roundRect(x0, y0, ww, hh, r); };
  const bx = x + 0.5, by = y + 0.5, bw = w - 1, bh = hgt - 3;
  for (const [off, a] of [[2.5, 40], [1.5, 60], [0.8, 80]]) {
    p.fillStyle = `rgba(0,0,0,${a / 255})`; rr(bx, by + off, bw, bh, 4); p.fill();
  }
  let g = p.createLinearGradient(0, by, 0, by + bh);
  g.addColorStop(0, '#ffffff'); g.addColorStop(0.5, '#ececec'); g.addColorStop(1, '#d2d2d2');
  p.fillStyle = g; p.strokeStyle = 'rgba(0,0,0,0.27)'; p.lineWidth = 1;
  rr(bx, by, bw, bh, 4); p.fill(); p.stroke();
  const fx = bx + 3, fy = by + 2.5, fw = bw - 6, fh = bh - 6;
  g = p.createLinearGradient(0, fy, 0, fy + fh);
  g.addColorStop(0, '#f4f4f4'); g.addColorStop(0.55, '#dcdcdc'); g.addColorStop(1, '#b9b9b9');
  p.fillStyle = g; p.strokeStyle = 'rgba(0,0,0,0.14)'; p.lineWidth = 0.8;
  rr(fx, fy, fw, fh, 2.5); p.fill(); p.stroke();
  p.strokeStyle = 'rgba(255,255,255,0.78)'; p.lineWidth = 1;
  p.beginPath(); p.moveTo(fx + 2, fy + fh + 1.5); p.lineTo(fx + fw - 2, fy + fh + 1.5); p.stroke();
  if (!enabled) { p.fillStyle = 'rgba(0,0,0,0.35)'; rr(bx, by, bw, bh, 4); p.fill(); }
}

// _EqSlider: frequency label, the tick slider, the editable value.
class EqSlider {
  constructor(asm, index, label, onChange) {
    const h = asm.h;
    this.index = index; this.range = 10; this.min = -20; this.max = 20; this.value = 0;
    this.onChange = onChange;
    this.canvas = h('canvas', { class: 'ceq-slider', tabindex: '0' });
    this.edit = h('input', { type: 'text', class: 'ceq-value', value: '0' });
    this.el = h('div', { class: 'ceq-col' }, h('div', { class: 'ceq-freq' }, label), this.canvas, this.edit);
    this.edit.addEventListener('keydown', e => { if (e.key === 'Enter') this.edit.blur(); });
    this.edit.addEventListener('change', () => this.onEdited());
    this.bind();
    new ResizeObserver(() => this.paint()).observe(this.canvas);
  }
  yFor(v, hgt) {
    const total = this.max - this.min, track = hgt - 2 * SLIDER_M;
    return SLIDER_M + Math.trunc((total - (v - this.min)) / total * track);
  }
  paint() {
    const cv = this.canvas, dpr = window.devicePixelRatio || 1;
    const w = cv.clientWidth, hgt = cv.clientHeight;
    if (!w || !hgt) return;
    cv.width = Math.round(w * dpr); cv.height = Math.round(hgt * dpr);
    const p = cv.getContext('2d');
    p.setTransform(dpr, 0, 0, dpr, 0, 0);
    p.clearRect(0, 0, w, hgt);
    const cx = Math.trunc(w / 2), half = GROOVE_W / 2;
    p.fillStyle = '#333';
    p.beginPath(); p.roundRect(cx - half, 0, GROOVE_W, hgt, 3); p.fill();
    const v = this.value;
    if (v !== 0) {
      const y0 = this.yFor(0, hgt), yh = this.yFor(v, hgt);
      p.fillStyle = v > 0 ? '#FF6600' : '#00AAFF';
      if (v > 0) p.fillRect(cx - half, yh, GROOVE_W, y0 - yh);
      else p.fillRect(cx - half, y0, GROOVE_W, yh - y0);
    }
    for (let val = this.min; val <= this.max; val++) {
      if (val % 2 !== 0) continue;
      const y = this.yFor(val, hgt) + 0.5;
      const len = val % 10 === 0 ? TICK_LONG : TICK_SHORT;
      p.strokeStyle = val === 0 ? '#999999' : '#555555'; p.lineWidth = 1;
      const hg = half + 2;
      p.beginPath(); p.moveTo(cx - hg - len, y); p.lineTo(cx - hg, y);
      p.moveTo(cx + hg, y); p.lineTo(cx + hg + len, y); p.stroke();
    }
    const cy = this.yFor(v, hgt);
    paintCap(p, cx - CAP_W / 2, cy - CAP_H / 2, CAP_W, CAP_H);
  }
  valueAt(ev) {
    const r = this.canvas.getBoundingClientRect();
    const track = r.height - 2 * SLIDER_M, total = this.max - this.min;
    const t = (ev.clientY - r.top - SLIDER_M) / track;
    return Math.round(this.max - t * total);
  }
  set(v, fire) {
    v = Math.max(this.min, Math.min(this.max, v));
    if (v === this.value) return;
    this.value = v;
    this.paint();
    if (fire) { this.edit.value = formatDb(v); this.onChange(this.index, v + 20); }
  }
  bind() {
    const cv = this.canvas;
    let down = false, grab = 0;
    cv.addEventListener('pointerdown', ev => {
      if (ev.button !== 0) return;
      cv.focus(); cv.setPointerCapture(ev.pointerId); down = true;
      const r = cv.getBoundingClientRect();
      const capY = r.top + this.yFor(this.value, r.height);
      const onCap = Math.abs(ev.clientY - capY) <= CAP_H / 2;
      grab = onCap ? this.valueAt(ev) - this.value : 0;
      if (!onCap) this.set(this.valueAt(ev), true);
      ev.preventDefault();
    });
    cv.addEventListener('pointermove', ev => { if (down) this.set(this.valueAt(ev) - grab, true); });
    const up = () => { down = false; };
    cv.addEventListener('pointerup', up);
    cv.addEventListener('pointercancel', up);
    cv.addEventListener('keydown', ev => {
      const step = { ArrowUp: 1, ArrowRight: 1, ArrowDown: -1, ArrowLeft: -1, PageUp: 10, PageDown: -10 }[ev.key];
      if (step) { this.set(this.value + step, true); ev.preventDefault(); }
      else if (ev.key === 'Home') { this.set(this.min, true); ev.preventDefault(); }
      else if (ev.key === 'End') { this.set(this.max, true); ev.preventDefault(); }
    });
  }
  setRange(range) {
    this.range = range;
    this.min = -2 * range; this.max = 2 * range;
    this.value = Math.max(this.min, Math.min(this.max, this.value));
    this.edit.value = formatDb(this.value);
    this.paint();
  }
  onEdited() {
    const v = Number(this.edit.value.replace(',', '.').trim());
    if (this.edit.value.trim() === '' || Number.isNaN(v)) { this.edit.value = formatDb(this.value); return; }
    const nv = Math.trunc(roundToHalf(v, this.range) * 2);
    this.set(nv, true);
    this.edit.value = formatDb(nv);
  }
  setRaw(raw) {
    const v = Math.max(this.min, Math.min(this.max, raw - 20));
    this.value = v;
    this.edit.value = formatDb(v);
    this.paint();
  }
}

// _ScaleWidget: +r, +r/2, 0, -r/2, -r beside the sliders.
class Scale {
  constructor(asm, alignRight) {
    this.alignRight = alignRight; this.range = 10;
    this.canvas = asm.h('canvas', { class: 'ceq-scale' });
    new ResizeObserver(() => this.paint()).observe(this.canvas);
  }
  setRange(r) { this.range = r; this.paint(); }
  paint() {
    const cv = this.canvas, dpr = window.devicePixelRatio || 1;
    const w = cv.clientWidth, hgt = cv.clientHeight;
    if (!w || !hgt) return;
    cv.width = Math.round(w * dpr); cv.height = Math.round(hgt * dpr);
    const p = cv.getContext('2d');
    p.setTransform(dpr, 0, 0, dpr, 0, 0);
    p.clearRect(0, 0, w, hgt);
    p.font = 'bold 14px sans-serif'; p.fillStyle = '#666666';
    const r = this.range, half = r / 2, span = 2 * r, total = 2 * span, track = SLIDER_H - 2 * SLIDER_M;
    const th = 17;
    for (const db of [r, half, 0, -half, -r]) {
      const val = Math.trunc(2 * db), text = fmtG(db);
      const y = FREQ_LBL_H + SLIDER_M + Math.trunc((total - (val + span)) / total * track);
      const tw = p.measureText(text).width;
      p.fillText(text, this.alignRight ? w - tw - 2 : 2, y + Math.trunc(th / 2) - 2);
    }
  }
}

export class CustomEq {
  constructor(asm) {
    const A = this.A = asm, h = asm.h, t = k => asm.t('ui', k);
    this.bandValues = new Array(10).fill(20);
    this.range = null;
    this.scales = [new Scale(asm, true), new Scale(asm, false)];
    this.sliders = EQ_BANDS.map((lbl, i) => new EqSlider(asm, i, lbl, (idx, raw) => this.onSliderChanged(idx, raw)));
    this.status = h('span', { class: 'ceq-status' });
    this.el = h('div', { class: 'eq-card ceq-card' },
      h('div', { class: 'ceq-title' }, t('custom_eq')),
      h('div', { class: 'ceq-sliders' }, this.scales[0].canvas, this.sliders.map(s => s.el), this.scales[1].canvas),
      h('div', { class: 'ceq-presets' },
        h('button', { class: 'ceq-save', onclick: () => this.onSave() }, t('save_preset')),
        h('button', { class: 'ceq-load', onclick: () => this.onLoad() }, t('load_preset')),
        h('span', { class: 'eq-stretch' }), this.status));
    this.timer = null;
  }

  // showEvent / hideEvent: GetEqBands now, then every 500 ms.
  startPoll() { this.poll(); this.restartTimer(); }
  stopPoll() { clearInterval(this.timer); this.timer = null; }
  restartTimer() { clearInterval(this.timer); this.timer = setInterval(() => { if (!document.hidden) this.poll(); }, 500); }
  async poll() {
    try {
      const bands = await this.A.dbusJSON('Settings', 'GetEqBands');
      if (Array.isArray(bands)) this.onBands(bands);
    } catch (e) { /* daemon away */ }
  }
  onBands(bands) {
    this.bandValues = [...bands];
    this.sliders.forEach((s, i) => s.setRaw(bands[i]));
  }
  send() {
    // DbusWrapper.send_eq_command: str(list) → "[20, 20, …]".
    this.A.dbus('Settings', 'SendEqCommand', '[' + this.bandValues.join(', ') + ']')
      .catch(e => console.error('Error in send_eq_command:', e));
  }
  onSliderChanged(idx, raw) {
    this.bandValues[idx] = raw;
    const polling = this.timer != null;
    this.stopPoll();
    this.send();
    this.status.textContent = '';
    if (polling) this.restartTimer();
  }
  setRange(r) {
    if (this.range === r) return;
    this.range = r;
    for (const w of [...this.scales, ...this.sliders]) w.setRange(r);
    this.sliders.forEach((s, i) => s.setRaw(this.bandValues[i]));
  }

  async onSave() {
    const A = this.A, t = k => A.t('ui', k);
    const input = A.h('input', { type: 'text', class: 'eq-dlg-input' });
    const body = A.h('div', { class: 'eq-dlg' }, A.h('div', { class: 'eq-dlg-title' }, t('save_preset')),
      A.h('label', { class: 'eq-dlg-label' }, t('preset_name')), input);
    setTimeout(() => input.focus(), 0);
    input.addEventListener('keydown', e => { if (e.key === 'Enter') body.closest('.dialog')?.querySelector('button.accent')?.click(); });
    const ok = await A.dialog(body, [{ label: 'Cancel', value: false }, { label: 'OK', value: true, accent: true }]);
    const name = input.value.trim();
    if (!ok || !name) return;
    await A.api('equalizer.custom.save', { name, bands: [...this.bandValues] });
    this.status.textContent = `Saved: ${name}`;
  }

  async onLoad() {
    const A = this.A, h = A.h, t = k => A.t('ui', k);
    const presets = await A.api('equalizer.custom.list');
    if (!presets.length) { this.status.textContent = t('no_preset_saved'); return; }
    let current = null;
    const list = h('div', { class: 'eq-list' });
    const back = h('div', { class: 'dialog-backdrop' });
    const close = sel => {
      back.remove();
      if (sel) {
        this.onBands(sel.bands);
        this.send();
        this.status.textContent = t('preset_loaded');
      }
    };
    const render = () => {
      list.replaceChildren(...presets.map(p => {
        const it = h('div', { class: 'eq-list-item' + (p === current ? ' selected' : '') }, p.name);
        it.addEventListener('click', () => { current = p; render(); });
        it.addEventListener('dblclick', () => { current = p; close(current); });
        return it;
      }));
    };
    render();
    const del = h('button', { onclick: async () => {
      if (!current) return;
      await A.api('equalizer.custom.delete', { name: current.name });
      presets.splice(presets.indexOf(current), 1);
      current = null; render();
    } }, t('delete'));
    back.append(h('div', { class: 'dialog eq-dlg ceq-load-dlg' },
      h('div', { class: 'eq-dlg-title' }, t('load_preset')), list, del,
      h('div', { class: 'buttons' },
        h('button', { onclick: () => close(null) }, 'Cancel'),
        h('button', { class: 'accent', onclick: () => close(current) }, 'OK'))));
    back.addEventListener('click', e => { if (e.target === back) close(null); });
    document.body.append(back);
  }
}

export const _test = { FREQ_LBL_H, VAL_LBL_H };
