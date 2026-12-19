// headset_cards.StatusTiles: one tile per live status value, the ChatMix
// dial as a read-only bar (drawn in the device card), laid out by the
// headset.tiles call.

import { icon } from './button_map.js';

const TILE_ICON_SIZE = 18;

// _tile_caption: a short caption where one exists, else the status label.
function caption(asm, key) {
  const k = `headset_tile_${key}`;
  const short = asm.t('ui', k);
  return short !== k ? short : asm.t('status', key);
}

// The ChatMix bar (_ChatMixRow): Game / bar / Chat, the bar a static
// two-colour track with a centre tick and a fader cap at the dial position.
export class ChatMixRow {
  constructor(asm) {
    const { h, t } = asm;
    this.cap = h('div', { class: 'hs-fader-cap' });
    this.bar = h('div', { class: 'hs-chatmix-bar' }, h('div', { class: 'hs-chatmix-track' }), h('div', { class: 'hs-chatmix-tick' }), this.cap);
    this.el = h('div', { class: 'hs-chatmix' },
      h('span', { class: 'hs-chatmix-title' }, t('ui', 'headset_tile_chatmix')),
      h('span', { class: 'hs-chatmix-side' }, t('ui', 'game')),
      this.bar,
      h('span', { class: 'hs-chatmix-side' }, t('ui', 'chat')));
    this.el.hidden = true;
    this.setPosition(0);
  }

  setPosition(pos) { this.cap.style.setProperty('--pos', pos / 100); }
}

export class StatusTiles {
  constructor(asm) {
    this.asm = asm;
    this.grid = asm.h('div', { class: 'hs-tiles' });
    this.el = asm.h('div', { class: 'hs-tiles-box' }, this.grid);
    this.chatmix = new ChatMixRow(asm);
    this.tiles = [];
    this.last = undefined;
    this.seq = 0;
  }

  // update_status: the layout comes from headset.tiles; returns the status
  // key names the settings cards use (set_available_status_keys).
  async updateStatus(status) {
    const key = JSON.stringify(status);
    if (key === this.last) return null;
    this.last = key;
    const seq = ++this.seq;
    let r;
    try { r = await this.asm.api('headset.tiles', { status }); } catch (e) { console.error(e); return null; }
    if (seq !== this.seq) return null;
    this.apply(r.tiles);
    return r.keys;
  }

  // layout.columns per row while each tile still fits its caption; narrower
  // than that the tiles wrap, shared out evenly over the rows (3 + 3, not 5 + 1).
  fitColumns() {
    const n = this.columns || 1, avail = this.grid.clientWidth, MIN = 130, GAP = 8;
    let per = n;
    if (avail > 0) while (per > 1 && (avail - (per - 1) * GAP) / per < MIN) per--;
    per = Math.ceil(n / Math.ceil(n / per));
    this.grid.style.gridTemplateColumns = `repeat(${per}, minmax(0, 1fr))`;
  }

  apply(layout) {
    if (!this.ro) { this.ro = new ResizeObserver(() => this.fitColumns()); this.ro.observe(this.grid); }
    const { h, t } = this.asm;
    if (layout.chatmix !== null) this.chatmix.setPosition(layout.chatmix);
    this.chatmix.el.hidden = layout.chatmix === null;
    while (this.tiles.length < layout.tiles.length) {
      const ic = h('span', { class: 'hs-tile-icon' });
      const cap = h('div', { class: 'hs-tile-caption' });
      const val = h('div', { class: 'hs-tile-value' });
      const fill = h('div');
      const bar = h('div', { class: 'hs-tile-bar' }, fill);
      const el = h('div', { class: 'hs-tile' }, ic, h('div', { class: 'hs-tile-text' }, cap, val, bar));
      this.tiles.push({ el, ic, cap, val, bar, fill, file: '' });
      this.grid.append(el);
    }
    this.columns = layout.columns;
    this.fitColumns();
    layout.tiles.forEach((tl, i) => {
      const x = this.tiles[i];
      x.cap.textContent = caption(this.asm, tl.key);
      x.val.textContent = tl.type === 'percentage' ? `${tl.str}%` : t('status_values', tl.str);
      if (x.file !== tl.icon) {
        x.file = tl.icon;
        x.ic.replaceWith(x.ic = icon(this.asm, tl.icon, 'ACCENT', TILE_ICON_SIZE));
        x.ic.classList.add('hs-tile-icon');
      }
      x.bar.hidden = tl.bar === null;
      if (tl.bar !== null) x.fill.style.width = tl.bar + '%';
      x.el.hidden = false;
    });
    for (const x of this.tiles.slice(layout.tiles.length)) x.el.hidden = true;
    this.el.hidden = !layout.visible;
  }
}
