// gui/eq_curve_widget.py: the interactive parametric EQ curve of a Sonar
// channel tab. Click a dot to select, click the empty canvas to add a band,
// drag to move (freq horizontally, gain vertically), double-click or
// Del/Backspace to delete, wheel on the selected band to change its Q.

export const FILTER_TYPES = ['peakingEQ', 'lowPass', 'highPass', 'lowShelving', 'highShelving',
  'bandPassPeak0dB', 'bandPassPeakQ', 'notchFilter', 'allPass', 'byPass'];
export const FILTER_LABELS = {
  peakingEQ: 'Peaking EQ', lowPass: 'Low Pass', highPass: 'High Pass',
  lowShelving: 'Low Shelf', highShelving: 'High Shelf', bandPassPeak0dB: 'Band Pass',
  bandPassPeakQ: 'Band Pass (peak = Q)', notchFilter: 'Notch', allPass: 'All Pass', byPass: 'Bypass',
};
export const BAND_COLORS = ['#FF6B6B', '#FF9F43', '#FECA57', '#48DBFB', '#1DD1A1',
  '#C56BFF', '#FF78C4', '#54A0FF', '#FF6348', '#01CBC6'];

const SR = 48000.0;
const F_MIN = 20.0, F_MAX = 20000.0;
const G_MIN = -12.0, G_MAX = 12.0;
const N_POINTS = 512;
export const FREQ_POINTS = Array.from({ length: N_POINTS },
  (_, i) => F_MIN * (F_MAX / F_MIN) ** (i / (N_POINTS - 1)));

// EqBand(freq=1000.0, gain=0.0, q=0.707, type="peakingEQ", enabled=True)
export const band = (o = {}) => ({ freq: 1000.0, gain: 0.0, q: 0.707, type: 'peakingEQ', enabled: true, ...o });
const copyBand = b => ({ freq: b.freq, gain: b.gain, q: b.q, type: b.type, enabled: b.enabled });
export const bandsEqual = (a, b) => a.length === b.length && a.every((x, i) =>
  x.freq === b[i].freq && x.gain === b[i].gain && x.q === b[i].q && x.type === b[i].type && x.enabled === b[i].enabled);

// _biquad_response: amplitude response (dB) of one RBJ biquad at each freq.
export function biquadResponse(b, freqs) {
  const f0 = b.freq, gainDb = b.gain, Q = b.q;
  const A = 10 ** (gainDb / 40.0);
  const w0 = 2 * Math.PI * f0 / SR;
  const cosw = Math.cos(w0), sinw = Math.sin(w0);
  const alpha = sinw / (2 * Q);
  let b0, b1, b2, a0, a1, a2;
  switch (b.type) {
    case 'peakingEQ':
      b0 = 1 + alpha * A; b1 = -2 * cosw; b2 = 1 - alpha * A;
      a0 = 1 + alpha / A; a1 = -2 * cosw; a2 = 1 - alpha / A; break;
    case 'lowPass':
      b0 = (1 - cosw) / 2; b1 = 1 - cosw; b2 = (1 - cosw) / 2;
      a0 = 1 + alpha; a1 = -2 * cosw; a2 = 1 - alpha; break;
    case 'highPass':
      b0 = (1 + cosw) / 2; b1 = -(1 + cosw); b2 = (1 + cosw) / 2;
      a0 = 1 + alpha; a1 = -2 * cosw; a2 = 1 - alpha; break;
    case 'lowShelving': {
      const sA = Math.sqrt(A);
      b0 = A * ((A + 1) - (A - 1) * cosw + 2 * sA * alpha);
      b1 = 2 * A * ((A - 1) - (A + 1) * cosw);
      b2 = A * ((A + 1) - (A - 1) * cosw - 2 * sA * alpha);
      a0 = (A + 1) + (A - 1) * cosw + 2 * sA * alpha;
      a1 = -2 * ((A - 1) + (A + 1) * cosw);
      a2 = (A + 1) + (A - 1) * cosw - 2 * sA * alpha; break;
    }
    case 'highShelving': {
      const sA = Math.sqrt(A);
      b0 = A * ((A + 1) + (A - 1) * cosw + 2 * sA * alpha);
      b1 = -2 * A * ((A - 1) + (A + 1) * cosw);
      b2 = A * ((A + 1) + (A - 1) * cosw - 2 * sA * alpha);
      a0 = (A + 1) - (A - 1) * cosw + 2 * sA * alpha;
      a1 = 2 * ((A - 1) - (A + 1) * cosw);
      a2 = (A + 1) - (A - 1) * cosw - 2 * sA * alpha; break;
    }
    case 'bandPassPeak0dB':
      b0 = alpha; b1 = 0.0; b2 = -alpha;
      a0 = 1 + alpha; a1 = -2 * cosw; a2 = 1 - alpha; break;
    case 'bandPassPeakQ':
      b0 = sinw / 2; b1 = 0.0; b2 = -sinw / 2;
      a0 = 1 + alpha; a1 = -2 * cosw; a2 = 1 - alpha; break;
    case 'notchFilter':
      b0 = 1.0; b1 = -2 * cosw; b2 = 1.0;
      a0 = 1 + alpha; a1 = -2 * cosw; a2 = 1 - alpha; break;
    case 'allPass':
      b0 = 1 - alpha; b1 = -2 * cosw; b2 = 1 + alpha;
      a0 = 1 + alpha; a1 = -2 * cosw; a2 = 1 - alpha; break;
    default:
      return freqs.map(() => 0.0);
  }
  b0 /= a0; b1 /= a0; b2 /= a0; a1 /= a0; a2 /= a0;
  return freqs.map(f => {
    const w = 2 * Math.PI * f / SR;
    // z^-1 = e^{-jw}, z^-2 = e^{-2jw}
    const c1 = Math.cos(w), s1 = Math.sin(w), c2 = Math.cos(2 * w), s2 = Math.sin(2 * w);
    const nr = b0 + b1 * c1 + b2 * c2, ni = -(b1 * s1 + b2 * s2);
    const dr = 1 + a1 * c1 + a2 * c2, di = -(a1 * s1 + a2 * s2);
    const mag = Math.hypot(nr, ni) / Math.hypot(dr, di);
    return 20 * Math.log10(Math.max(mag, 1e-10));
  });
}

// The summed curve of every enabled band.
export function curve(bands) {
  const total = new Array(N_POINTS).fill(0);
  for (const b of bands) {
    if (!b.enabled) continue;
    biquadResponse(b, FREQ_POINTS).forEach((v, i) => { total[i] += v; });
  }
  return total;
}

// Python round(x, nd): round-half-even on the decimal repr, close enough
// for UI coordinates (Number.toFixed rounds the binary value like CPython).
export function pyRound(x, nd) { return Number(x.toFixed(nd)); }

const GRID_FREQS = [20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 20000];
const FREQ_LBL = { 20: '20', 50: '50', 100: '100', 200: '200', 500: '500', 1000: '1k', 2000: '2k', 5000: '5k', 10000: '10k', 20000: '20k' };
const ZONES = [[30, 'SUB BASS'], [80, 'BASS'], [250, 'LOW MIDS'], [800, 'MID RANGE'], [3500, 'UPPER MIDS'], [12000, 'HIGHS']];
const GAIN_LBL = [12, 6, 0, -6, -12];
const DOT_R = 7, HIT_R = 12, ML = 44, MR = 10, MT = 22, MB = 22;

function lightness(hex) {
  const n = parseInt(hex.slice(1), 16);
  const r = n >> 16 & 255, g = n >> 8 & 255, b = n & 255;
  return (Math.max(r, g, b) + Math.min(r, g, b)) / 2;
}

// EqCurveWidget. opts.onChange(bands) is bands_changed.
export class EqCurve {
  constructor(asm, { onChange }) {
    this.A = asm;
    this.onChange = onChange;
    this.bands = [];
    this.extra = [];
    this.selected = null;
    this.drag = null;
    this.enabled = true;
    const h = asm.h;
    this.canvas = h('canvas', { class: 'eqc-canvas', tabindex: '0' });
    this.inspector = new BandInspector(asm, (idx, b) => this.onBandEdited(idx, b));
    this.el = h('div', { class: 'eqc' }, this.canvas, this.inspector.el);
    this.inspector.hide();
    this.bindEvents();
    new ResizeObserver(() => { this.paint(); if (this.selected != null && this.selected < this.bands.length) this.positionInspector(this.selected); }).observe(this.el);
    asm.on('theme-applied', () => this.paint());
  }

  setBands(bands) {
    this.bands = bands.map(copyBand);
    this.selected = null;
    this.inspector.hide();
    this.paint();
  }
  setExtraBands(bands) { this.extra = bands; this.paint(); }
  getBands() { return this.bands.map(copyBand); }
  setEnabled(on) {
    this.enabled = on;
    this.el.classList.toggle('disabled', !on);
    if (!on) { this.drag = null; }
  }
  emit() { this.onChange?.(this.getBands()); }

  rect() {
    const w = this.canvas.clientWidth, hgt = this.canvas.clientHeight;
    return { left: ML, top: MT, width: w - ML - MR, height: hgt - MT - MB, w, h: hgt };
  }
  fx(r, f) { return r.left + Math.log(Math.max(f, F_MIN) / F_MIN) / Math.log(F_MAX / F_MIN) * r.width; }
  gy(r, g) { return r.top + (G_MAX - g) / (G_MAX - G_MIN) * r.height; }
  xf(r, x) { const t = Math.max(0, Math.min(1, (x - r.left) / r.width)); return F_MIN * (F_MAX / F_MIN) ** t; }
  yg(r, y) { const t = Math.max(0, Math.min(1, (y - r.top) / r.height)); return G_MAX - t * (G_MAX - G_MIN); }

  hit(x, y) {
    const r = this.rect();
    let best = null, bd = HIT_R;
    this.bands.forEach((b, i) => {
      const d = Math.hypot(x - this.fx(r, b.freq), y - this.gy(r, b.gain));
      if (d < bd) { bd = d; best = i; }
    });
    return best;
  }

  paint() {
    const cv = this.canvas, A = this.A;
    const dpr = window.devicePixelRatio || 1;
    const w = cv.clientWidth, hgt = cv.clientHeight;
    if (!w || !hgt) return;
    cv.width = Math.round(w * dpr); cv.height = Math.round(hgt * dpr);
    const p = cv.getContext('2d');
    p.setTransform(dpr, 0, 0, dpr, 0, 0);
    const r = this.rect();
    p.fillStyle = A.c('BG_CARD'); p.fillRect(0, 0, w, hgt);
    const border = A.c('BORDER'), text2 = A.c('TEXT_SECONDARY'), accent = A.c('ACCENT');
    p.font = '10px sans-serif';
    p.textBaseline = 'alphabetic';
    p.fillStyle = border;
    for (const [f, lbl] of ZONES) {
      const x = this.fx(r, f);
      if (x >= r.left && x <= r.left + r.width) p.fillText(lbl, Math.trunc(x) + 3, Math.trunc(r.top) + 12);
    }
    for (const f of GRID_FREQS) {
      const x = this.fx(r, f);
      p.strokeStyle = border; p.lineWidth = 1;
      p.beginPath(); p.moveTo(x, r.top); p.lineTo(x, r.top + r.height); p.stroke();
      const lbl = FREQ_LBL[f];
      p.fillStyle = text2;
      p.fillText(lbl, Math.trunc(x - p.measureText(lbl).width / 2), hgt - 4);
    }
    for (const g of GAIN_LBL) {
      const y = this.gy(r, g), zero = g === 0;
      p.strokeStyle = zero ? accent : border; p.lineWidth = zero ? 1.5 : 1;
      p.beginPath(); p.moveTo(r.left, y); p.lineTo(r.left + r.width, y); p.stroke();
      const lbl = g > 0 ? `+${g}` : String(g);
      p.fillStyle = text2;
      p.fillText(lbl, Math.trunc(ML - p.measureText(lbl).width - 4), Math.trunc(y + 12 / 3));
    }
    const gains = curve([...this.bands, ...this.extra]);
    p.strokeStyle = accent; p.lineWidth = 2;
    p.beginPath();
    FREQ_POINTS.forEach((f, i) => {
      const x = this.fx(r, f), y = this.gy(r, Math.max(G_MIN, Math.min(G_MAX, gains[i])));
      if (i === 0) p.moveTo(x, y); else p.lineTo(x, y);
    });
    p.stroke();
    p.font = 'bold 9px sans-serif';
    this.bands.forEach((b, i) => {
      const col = BAND_COLORS[i % BAND_COLORS.length];
      const bx = this.fx(r, Math.max(F_MIN, Math.min(F_MAX, b.freq)));
      const by = this.gy(r, Math.max(G_MIN, Math.min(G_MAX, b.gain)));
      const alpha = b.enabled ? 1 : 0.35;
      if (i === this.selected) {
        p.strokeStyle = '#FFFFFF'; p.lineWidth = 2;
        p.beginPath(); p.arc(bx, by, DOT_R + 4, 0, 2 * Math.PI); p.stroke();
      }
      p.globalAlpha = alpha;
      p.fillStyle = col;
      p.beginPath(); p.arc(bx, by, DOT_R, 0, 2 * Math.PI); p.fill();
      p.globalAlpha = 1;
      p.fillStyle = lightness(col) > 128 ? '#000000' : '#FFFFFF';
      const lbl = String(i + 1);
      p.fillText(lbl, Math.trunc(bx - p.measureText(lbl).width / 2), Math.trunc(by + 11 / 3 - 1));
    });
  }

  pos(ev) { const b = this.canvas.getBoundingClientRect(); return [ev.clientX - b.left, ev.clientY - b.top]; }

  bindEvents() {
    const cv = this.canvas;
    cv.addEventListener('pointerdown', ev => {
      if (!this.enabled || ev.button !== 0) return;
      cv.focus();
      const [x, y] = this.pos(ev);
      const hit = this.hit(x, y);
      if (hit != null) {
        this.selected = hit; this.drag = hit;
      } else {
        const r = this.rect();
        if (x >= r.left && x <= r.left + r.width && y >= r.top && y <= r.top + r.height) {
          this.bands.push(band({ freq: pyRound(this.xf(r, x), 1), gain: pyRound(this.yg(r, y), 1) }));
          this.selected = this.bands.length - 1;
          this.drag = this.selected;
          this.emit();
        } else {
          this.selected = null; this.inspector.hide(); this.paint();
          return;
        }
      }
      cv.setPointerCapture(ev.pointerId);
      this.showInspector(this.selected);
      this.paint();
    });
    cv.addEventListener('pointermove', ev => {
      if (this.drag == null) return;
      const [x, y] = this.pos(ev);
      const r = this.rect(), b = this.bands[this.drag];
      b.freq = pyRound(Math.max(F_MIN, Math.min(F_MAX, this.xf(r, x))), 1);
      b.gain = pyRound(Math.max(G_MIN, Math.min(G_MAX, this.yg(r, y))), 2);
      this.updateInspector(this.drag);
      this.paint();
    });
    const release = () => {
      if (this.drag != null) this.emit();
      this.drag = null;
    };
    cv.addEventListener('pointerup', release);
    cv.addEventListener('pointercancel', release);
    cv.addEventListener('dblclick', ev => {
      if (!this.enabled) return;
      const [x, y] = this.pos(ev);
      const hit = this.hit(x, y);
      if (hit != null) this.deleteBand(hit);
    });
    cv.addEventListener('keydown', ev => {
      if (!this.enabled) return;
      if ((ev.key === 'Delete' || ev.key === 'Backspace') && this.selected != null) {
        this.deleteBand(this.selected);
        ev.preventDefault();
      }
    });
    cv.addEventListener('wheel', ev => {
      if (!this.enabled || this.selected == null || this.selected >= this.bands.length) return;
      ev.preventDefault();
      const b = this.bands[this.selected];
      // angleDelta().y() / 120: one wheel notch is ±1 (100 px, or 3 lines).
      const delta = ev.deltaMode === 1 ? -ev.deltaY / 3 : -ev.deltaY / 100;
      b.q = pyRound(Math.max(0.1, Math.min(10.0, b.q + delta * 0.1)), 3);
      this.updateInspector(this.selected);
      this.emit();
      this.paint();
    }, { passive: false });
  }

  deleteBand(idx) {
    if (idx == null || idx < 0 || idx >= this.bands.length) return;
    this.bands.splice(idx, 1);
    this.selected = null; this.drag = null;
    this.inspector.hide();
    this.emit();
    this.paint();
  }

  showInspector(idx) {
    this.inspector.setBand(this.bands[idx], idx);
    this.inspector.show();
    this.positionInspector(idx);
  }
  updateInspector(idx) {
    if (this.inspector.visible) { this.inspector.setBand(this.bands[idx], idx); this.positionInspector(idx); }
  }
  positionInspector(idx) {
    const r = this.rect(), b = this.bands[idx];
    const bx = Math.trunc(this.fx(r, b.freq)), by = Math.trunc(this.gy(r, b.gain));
    const iw = this.inspector.el.offsetWidth, ih = this.inspector.el.offsetHeight;
    let x = bx + DOT_R + 10;
    if (x + iw > r.w - 4) x = bx - DOT_R - 10 - iw;
    const y = Math.max(4, Math.min(by - Math.trunc(ih / 2), r.h - ih - 4));
    this.inspector.el.style.left = x + 'px';
    this.inspector.el.style.top = y + 'px';
  }
  onBandEdited(idx, b) {
    if (idx >= 0 && idx < this.bands.length) {
      this.bands[idx] = b;
      this.emit();
      this.paint();
    }
  }
}

// _BandInspector: status, filter type and the three numeric fields.
const fmt = (v, d) => v.toFixed(d);
class BandInspector {
  constructor(asm, onEdit) {
    const h = asm.h;
    this.onEdit = onEdit;
    this.idx = null; this.band = null; this.updating = false; this.visible = false;
    this.status = h('span', { class: 'eqc-status' }, '● Enabled');
    this.type = h('select', { class: 'eqc-type' }, FILTER_TYPES.map(t => h('option', { value: t }, FILTER_LABELS[t])));
    this.type.addEventListener('change', () => {
      if (this.updating || !this.band) return;
      this.band.type = this.type.value;
      this.fire();
    });
    const field = (label, unit, digits, lo, hi, key) => {
      const edit = h('input', { type: 'text', class: 'eqc-field' });
      const commit = () => {
        if (this.updating || !this.band) return;
        const v = Number(edit.value.trim());
        if (edit.value.trim() === '' || !Number.isFinite(v)) { edit.value = fmt(this.band[key], digits); return; }
        const c = Math.max(lo, Math.min(hi, v));
        this.band[key] = c;
        edit.value = fmt(c, digits);
        this.fire();
      };
      edit.addEventListener('keydown', e => { if (e.key === 'Enter') { commit(); edit.blur(); } });
      edit.addEventListener('blur', commit);
      const w = h('div', { class: 'eqc-fieldbox' }, edit, h('div', { class: 'eqc-caption' }, unit ? `${label} (${unit})` : label));
      return [edit, w];
    };
    let gw, fw, qw;
    [this.gain, gw] = field('Gain', 'dB', 1, G_MIN, G_MAX, 'gain');
    [this.freq, fw] = field('Freq', 'Hz', 1, F_MIN, F_MAX, 'freq');
    [this.q, qw] = field('Q', '', 3, 0.1, 10.0, 'q');
    this.el = h('div', { class: 'eqc-inspector' },
      h('div', { class: 'eqc-head' }, this.status, this.type),
      h('div', { class: 'eqc-fields' }, gw, fw, qw));
    this.el.addEventListener('pointerdown', e => e.stopPropagation());
  }
  fire() {
    if (!this.updating && this.idx != null && this.band) this.onEdit(this.idx, copyBand(this.band));
  }
  setBand(b, idx) {
    this.idx = idx;
    this.band = copyBand(b);
    this.updating = true;
    this.status.textContent = b.enabled ? '● Enabled' : '○ Disabled';
    this.status.style.color = BAND_COLORS[idx % BAND_COLORS.length];
    if (document.activeElement !== this.gain) this.gain.value = fmt(b.gain, 1);
    if (document.activeElement !== this.freq) this.freq.value = fmt(b.freq, 1);
    if (document.activeElement !== this.q) this.q.value = fmt(b.q, 3);
    this.type.value = FILTER_TYPES.includes(b.type) ? b.type : FILTER_TYPES[0];
    this.updating = false;
  }
  show() { this.visible = true; this.el.hidden = false; }
  hide() { this.visible = false; this.el.hidden = true; }
}
