// gui/fader_slider.py: a QSlider whose handle is a mixing-desk fader cap.
// Vertical (channel volumes) or horizontal (Stream, ChatMix). 0..100.
//
// opts: {orientation: 'v'|'h', value, onInput(v), readOnly, centreTick,
//        kind: 'volume' | 'stream' | 'chatmix'}
// The element exposes .value (get/set without firing), .down (dragging),
// .setEnabled(b), .setAccent(css colour), .setTrack(css background).

export function fader(opts) {
  const vertical = opts.orientation !== 'h';
  const el = document.createElement('div');
  el.className = 'fader ' + (vertical ? 'v' : 'h') + ' ' + (opts.kind || 'volume');
  el.tabIndex = opts.readOnly ? -1 : 0;
  const groove = document.createElement('div'); groove.className = 'groove';
  const fill = document.createElement('div'); fill.className = 'fill';
  const tick = document.createElement('div'); tick.className = 'tick';
  const cap = document.createElement('div'); cap.className = 'cap';
  groove.append(fill);
  el.append(groove);
  if (opts.centreTick) el.append(tick);
  el.append(cap);

  let value = Math.round(opts.value ?? 0), enabled = true;
  el.down = false;

  function render() {
    const f = value / 100;
    if (vertical) {
      // QSlider: the cap's travel is the height minus the cap.
      cap.style.top = `calc((100% - 24px) * ${1 - f})`;
      fill.style.height = `calc(12px + (100% - 24px) * ${f})`;
    } else {
      cap.style.left = `calc((100% - 26px) * ${f})`;
      fill.style.width = `calc(13px + (100% - 26px) * ${f})`;
    }
  }

  function set(v, fire) {
    v = Math.max(0, Math.min(100, Math.round(v)));
    if (v === value) return;
    value = v;
    render();
    if (fire && opts.onInput) opts.onInput(v);
  }

  function fromPointer(ev) {
    const r = el.getBoundingClientRect();
    if (vertical) {
      const span = r.height - 24;
      return span <= 0 ? value : (1 - (ev.clientY - r.top - 12) / span) * 100;
    }
    const span = r.width - 26;
    return span <= 0 ? value : ((ev.clientX - r.left - 13) / span) * 100;
  }

  if (!opts.readOnly) {
    let grab = null; // offset between the pointer and the cap centre, in value units
    el.addEventListener('pointerdown', ev => {
      if (!enabled || ev.button !== 0) return;
      el.focus();
      const cr = cap.getBoundingClientRect();
      const onCap = ev.clientX >= cr.left && ev.clientX <= cr.right && ev.clientY >= cr.top && ev.clientY <= cr.bottom;
      el.setPointerCapture(ev.pointerId);
      el.down = true;
      if (onCap) {
        grab = fromPointer(ev) - value;
      } else {
        // Qt's default: a click on the groove jumps there (absolute set
        // under the style used by ASM's sliders).
        grab = 0;
        set(fromPointer(ev), true);
      }
      ev.preventDefault();
    });
    el.addEventListener('pointermove', ev => {
      if (!el.down) return;
      set(fromPointer(ev) - grab, true);
    });
    const end = ev => {
      if (!el.down) return;
      el.down = false;
      try { el.releasePointerCapture(ev.pointerId); } catch { /* gone */ }
    };
    el.addEventListener('pointerup', end);
    el.addEventListener('pointercancel', end);
    el.addEventListener('wheel', ev => {
      if (!enabled) return;
      ev.preventDefault();
      // QSlider: one notch = wheelScrollLines (3) × singleStep (1).
      set(value + (ev.deltaY < 0 ? 3 : -3), true);
    }, { passive: false });
    el.addEventListener('keydown', ev => {
      if (!enabled) return;
      const k = ev.key;
      let d = 0;
      if (k === 'ArrowUp' || k === 'ArrowRight') d = 1;
      else if (k === 'ArrowDown' || k === 'ArrowLeft') d = -1;
      else if (k === 'PageUp') d = 10;
      else if (k === 'PageDown') d = -10;
      else if (k === 'Home') { set(0, true); ev.preventDefault(); return; }
      else if (k === 'End') { set(100, true); ev.preventDefault(); return; }
      if (d) { set(value + d, true); ev.preventDefault(); }
    });
  }

  Object.defineProperty(el, 'value', { get: () => value, set: v => set(v, false) });
  el.setEnabled = b => { enabled = !!b; el.classList.toggle('disabled', !enabled); };
  el.setAccent = c => el.style.setProperty('--accent', c);
  el.setTrack = css => groove.style.background = css;
  render();
  return el;
}
