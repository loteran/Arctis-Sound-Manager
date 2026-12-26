// Devices page (headset_page.HeadsetPage): the connected headset, its live
// status and its own settings, one card per section of the device profile.

import { changeSetting, loadCSS, onSettings, onStatus, pyStr, pyTruthy, requestListOptions, startFeed } from './headset/common.js';
import { SettingsWidget } from './headset/settings_widget.js';
import { ButtonMapWidget, icon } from './headset/button_map.js';
import { AncWidget } from './headset/anc.js';
import { OutputBalance } from './headset/balance.js';
import { StatusTiles } from './headset/tiles.js';
import { openProbeDialog } from './headset/probe_dialog.js';
import { initDacVisibility } from './dac/visibility.js';

const CHATMIX_WIDTH = 340;
const TRANSPARENCY_LEVEL_KEYS = ['noise_level', 'transparent_level', 'transparent_noise_cancelling_level'];
const ANC_LEVEL_KEYS = ['anc_level', 'noise_cancelling_level'];

let A, page;

// SettingsCard: a titled card holding one group of settings.
function settingsCard(title, bodyEl) {
  const card = A.h('div', { class: 'hs-card' }, A.h('div', { class: 'hs-card-title' }, title), bodyEl);
  return card;
}

// headset_cards.section_title.
function sectionTitle(section) {
  if (pyTruthy(section)) {
    const key = `headset_section_${pyStr(section)}`;
    const title = A.t('ui', key);
    if (title !== key) return title;
  }
  return A.t('ui', 'device_settings');
}

class HeadsetPage {
  constructor(el) {
    const { h, t } = A;
    this.root = el;
    this.active = false;
    this.generic = false;
    this.deviceIds = [];
    this.preferredId = null;
    this.cards = [];          // [{el, body}]
    this.cardGroups = null;   // JSON of the groups the cards were built for
    this.statusKeys = [];
    this.queue = Promise.resolve();

    // Header: the title, and the headset picker when more than one is
    // plugged in (#199).
    this.selector = h('select', { class: 'hs-device-selector' });
    this.selector.hidden = true;
    this.selector.addEventListener('change', () => this.onDevicePicked(this.selector.selectedIndex - 1));
    const header = h('div', { class: 'hs-header' },
      h('div', { class: 'hs-section-title' }, t('ui', 'devices')), h('span', { class: 'hs-stretch' }), this.selector);

    // Device card.
    this.nameLabel = h('div', { class: 'hs-device-name' }, t('ui', 'no_device'));
    this.vendorLabel = h('div', { class: 'hs-device-id' });
    this.productLabel = h('div', { class: 'hs-device-id' });
    this.tiles = new StatusTiles(A);
    this.tiles.el.hidden = true;
    const chatmix = this.tiles.chatmix.el;
    chatmix.classList.add('embedded');
    chatmix.style.width = CHATMIX_WIDTH + 'px';
    const deviceCard = h('div', { class: 'hs-device-card' },
      icon(A, 'headphone_icon.svg', 'ACCENT', 32),
      h('div', { class: 'hs-device-info' }, this.nameLabel, this.vendorLabel, this.productLabel),
      h('span', { class: 'hs-stretch' }), chatmix);

    // Noise cancelling: the mode pills, then the level of the selected mode.
    this.ancLevels = {
      transparent: new SettingsWidget(A, { section: 'device', keys: TRANSPARENCY_LEVEL_KEYS, compact: true }),
      on: new SettingsWidget(A, { section: 'device', keys: ANC_LEVEL_KEYS, compact: true }),
    };
    for (const p of Object.values(this.ancLevels)) p.el.hidden = true;
    this.anc = new AncWidget(A, { onModeChanged: mode => this.showAncLevel(mode) });
    this.ancSection = settingsCard(t('ui', 'noise_cancelling'),
      h('div', { class: 'hs-anc-body' }, this.anc.el, ...Object.values(this.ancLevels).map(p => p.el)));
    this.ancSection.hidden = true;

    this.balance = new OutputBalance(A);
    this.cardsBox = h('div', { class: 'hs-cards' });

    el.append(h('div', { class: 'hs-page hs-scope' },
      header, h('div', { style: { height: '12px' } }),
      deviceCard, h('div', { style: { height: '8px' } }),
      this.tiles.el, h('div', { style: { height: '16px' } }),
      this.ancSection, h('div', { style: { height: '8px' } }),
      this.cardsBox));
  }

  // ── preferred device (#199) ──────────────────────────────────────────────

  async show() {
    this.active = true;
    const r = await requestListOptions('connected_arctis_devices');
    if (r) this.onOptionsListReceived(r);
    for (const w of this.widgets()) if (!w.el.hidden) w.shown();
  }

  widgets() { return [...this.cards.map(c => c.body), ...Object.values(this.ancLevels)]; }

  onOptionsListReceived({ name, list }) {
    if (name !== 'connected_arctis_devices' || !Array.isArray(list)) return;
    this.deviceIds = list.map(o => pyStr(o?.id ?? ''));
    const ph = A.h('option', { disabled: true, hidden: true }, A.t('settings', 'preferred_device'));
    this.selector.replaceChildren(ph, ...list.map(o => A.h('option', {}, pyStr(o?.name || (o?.id ?? '')))));
    this.selectPreferred();
    this.selector.hidden = !(list.length > 1);
  }

  selectPreferred() {
    const i = this.preferredId ? this.deviceIds.indexOf(this.preferredId) : -1;
    this.selector.selectedIndex = i + 1;   // 0: the placeholder (index -1)
  }

  onDevicePicked(index) {
    if (!(index >= 0 && index < this.deviceIds.length)) return;
    const id = this.deviceIds[index];
    if (id === this.preferredId) return;
    this.preferredId = id;
    changeSetting('preferred_device', id);
  }

  // ── status ───────────────────────────────────────────────────────────────

  async updateStatus(status) {
    if (this.generic) status = {};
    this.anc.updateStatus(status);
    const keys = await this.tiles.updateStatus(status);
    if (keys) this.statusKeys = keys;
    for (const c of this.cards) c.body.setAvailableStatusKeys(this.statusKeys);
  }

  // ── settings ─────────────────────────────────────────────────────────────

  updateSettings(settings) {
    // In order: the cards come from a backend call.
    this.queue = this.queue.then(() => this.applySettings(settings)).catch(e => console.error(e));
  }

  async applySettings(settings) {
    const { t } = A;
    const vendor = settings.vendor_id ?? '', product = settings.product_id ?? '', name = settings.device_name ?? '';
    const generic = settings.generic_device;
    this.generic = generic !== undefined && generic !== null;
    if (this.generic) {
      this.nameLabel.textContent = t('ui', 'generic_mode_title');
      this.vendorLabel.textContent = t('ui', 'generic_output_line', { device: generic.output || '—' });
      this.productLabel.textContent = generic.input
        ? t('ui', 'generic_input_line', { device: generic.input }) : t('ui', 'generic_no_input');
    } else if (pyTruthy(name)) {
      this.nameLabel.textContent = pyStr(name);
      this.vendorLabel.textContent = pyTruthy(vendor) ? `Vendor ID:   ${pyStr(vendor)}` : '';
      this.productLabel.textContent = pyTruthy(product) ? `Product ID:  ${pyStr(product)}` : '';
    } else {
      this.nameLabel.textContent = t('ui', 'no_device');
      this.vendorLabel.textContent = '';
      this.productLabel.textContent = '';
    }

    let preferred = (settings.general || {}).preferred_device;
    preferred = pyTruthy(preferred) ? pyStr(preferred) : null;
    if (preferred !== this.preferredId) {
      this.preferredId = preferred;
      this.selectPreferred();
    }

    const layout = await A.api('headset.cards', { settings });
    this.syncCards(settings, layout);
    for (const c of this.cards) c.body.updateSettings(settings);
    if (layout.anc_visible !== null) this.ancSection.hidden = !layout.anc_visible;
  }

  syncCards(settings, layout) {
    this.balance.updateFromSettings(settings.general || {});
    for (const p of Object.values(this.ancLevels)) p.updateSettings(settings);
    this.anc.setLevelRowFallback(layout.transparency_fallback);
    const values = settings.device || {};
    if (Object.hasOwn(values, 'noise_cancelling')) this.anc.applySavedMode(values.noise_cancelling);

    const wanted = JSON.stringify(layout.groups.map(g => [g.section, g.names]));
    if (wanted === this.cardGroups) return;

    this.balance.el.remove();
    this.balance.el.hidden = true;
    for (const c of this.cards) c.el.remove();
    this.cards = [];
    for (const g of layout.groups) {
      const body = g.button_map ? new ButtonMapWidget(A, g.names)
        : new SettingsWidget(A, { section: 'device', keys: g.names, compact: true });
      const el = settingsCard(sectionTitle(g.section), body.el);
      this.cardsBox.append(el);
      this.cards.push({ el, body, section: g.section });
      body.setAvailableStatusKeys([]);
    }
    this.cardGroups = wanted;
    const host = this.cards.find(c => c.section === 'headset') || this.cards[0];
    if (host) {
      host.el.append(this.balance.el);
      this.balance.el.hidden = false;
    }
    if (this.active) queueMicrotask(() => this.cards.forEach(c => c.body.shown()));
  }

  // Transparent shows the transparency level, ANC the ANC level, Off neither.
  showAncLevel(mode) {
    for (const [key, panel] of Object.entries(this.ancLevels)) {
      const was = panel.el.hidden;
      panel.el.hidden = key !== mode;
      if (was && !panel.el.hidden && this.active) panel.shown();
    }
  }
}

export function mount(el, asm) {
  A = asm;
  loadCSS('pages/headset.css');
  startFeed(asm);
  initDacVisibility(asm);
  page = new HeadsetPage(el);
  onSettings(s => page.updateSettings(s));
  onStatus(s => page.updateStatus(s));
}

// show(arg): 'probe' opens "Help map your headset" (the tray's menu entry).
export function show(arg) {
  page.show();
  if (arg === 'probe') openProbeDialog(A, null);
}

export function hide() { page.active = false; }

export { openProbeDialog };
