// The DualSense's card: a slider for its speaker and one for its vibrations,
// or a single one under a card profile without the four channels. Nothing can
// be dropped on it, and its applications cannot be moved: a game picks the
// controller itself.
//
// cb: {send(key, call, args), appIcon(name, hint, size), changed()}

import { fader } from './fader.js';

const LABELS = { speaker: 'gamepad_speaker', haptics: 'gamepad_haptics' };
const ACCENT = '#5B9BFF';

export function gamepadCard(asm, cb) {
  const { h, t, api } = asm;
  const mask = { webkitMaskImage: 'url(img/gamepad_icon.svg)', maskImage: 'url(img/gamepad_icon.svg)' };
  const name = h('span', { class: 'card-name' }, 'DualSense');
  const cols = h('div', { class: 'card-sliders pad-cols' });
  const apps = h('div', { class: 'card-apps' });
  const el = h('div', { class: 'audio-card pad-card', hidden: true, style: `--accent: ${ACCENT}` },
    h('div', { class: 'card-top' }, h('div', { class: 'card-header' }, h('div', { class: 'card-icon', style: mask }), name), cols),
    apps);
  let parts = {}, partsSig = null, appsSig = null;
  // A poll asked before a change is done still has the old state.
  let changes = 0;

  function column(part) {
    const label = LABELS[part];
    let muted = false, moved = -Infinity;
    const pct = h('div', { class: 'pad-pct' }, '—');
    const slider = fader({ orientation: 'v', value: 0, onInput: v => {
      changes++;
      moved = performance.now();
      pct.textContent = `${v}%`;
      cb.send('pad-' + part, 'home.gamepad_set', { part, volume: v });
    } });
    slider.setAccent(ACCENT);
    const mute = h('button', { class: 'stream-mute card-mute' }, h('span', { class: 'glyph' }));
    const setMuted = m => {
      muted = m;
      mute.classList.toggle('checked', m);
      mute.setAttribute('aria-pressed', String(m));
      mute.title = t('ui', m ? 'gamepad_unmute_tooltip' : 'gamepad_mute_tooltip');
      mute.setAttribute('aria-label', (label ? t('ui', label) + ' – ' : '') + mute.title);
      pct.classList.toggle('muted', m);
    };
    mute.addEventListener('click', async () => {
      changes++;
      setMuted(!muted);
      try { await api('home.gamepad_set', { part, muted }); } catch (e) { console.warn('home.gamepad_set', e); }
      changes++;
      cb.changed();
    });
    const col = h('div', { class: 'pad-col', title: label ? t('ui', label + '_tooltip') : '' },
      label && h('div', { class: 'pad-label elide' }, t('ui', label)), pct, slider, mute);
    return { col, set(p) {
      // Just let go of: the sink may still be on its way there.
      if (slider.down || performance.now() - moved < 700) return;
      slider.value = p.volume;
      pct.textContent = `${p.volume}%`;
      setMuted(p.muted);
    } };
  }

  return {
    el,
    changes: () => changes,
    // view: null without a controller; seen: changes() when it was asked for
    update(view, seen) {
      el.hidden = !view;
      if (!view) return;
      name.title = view.name || 'DualSense';
      const sig = view.parts.map(p => p.part).join();
      if (sig !== partsSig) {
        partsSig = sig;
        parts = Object.fromEntries(view.parts.map(p => [p.part, column(p.part)]));
        cols.replaceChildren(...Object.values(parts).map(p => p.col));
        seen = changes;
      }
      if (seen === changes) for (const p of view.parts) parts[p.part].set(p);
      const appSig = JSON.stringify(view.apps.map(r => [r.name, r.hint]));
      if (appSig === appsSig) return;
      appsSig = appSig;
      apps.replaceChildren(...view.apps.map(r =>
        h('div', { class: 'app-tag', title: r.name, style: `--tag: ${ACCENT}` }, cb.appIcon(r.name, r.hint, 22))));
    },
  };
}
