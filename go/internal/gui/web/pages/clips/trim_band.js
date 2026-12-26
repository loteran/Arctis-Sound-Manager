// trim_band.TrimBand: a clip as one band — dimmed ends, a lit selection,
// draggable in/out lines, a playhead, and a ruler. Drawn on a canvas.

import { mmss } from './util.js';

export const DEFAULT_TAIL_S = 10.0;
export const LENGTH_PRESETS_S = [5.0, 10.0, 15.0, 30.0];
const EDGE_PAD = 8, HANDLE_GRAB_PX = 9, DRAG_SLOP_PX = 3;
const MIN_SPAN_S = 0.2, HEIGHT = 82, RULER_H = 16;

export function defaultRange(d, tail = DEFAULT_TAIL_S) {
  if (d <= 0) return [0, 0];
  if (d <= tail) return [0, d];
  return [d - tail, d];
}
export function tickStepS(d, w) {
  if (d <= 0 || w <= 0) return 1;
  const wanted = d * 58 / w;
  for (const s of [1, 2, 5, 10, 15, 30, 60, 120, 300, 600]) if (s >= wanted) return s;
  return 900;
}
export function sToX(s, d, w) {
  const track = Math.max(1, w - 2 * EDGE_PAD);
  if (d <= 0) return EDGE_PAD;
  return EDGE_PAD + Math.min(1, Math.max(0, s / d)) * track;
}
export function xToS(x, d, w) {
  const track = Math.max(1, w - 2 * EDGE_PAD);
  return Math.min(1, Math.max(0, (x - EDGE_PAD) / track)) * Math.max(0, d);
}

export class TrimBand {
  constructor(duration, { onRange, onScrub }) {
    this.onRange = onRange; this.onScrub = onScrub;
    this.duration = Math.max(0, duration);
    [this.start, this.end] = defaultRange(this.duration);
    this.position = this.start;
    this.grab = null; this.moved = false; this.pressX = 0; this.pressStart = 0;
    this.canvas = document.createElement('canvas');
    this.canvas.className = 'clips-band';
    this.canvas.tabIndex = 0;
    this.canvas.style.height = HEIGHT + 'px';
    this.canvas.addEventListener('pointerdown', e => this.press(e));
    this.canvas.addEventListener('pointermove', e => this.move(e));
    this.canvas.addEventListener('pointerup', e => this.release(e));
    this.canvas.addEventListener('keydown', e => this.key(e));
    new ResizeObserver(() => this.paint()).observe(this.canvas);
  }
  get span() { return Math.max(0, this.end - this.start); }
  width() { return this.canvas.clientWidth; }
  x(s) { return sToX(s, this.duration, this.width()); }
  s(x) { return xToS(x, this.duration, this.width()); }

  setDuration(d, keepRange = false) {
    this.duration = Math.max(0, d);
    if (keepRange) {
      this.end = Math.min(this.end, this.duration);
      this.start = Math.min(this.start, Math.max(0, this.end - MIN_SPAN_S));
    } else {
      [this.start, this.end] = defaultRange(this.duration);
      this.position = this.start;
    }
    this.paint();
    this.onRange(this.start, this.end);
  }
  clamped(s, e) {
    const end = Math.min(Math.max(MIN_SPAN_S, e), this.duration || e);
    const start = Math.min(Math.max(0, s), Math.max(0, end - MIN_SPAN_S));
    return [start, end];
  }
  setRange(s, e) {
    const [start, end] = this.clamped(s, e);
    if (start === this.start && end === this.end) return;
    this.start = start; this.end = end;
    this.paint();
    this.onRange(start, end);
  }
  selectLast(sec) { this.setRange(Math.max(0, this.duration - sec), this.duration); }
  selectAll() { this.setRange(0, this.duration); }
  setPosition(sec) {
    const p = Math.min(Math.max(0, sec), this.duration);
    if (Math.abs(p - this.position) < 0.01) return;
    this.position = p;
    this.paint();
  }
  hit(x) {
    if (Math.abs(x - this.x(this.start)) <= HANDLE_GRAB_PX) return 'start';
    if (Math.abs(x - this.x(this.end)) <= HANDLE_GRAB_PX) return 'end';
    if (Math.abs(x - this.x(this.position)) <= HANDLE_GRAB_PX) return 'playhead';
    if (this.x(this.start) < x && x < this.x(this.end)) return 'range';
    return 'outside';
  }
  scrubTo(x) { this.onScrub(this.s(x)); this.setPosition(this.s(x)); }
  press(e) {
    if (e.button !== 0 || this.duration <= 0) return;
    this.canvas.setPointerCapture(e.pointerId);
    const x = e.offsetX, target = this.hit(x);
    this.pressX = x; this.pressStart = this.start; this.moved = false;
    if (target === 'outside') { this.grab = 'playhead'; this.scrubTo(x); return; }
    this.grab = target;
    if (target === 'range') this.canvas.style.cursor = 'grabbing';
    if (target === 'playhead') this.scrubTo(x);
  }
  move(e) {
    const x = e.offsetX;
    if (this.grab == null) {
      const t = this.hit(x);
      this.canvas.style.cursor = ['start', 'end', 'playhead'].includes(t) ? 'ew-resize' : t === 'range' ? 'grab' : 'pointer';
      return;
    }
    if (!this.moved && Math.abs(x - this.pressX) < DRAG_SLOP_PX) return;
    this.moved = true;
    if (this.grab === 'playhead') this.scrubTo(x);
    else if (this.grab === 'start') this.setRange(this.s(x), this.end);
    else if (this.grab === 'end') this.setRange(this.start, this.s(x));
    else {
      const span = this.span;
      let start = this.pressStart + (this.s(x) - this.s(this.pressX));
      start = Math.min(Math.max(0, start), Math.max(0, this.duration - span));
      this.setRange(start, start + span);
    }
  }
  release(e) {
    if (this.grab === 'range') this.canvas.style.cursor = 'grab';
    if (this.grab === 'range' && !this.moved) this.scrubTo(e.offsetX);
    this.grab = null; this.moved = false;
  }
  key(e) {
    const step = e.shiftKey ? 1.0 : 0.1;
    if (e.key === 'ArrowLeft') this.setRange(this.start - step, this.end);
    else if (e.key === 'ArrowRight') this.setRange(this.start + step, this.end);
    else if (e.key === '[') this.setRange(this.start, this.end - step);
    else if (e.key === ']') this.setRange(this.start, this.end + step);
    else return;
    e.preventDefault();
  }

  paint() {
    const c = this.canvas, w = c.clientWidth, H = HEIGHT, dpr = devicePixelRatio || 1;
    if (!w) return;
    c.width = w * dpr; c.height = H * dpr;
    const g = c.getContext('2d');
    g.scale(dpr, dpr);
    const css = k => getComputedStyle(document.documentElement).getPropertyValue('--' + k).trim();
    const accent = css('ACCENT') || '#ff5a1f', dim = css('TEXT_SECONDARY') || '#888', border = css('BORDER') || '#444';
    const bandTop = 4, bandH = H - RULER_H - 8;
    const x0 = EDGE_PAD, x1 = w - EDGE_PAD;
    g.fillStyle = css('BG_BUTTON') || '#333';
    g.beginPath(); g.roundRect(x0, bandTop, x1 - x0, bandH, 6); g.fill();
    // The kept span, lit.
    const ks = this.x(this.start), ke = this.x(this.end);
    g.save(); g.globalAlpha = 0.35; g.fillStyle = accent; g.fillRect(ks, bandTop, ke - ks, bandH); g.restore();
    g.strokeStyle = accent; g.lineWidth = 2; g.strokeRect(ks, bandTop + 1, ke - ks, bandH - 2);
    // In/out markers with grips.
    for (const [x, lead] of [[ks, true], [ke, false]]) {
      g.fillStyle = accent; g.fillRect(x - 2, bandTop - 2, 4, bandH + 4);
      g.beginPath();
      if (lead) { g.moveTo(x, bandTop - 2); g.lineTo(x + 7, bandTop - 2); g.lineTo(x, bandTop + 6); }
      else { g.moveTo(x, bandTop - 2); g.lineTo(x - 7, bandTop - 2); g.lineTo(x, bandTop + 6); }
      g.fill();
    }
    // Span read-out inside the selection when it fits.
    const label = `${this.span.toFixed(1)}s`;
    g.font = '9pt sans-serif'; g.fillStyle = css('TEXT_PRIMARY') || '#fff'; g.textAlign = 'center'; g.textBaseline = 'middle';
    if (g.measureText(label).width + 12 < ke - ks) g.fillText(label, (ks + ke) / 2, bandTop + bandH / 2);
    // Playhead.
    const px = this.x(this.position);
    g.fillStyle = '#ffffff'; g.fillRect(px - 1, bandTop - 3, 2, bandH + 6);
    // Ruler.
    const step = tickStepS(this.duration, x1 - x0);
    g.strokeStyle = border; g.fillStyle = dim; g.lineWidth = 1; g.font = '8pt sans-serif'; g.textBaseline = 'top';
    for (let t = 0; t <= this.duration + 1e-6 && this.duration > 0; t += step) {
      const x = this.x(t);
      g.beginPath(); g.moveTo(x, bandTop + bandH + 1); g.lineTo(x, bandTop + bandH + 5); g.stroke();
      // The first and last labels sit inside the band's ends, not half past them.
      g.textAlign = t === 0 ? 'left' : x + g.measureText(mmss(t)).width / 2 > this.width() ? 'right' : 'center';
      g.fillText(mmss(t), x, bandTop + bandH + 5);
    }
  }
}
