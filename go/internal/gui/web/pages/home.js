// Channels page — gui/home_page.py: the mixer cards (Mic, Master, Game,
// Chat, Media, Aux, Output) with their sliders, application icons, EQ preset
// and output pickers, the ChatMix bar, the "other applications" list, the
// headset status pills, the health strip and the profile bar.

import { fader } from './home/fader.js';
import { pick, popupMenu } from './home/pick.js';
import { healthStrip } from './home/health.js';
import { profileBar } from './home/profiles.js';
import { gamepadCard } from './home/gamepad.js';

const STREAM_MIME = 'application/x-asm-stream';
const STATUS_ONLINE = '#04C5A8', STATUS_CHARGING = '#2791CE', STATUS_UNKNOWN = '#8D96AA';
const COMMUNITY_COLOR = '#22D3B4';
const CARD_MIN_WIDTH = 260, CARD_ROW_BUDGET = 1125, CARD_GAP = 20;
const CHATMIX_COLOR_KEYS = { game: 'COLOR_GAME', media: 'COLOR_AUX', aux: 'COLOR_AUX2' };

// key, i18n name, colour key, icon, preset channel, output channel, drop target
const CARD_DEFS = [
  { key: 'master', name: 'master', color: 'COLOR_MASTER', icon: 'headphone_icon.svg' },
  { key: 'mic', name: 'mic', color: 'COLOR_MIC', icon: 'mic_icon.svg', out: 'mic', stream: 'mic' },
  { key: 'game', name: 'game', color: 'COLOR_GAME', icon: 'game_icon.svg', preset: 'game', out: 'game', drop: 'Arctis_Game', stream: 'game' },
  { key: 'aux', name: 'aux', color: 'COLOR_AUX2', icon: 'aux_icon.svg', preset: 'aux', out: 'aux', drop: 'Arctis_Aux', stream: 'aux' },
  { key: 'media', name: 'media', color: 'COLOR_AUX', icon: 'media_icon.svg', preset: 'media', out: 'media', drop: 'Arctis_Media', stream: 'media' },
  { key: 'chat', name: 'chat', color: 'COLOR_CHAT', icon: 'chat_icon.svg', preset: 'chat', out: 'chat', drop: 'Arctis_Chat', stream: 'chat' },
  { key: 'ext', name: 'output', color: 'COLOR_HDMI', icon: 'hdmi_icon.svg', preset: 'output', out: 'output', drop: '@ext' },
];

// card_min_width
function cardMinWidth(count) {
  if (count <= 1) return CARD_MIN_WIDTH;
  return Math.min(CARD_MIN_WIDTH, Math.floor((CARD_ROW_BUDGET - CARD_GAP * (count - 1)) / count));
}

// power_status.normalize_power_value
function normalizePower(v) {
  if (typeof v !== 'string') return 'unknown';
  const s = v.trim().toLowerCase();
  if (s === 'off' || s === 'offline') return 'off';
  if (s === 'on' || s === 'online' || s === 'cable_charging') return 'on';
  return 'unknown';
}
function statusColor(key) {
  if (typeof key === 'string' && key.trim().toLowerCase() === 'cable_charging') return STATUS_CHARGING;
  return normalizePower(key) === 'on' ? STATUS_ONLINE : STATUS_UNKNOWN;
}
function batteryColor(pct) { return pct <= 20 ? '#E04040' : pct <= 50 ? '#FFA040' : '#04C5A8'; }
const isDict = v => v !== null && typeof v === 'object' && !Array.isArray(v);
const isInt = v => typeof v === 'number' && Number.isInteger(v);

let asm, root, built = null, visible = false;

// The page is rebuilt when the language changes: the bus handlers are
// registered once and call the current page's.
const handlers = {};
let lastUpdate = null; // the banner to put back: [event, data]

export async function mount(el, a) {
  asm = a;
  root = el;
  for (const name of ['update-available', 'restart-required', 'status', 'settings']) {
    asm.on(name, d => {
      if (name === 'update-available' || name === 'restart-required') lastUpdate = [name, d];
      handlers[name]?.(d);
    });
  }
  if (!document.getElementById('home-css')) {
    document.head.append(asm.h('link', { id: 'home-css', rel: 'stylesheet', href: 'pages/home.css' }));
  }
  await build();
  asm.on('language-applied', async () => {
    const was = visible;
    if (was) built.stop();
    await build();
    if (was) built.start();
  });
}

export function show() { visible = true; built?.start(); }
export function hide() { visible = false; built?.stop(); }

async function build() {
  root.replaceChildren();
  built = await buildPage();
}

async function buildPage() {
  const { h, t, api, dbus, dbusJSON, toast } = asm;
  const page = h('div', { class: 'home-root' });
  root.append(page);

  // ── state ────────────────────────────────────────────────────────────────
  let gs = await api('general.get').catch(() => ({}));   // general_settings.yaml
  let settings = {};          // last GetSettings
  let status = null;          // last GetStatus
  let connected = false;      // HomePage._connected
  let dragging = false;       // _StreamDragSource.dragging
  const hiddenOnce = new Set();
  const refreshGS = async () => { gs = await api('general.get').catch(() => gs); return gs; };
  const chatmixChannels = () => {
    const l = (gs.chatmix_channels || []).filter(x => typeof x === 'string');
    return l.length ? l : ['game'];
  };
  const tr = s => {
    if (typeof s === 'string' && s.startsWith('\x00')) {
      const [sec, key] = s.slice(1).split('.');
      const v = t(sec, key);
      if (key === 'output_none' && v === key) return 'No output available';
      return v;
    }
    return s;
  };
  const setSetting = (name, value) => dbus('Settings', 'SetSetting', name, JSON.stringify(value)).catch(e => console.error(e));

  // ── update banner (hidden by default) ────────────────────────────────────
  const updLabel = h('span', { class: 'label' });
  const updLink = h('button', { class: 'link' }, t('ui', 'view_release'));
  const updInstall = h('button', { class: 'install', hidden: true }, t('ui', 'install_update'));
  const updDismiss = h('button', { class: 'x-btn' }, '✕');
  const banner = h('div', { class: 'update-banner', hidden: true }, updLabel, updLink, updInstall, updDismiss);
  updDismiss.addEventListener('click', () => { banner.hidden = true; });
  let updUrl = '', updAction = null;
  updLink.addEventListener('click', () => { if (updUrl) window.open(updUrl, '_blank'); });
  updInstall.addEventListener('click', () => updAction?.());
  // on_update_available(version, url, wheel_url) / on_restart_required(version)
  handlers['update-available'] = d => {
    if (!d || !d.version) { banner.hidden = true; return; }
    updUrl = d.url || '';
    if (d.multi_install) {
      updLabel.textContent = t('ui', 'update_multi_install');
      updInstall.hidden = true;
    } else {
      updLabel.textContent = t('ui', 'update_available').replace('{version}', d.version);
      updInstall.textContent = t('ui', 'install_update');
      updInstall.hidden = false;
      updAction = () => asm.emit('update-install', d);
    }
    banner.hidden = false;
  };
  handlers['restart-required'] = d => {
    if (!d || !d.version) return;
    updLabel.textContent = t('ui', 'restart_required').replace('{version}', d.version);
    updLink.hidden = true;
    updInstall.textContent = t('ui', 'restart_now');
    updAction = () => asm.emit('restart-now', d);
    updInstall.hidden = false;
    banner.hidden = false;
  };
  if (lastUpdate) handlers[lastUpdate[0]](lastUpdate[1]);
  page.append(banner, h('div', { style: { height: '4px' } }));

  // ── health strip ─────────────────────────────────────────────────────────
  const health = healthStrip(asm);
  const head = h('div', { class: 'home-head' });
  page.append(head);

  // ── headset name + status pills ──────────────────────────────────────────
  const nameLbl = h('div', { class: 'headset-name', hidden: true });
  head.append(nameLbl);
  const pills = {};
  const statusBar = h('div', { class: 'status-bar' });
  for (const k of ['conn', 'headset', 'dac', 'case']) {
    const dot = h('span', { class: 'dot' }, '●');
    const text = h('span', { class: 'text' }, '—');
    const segs = h('span', { class: 'segs', hidden: true });
    const el = h('div', { class: 'pill' }, dot, text, segs);
    pills[k] = {
      el, segKey: null,
      value(txt, color) { segs.hidden = true; text.hidden = false; text.textContent = txt; this.paint(color); },
      segments(list, color) {
        const key = JSON.stringify(list);
        if (key !== this.segKey) {
          this.segKey = key;
          segs.replaceChildren();
          list.forEach(([mirrored, reading], i) => {
            if (i) segs.append(h('span', { class: 'gap' }));
            segs.append(h('span', { class: 'seg-icon' + (mirrored ? ' mirrored' : '') }), h('span', { class: 'seg-text' }, reading));
          });
        }
        text.hidden = true; segs.hidden = false; this.paint(color);
      },
      paint(color) { dot.style.color = color; el.style.borderColor = color; },
      show(v) { el.hidden = !v; },
    };
    statusBar.append(el);
  }
  head.append(statusBar, h('span', { class: 'grow' }), health.el);
  function setNoDevice() {
    pills.conn.value(t('ui', 'no_device_detected'), '#8D96AA');
    pills.headset.show(false); pills.dac.show(false); pills.case.show(false);
  }
  setNoDevice();

  // ── profile bar ──────────────────────────────────────────────────────────
  const bar = profileBar(asm, {
    settings: refreshGS,
    apply: name => applyProfile(name),
    toggleAux: on => setAuxEnabled(on),
    toggleOutput: on => setOutputVisible(on),
    toggleStreamer: on => setStreamerMode(on),
    toggleChannel: (ch, on) => setChannelVisible(ch, on),
    gamepad: () => padPresent,
  });
  page.append(bar.el);

  // ── disconnected label ───────────────────────────────────────────────────
  const discLbl = h('div', { class: 'disconnected', hidden: true }, t('ui', 'headset_not_connected'));
  page.append(discLbl);

  // ── cards ────────────────────────────────────────────────────────────────
  const cardsRow = h('div', { class: 'cards' });
  page.append(h('div', { class: 'cards-outer' }, cardsRow));
  const cards = {};
  for (const def of CARD_DEFS) {
    cards[def.key] = makeCard(def);
    cardsRow.append(cards[def.key].el);
  }
  cards.mic.outBtn.title = t('ui', 'mic_input_device');
  // The DualSense, only while there is one.
  let padPresent = false;
  const pad = gamepadCard(asm, { send, appIcon, changed: () => poll() });
  cardsRow.append(pad.el);

  // ── ChatMix bar (#269) ───────────────────────────────────────────────────
  const cmChannelsLbl = h('span', { class: 'chatmix-lbl' }, t('ui', 'game'));
  const cmChatLbl = h('span', { class: 'chatmix-lbl' }, t('ui', 'chat'));
  const cmBar = fader({ orientation: 'h', kind: 'chatmix', value: 50, centreTick: true,
    onInput: pos => send('chatmix', 'home.chatmix_apply', { position: pos }) });
  cmBar.title = t('ui', 'chatmix_bar_hint');
  const cmChecks = {};
  const cmChecksRow = h('div', { class: 'chatmix-checks' });
  for (const ch of ['game', 'media', 'aux']) {
    const box = h('input', { type: 'checkbox' });
    box.addEventListener('change', () => chatmixToggle(ch, box.checked));
    const lbl = h('label', { title: t('ui', 'chatmix_include_hint') }, box, t('ui', ch));
    cmChecks[ch] = { box, lbl };
    cmChecksRow.append(lbl);
  }
  page.append(h('div', { class: 'chatmix-line' },
    h('span', { class: 'chatmix-title' }, 'ChatMix'), cmChecksRow, cmChannelsLbl, cmBar, cmChatLbl));

  // Automatic ducking: lowers the others while Chat speaks.
  const DUCKING = [['ducking_light', 6], ['ducking_medium', 12], ['ducking_strong', 20]];
  const duckBox = h('input', { type: 'checkbox' });
  const duckAmount = h('select', { title: t('ui', 'ducking_amount_tooltip') },
    ...DUCKING.map(([key, db]) => h('option', { value: String(db) }, `${t('ui', key)} (−${db} dB)`)));
  const saveDucking = (name, value) => {
    gs[name] = value;
    api('home.set_setting', { name, value, notify: true }).catch(e => console.warn(e));
  };
  function refreshDucking() {
    const amount = Number(gs.ducking_amount_db) || 12;
    const near = DUCKING.map(d => d[1]).reduce((a, b) => (Math.abs(b - amount) < Math.abs(a - amount) ? b : a));
    duckBox.checked = !!gs.ducking_enabled;
    duckAmount.value = String(near);
    duckAmount.disabled = !duckBox.checked;
  }
  duckBox.addEventListener('change', () => {
    duckAmount.disabled = !duckBox.checked;
    saveDucking('ducking_enabled', duckBox.checked);
  });
  duckAmount.addEventListener('change', () => saveDucking('ducking_amount_db', Number(duckAmount.value)));
  page.append(h('div', { class: 'ducking-line' },
    h('label', { title: t('ui', 'ducking_tooltip') }, duckBox, t('ui', 'ducking_toggle')), duckAmount));

  // ── other applications ───────────────────────────────────────────────────
  let unExpanded = true, unSig = null;
  const unToggle = h('button', { class: 'unassigned-toggle' });
  const unUnhide = h('button', { class: 'unassigned-unhide', title: t('ui', 'unassigned_show_hidden_tip') });
  const unBody = h('div', { class: 'unassigned-body' });
  const unWrap = h('div', { class: 'unassigned', hidden: true },
    h('div', { class: 'unassigned-head' }, unToggle, h('span', { class: 'grow' }), unUnhide), unBody);
  unToggle.addEventListener('click', () => { unExpanded = !unExpanded; poll(); });
  unUnhide.addEventListener('click', async () => { await api('home.unhide_all'); poll(); });
  page.append(unWrap);

  // ── help button ──────────────────────────────────────────────────────────
  const helpHtml = () => {
    const b = k => h('b', {}, t('ui', k));
    return h('div', {}, b('help_mixer_title'), h('br'), h('br'),
      b('help_mixer_game'), h('br'), b('help_mixer_chat'), h('br'), b('help_mixer_media'), h('br'),
      b('help_mixer_output'), h('br'), h('br'), t('ui', 'help_mixer_sliders'), h('br'), t('ui', 'help_mixer_buttons'));
  };
  const helpBtn = h('button', { class: 'help-btn' }, h('img', { src: 'img/help_icon.png', alt: '' }));
  let tip = null;
  const showTip = () => {
    tip?.remove();
    const r = helpBtn.getBoundingClientRect();
    tip = h('div', { class: 'help-tip' }, helpHtml());
    document.body.append(tip);
    const tr2 = tip.getBoundingClientRect();
    tip.style.left = Math.max(4, Math.min(r.left, innerWidth - tr2.width - 4)) + 'px';
    tip.style.top = Math.max(4, Math.min(r.bottom, innerHeight - tr2.height - 4)) + 'px';
  };
  const hideTip = () => { tip?.remove(); tip = null; };
  helpBtn.addEventListener('mouseenter', showTip);
  helpBtn.addEventListener('mouseleave', hideTip);
  helpBtn.addEventListener('click', showTip);
  head.append(helpBtn);

  // ── card construction (AudioCard) ────────────────────────────────────────
  function makeCard(def) {
    const accent = `var(--${def.color})`;
    const icon = h('div', { class: 'card-icon', style: { webkitMaskImage: `url(img/${def.icon})`, maskImage: `url(img/${def.icon})` } });
    const name = h('span', { class: 'card-name', title: t('ui', def.name) }, t('ui', def.name));
    const pct = h('div', { class: 'card-pct' }, '—');
    // Hidden until the server tells the card's mute (the Go one does not).
    let muted = null;
    const cardMute = h('button', { class: 'stream-mute card-mute', hidden: true, 'aria-label': t('ui', 'channel_mute') },
      h('span', { class: 'glyph' }));
    cardMute.addEventListener('click', () => {
      card.setMuted(!muted);
      muteChanged(def.key, muted);
    });
    const slider = fader({ orientation: 'v', value: 0, onInput: v => {
      pct.textContent = `${v}%`;
      send('vol-' + def.key, 'home.set_volume', { card: def.key, value: v });
    } });
    slider.setAccent(accent);
    // read-only gauge (the DAC wheel on Master)
    const hwPct = h('div', { class: 'hw-pct' }, '—');
    const hwSlider = fader({ orientation: 'v', value: 0, readOnly: true });
    hwSlider.classList.add('readonly');
    hwSlider.setAccent(accent);
    const hwCaption = h('div', { class: 'hw-caption' });
    const hw = h('div', { class: 'hw-gauge', hidden: true }, hwPct, hwSlider, hwCaption);
    const top = h('div', { class: 'card-top' },
      h('div', { class: 'card-header' }, icon, name),
      h('div', { class: 'card-level' }, pct, cardMute), h('div', { class: 'card-sliders' }, hw, slider));

    // Stream control (Streamer mode)
    const streamLbl = h('div', { class: 'stream-label' });
    let streamMuted = false;
    const streamSlider = fader({ orientation: 'h', kind: 'stream', value: 100, onInput: () => {
      refreshStream();
      if (def.stream) streamChanged(def.stream, streamSlider.value, streamMuted);
    } });
    streamSlider.setAccent(accent);
    const muteBtn = h('button', { class: 'stream-mute', 'aria-label': t('ui', 'stream_mute') }, h('span', { class: 'glyph' }));
    muteBtn.addEventListener('click', () => {
      streamMuted = !streamMuted;
      refreshStream();
      if (def.stream) streamChanged(def.stream, streamSlider.value, streamMuted);
    });
    const streamBox = h('div', { class: 'card-stream', hidden: true }, streamLbl, h('div', { class: 'stream-row' }, streamSlider, muteBtn));
    function refreshStream() {
      const p = streamMuted ? '—' : `${streamSlider.value}%`;
      streamLbl.textContent = `${t('ui', 'stream_label')} ${p}`;
      muteBtn.classList.toggle('checked', streamMuted);
      muteBtn.title = t('ui', streamMuted ? 'stream_unmute_tooltip' : 'stream_mute_tooltip');
    }
    refreshStream();

    // EQ preset + output buttons
    const presetBtn = h('button', { class: 'card-btn', hidden: true },
      h('span', { class: 'glyph', style: { webkitMaskImage: 'url(img/equalizer_icon.svg)', maskImage: 'url(img/equalizer_icon.svg)' } }));
    const outBtn = h('button', { class: 'card-btn', hidden: !def.out, title: t('ui', 'output_device') },
      h('span', { class: 'glyph', style: { webkitMaskImage: 'url(img/output_icon.svg)', maskImage: 'url(img/output_icon.svg)' } }));
    const outLbl = h('div', { class: 'card-output elide', hidden: true });
    const apps = h('div', { class: 'card-apps' });
    const el = h('div', { class: 'audio-card', style: `--accent: ${accent}` },
      top, streamBox, h('div', { class: 'card-buttons' }, presetBtn, outBtn), outLbl, apps);

    const card = {
      def, el, slider, pct, outBtn, sig: null, presetSig: null, presetBusy: false,
      setVolume(v) { if (!slider.down) slider.value = v; pct.textContent = `${slider.down ? slider.value : v}%`; },
      // null: not known
      setMuted(m) {
        muted = m ?? null;
        cardMute.hidden = muted === null;
        cardMute.classList.toggle('checked', !!muted);
        cardMute.setAttribute('aria-pressed', String(!!muted));
        cardMute.title = t('ui', muted ? 'channel_unmute_tooltip' : 'channel_mute_tooltip');
        pct.classList.toggle('muted', !!muted);
      },
      setDisconnected() { pct.textContent = '—'; slider.setEnabled(false); card.setMuted(null); },
      setConnected() { slider.setEnabled(true); },
      setName(n) { name.textContent = n; name.title = n; },
      setHwGauge(caption, v) {
        if (v == null) { hw.hidden = true; return; }
        hwCaption.textContent = caption; hwSlider.value = v; hwPct.textContent = `${v}%`; hw.hidden = false;
      },
      setStreamVisible(on) { streamBox.hidden = !(on && def.stream); },
      setStreamState(vol, muted) { streamSlider.value = vol; streamMuted = !!muted; refreshStream(); },
      setOutputLabel(l) { outLbl.hidden = !l; outLbl.textContent = l || ''; outLbl.title = l || ''; },
      // set_presets: null hides the picker
      setPresets(p) {
        if (!p) { card.presetSig = null; presetBtn.hidden = true; return; }
        const items = [...p.names];
        if (p.active && !items.includes(p.active)) items.unshift(p.active);
        const sig = JSON.stringify([items, p.active]);
        if (sig !== JSON.stringify(card.presetSig && [card.presetSig.items, card.presetSig.active])) {
          card.presetSig = { items, active: p.active };
          let hint = t('ui', 'channel_eq_preset_hint');
          if (!items.length) hint += '\n' + t('ui', 'no_presets_saved');
          else if (p.active) hint += `\n▶ ${p.active}`;
          presetBtn.title = hint;
          presetBtn.disabled = !items.length;
        }
        presetBtn.hidden = false;
      },
      setPresetBusy(b) { card.presetBusy = b; presetBtn.disabled = b || !(card.presetSig && card.presetSig.items.length); },
      clearApps() { card.sig = null; apps.replaceChildren(); },
      setApps(rows) {
        const sig = JSON.stringify(rows);
        if (card.sig === sig || dragging) return;
        apps.replaceChildren(...rows.map(r => appTag(r, accent)));
        card.sig = sig;
      },
      setRecorders(rows) {
        const sig = JSON.stringify(rows.map(r => [r.name, r.si]));
        if (sig === card.sig) return;
        apps.replaceChildren(...rows.map(r => {
          const tag = h('div', { class: 'app-tag', title: r.name, style: `--tag: ${accent}` }, appIcon(r.name, r.hint, 22));
          return tag;
        }));
        card.sig = sig;
      },
    };
    presetBtn.addEventListener('click', () => onPresetClicked(card));
    outBtn.addEventListener('click', () => onOutputClicked(card));
    if (def.drop) {
      el.addEventListener('dragover', ev => {
        if (!ev.dataTransfer.types.includes(STREAM_MIME)) return;
        ev.preventDefault();
        ev.dataTransfer.dropEffect = 'move';
        el.classList.add('drop');
      });
      el.addEventListener('dragleave', ev => { if (!el.contains(ev.relatedTarget)) el.classList.remove('drop'); });
      el.addEventListener('drop', ev => {
        el.classList.remove('drop');
        let s;
        try { s = JSON.parse(ev.dataTransfer.getData(STREAM_MIME)); } catch { return; }
        if (!s || s.si == null) return;
        ev.preventDefault();
        setTimeout(() => moveStream(s.si, String(s.app), Number(s.pid) || 0, def.drop), 0);
      });
    }
    return card;
  }

  // _app_pixmap: the application's icon, or its initial on a disc.
  const iconCache = new Map();
  function appIcon(name, hint, size) {
    const box = h('span', { class: 'app-icon' + (size < 22 ? ' small' : ''), style: { width: size + 'px', height: size + 'px' } });
    const key = JSON.stringify([hint, name]);
    const paint = url => {
      if (url) box.replaceChildren(h('img', { src: url, alt: '' }));
      else {
        box.classList.add('initial');
        box.style.fontSize = Math.floor(size * 0.55) + 'px';
        box.textContent = (name.trim().slice(0, 1) || '?').toUpperCase();
      }
    };
    let p = iconCache.get(key);
    if (!p) {
      p = api('home.icon', { hint, name }).catch(() => '');
      iconCache.set(key, p);
    }
    p.then(paint);
    return box;
  }

  // The move targets (_AppTag._cards_registry): G C M (A) O.
  function registry() {
    const r = [
      { short: 'G', key: 'game', color: 'var(--COLOR_GAME)', target: 'Arctis_Game' },
      { short: 'C', key: 'chat', color: 'var(--COLOR_CHAT)', target: 'Arctis_Chat' },
      { short: 'M', key: 'media', color: 'var(--COLOR_AUX)', target: 'Arctis_Media' },
    ];
    if (!cards.aux.el.hidden) r.push({ short: 'A', key: 'aux', color: 'var(--COLOR_AUX2)', target: 'Arctis_Aux' });
    r.push({ short: 'O', key: 'output', color: 'var(--COLOR_HDMI)', target: '@ext' });
    return r;
  }

  function dragSource(el, row) {
    el.draggable = true;
    el.addEventListener('dragstart', ev => {
      ev.dataTransfer.setData(STREAM_MIME, JSON.stringify({ si: row.si, app: row.name, pid: row.pid }));
      ev.dataTransfer.effectAllowed = 'move';
      dragging = true;
    });
    el.addEventListener('dragend', () => { dragging = false; });
  }

  function appTag(row, accent) {
    const tag = h('button', { class: 'app-tag', title: row.name, style: `--tag: ${accent}` }, appIcon(row.name, row.hint, 22));
    dragSource(tag, row);
    tag.addEventListener('click', () => {
      const r = tag.getBoundingClientRect();
      popupMenu(asm, r.left, r.bottom, [
        { label: row.name, disabled: true }, { separator: true },
        ...registry().map(e => ({ label: t('ui', e.key), swatch: e.color,
          onclick: () => moveStream(row.si, row.name, row.pid, e.target) })),
      ]);
    });
    return tag;
  }

  function unassignedRow(row) {
    const btns = h('div', { class: 'u-btns' });
    for (const e of registry()) {
      const b = h('button', { class: 'u-btn', style: `--c: ${e.color}` }, e.short);
      b.addEventListener('click', () => moveStream(row.si, row.label, row.pid, e.target));
      b.draggable = false;
      btns.append(b);
    }
    const dismiss = h('button', { class: 'u-btn dismiss', style: '--c: var(--TEXT_SECONDARY)', title: t('ui', 'unassigned_dismiss_tip') }, '×');
    dismiss.addEventListener('click', async () => { await api('home.dismiss_app', { key: row.key }); poll(); });
    btns.append(dismiss);
    const where = t('ui', 'unassigned_playing_on', { device: row.where });
    const el = h('div', { class: 'u-row' }, appIcon(row.label, row.hint, 18),
      h('span', { class: 'u-name' }, row.label), h('span', { class: 'u-where elide', title: where }, where), btns);
    dragSource(el, { si: row.si, name: row.label, pid: row.pid });
    return el;
  }

  // ── actions ──────────────────────────────────────────────────────────────

  // One call in flight per slider; the latest value wins (valueChanged fires
  // on every step, pactl must not pile up behind a drag).
  const inflight = {};
  function send(key, call, args) {
    const s = inflight[key] ||= { busy: false, next: null };
    if (s.busy) { s.next = args; return; }
    s.busy = true;
    api(call, args).catch(e => console.warn(call, e)).finally(() => {
      s.busy = false;
      if (s.next) { const n = s.next; s.next = null; send(key, call, n); }
    });
  }

  async function moveStream(si, app, pid, target) {
    try { await api('home.move_stream', { si, app, pid, target }); } catch (e) { console.warn(e); }
    poll();
  }

  function streamChanged(channel, volume, muted) {
    send('stream-' + channel, 'home.stream_set', { channel, volume, muted });
  }

  // A poll asked before the change is done still has the old state.
  let muteChanges = 0;
  async function muteChanged(card, muted) {
    muteChanges++;
    try { await api('home.set_mute', { card, muted }); } catch (e) { console.warn('home.set_mute', e); }
    muteChanges++;
    poll();
  }

  async function onPresetClicked(card) {
    if (!card.presetSig) return;
    const { items, active } = card.presetSig;
    const channel = card.def.preset;
    const entries = await api('home.preset_entries', { channel, items }).catch(() => items.map(n => ({ name: n, origin: '' })));
    const name = await pick(asm, t('ui', 'search_preset'), entries.map(e => ({ key: e.name, label: e.name,
      color: e.origin === 'own' ? 'var(--ACCENT)' : e.origin === 'community' ? COMMUNITY_COLOR : null })), active);
    if (!name || name === active || card.presetBusy) return;
    card.setPresetBusy(true);
    let ok = false;
    try {
      // SonarPresetApplier lives with the Equalizer page's apply worker.
      const r = await api('equalizer.apply_preset', { channel, name });
      ok = r === true || (r && r.ok);
    } catch (e) {
      console.warn('EQ preset failed to apply', channel, name, e);
    }
    card.setPresetBusy(false);
    if (ok) asm.emit('eq-preset-applied', { channel, name });
    poll();
  }

  async function pickDevice(call, args) {
    let ok = false;
    try { ok = (await api(call, args)).ok; } catch (e) { console.warn(call, e); }
    if (!ok) asm.toast(t('ui', 'output_pick_failed'), 6000);
    poll();
  }

  async function onOutputClicked(card) {
    if (card.def.out === 'mic') {
      const r = await api('home.mic_options');
      const id = await pick(asm, t('ui', 'output_device'), r.options.map(o => ({ key: o.id, label: o.label || tr('\x00' + o.tkey) })), r.current);
      if (id == null || id === r.current) return;
      await pickDevice('home.mic_pick', { id });
      return;
    }
    const r = await api('home.output_options', { channel: card.def.out });
    const id = await pick(asm, t('ui', 'output_device'),
      r.options.map(o => ({ key: o.id, label: o.label || tr('\x00ui.' + o.tkey) })), r.current);
    if (id == null || id === r.current) return;
    await pickDevice('home.output_pick', { channel: card.def.out, id });
  }

  // ── visibility (Aux, Output, Streamer mode, hidden channels) ─────────────
  // card_min_width() is what a card asks for; Qt then grew the window to fit
  // the row. A web page cannot, so when the window is narrower the cards
  // share what there is (down to CARD_FLOOR, tighter padding below
  // CARD_TIGHT) and only then does the page scroll.
  const CARD_FLOOR = 84, CARD_TIGHT = 150;
  function fitCards() {
    const all = [...Object.values(cards), pad];
    const shown = all.filter(c => !c.el.hidden).length;
    const outer = cardsRow.parentElement;
    const avail = outer ? outer.clientWidth : 0;
    let w = cardMinWidth(shown), gap = CARD_GAP;
    if (avail > 0 && shown > 0) {
      let fit = Math.floor((avail - gap * (shown - 1)) / shown);
      if (fit < CARD_TIGHT) { gap = 10; fit = Math.floor((avail - gap * (shown - 1)) / shown); }
      w = Math.max(CARD_FLOOR, Math.min(w, fit));
    }
    cardsRow.style.gap = gap + 'px';
    // the spacers give way first: the row never gets less than its cards' minimum
    cardsRow.style.setProperty('--row-min', (w * shown + gap * Math.max(0, shown - 1)) + 'px');
    cardsRow.classList.toggle('tight', w < CARD_TIGHT);
    for (const c of all) c.el.style.minWidth = w + 'px';
  }
  new ResizeObserver(() => fitCards()).observe(cardsRow.parentElement);
  function applyAux(on) {
    cards.aux.el.hidden = !on;
    fitCards();
    for (const c of Object.values(cards)) if (c.def.key !== 'mic') c.sig = null;
    refreshChatmixToggles();
  }
  function applyOutput(on) { cards.ext.el.hidden = !on; fitCards(); for (const c of Object.values(cards)) if (c.def.key !== 'mic') c.sig = null; }
  function applyChannel(ch, on) {
    if (ch === 'gamepad') { if (!on) showPad(null); else poll(); return; }
    const card = { mic: cards.mic, master: cards.master, game: cards.game, chat: cards.chat, media: cards.media }[ch];
    if (!card) return;
    card.el.hidden = !on;
    fitCards();
  }
  function showPad(view, changes) {
    const was = pad.el.hidden;
    pad.update(view, changes);
    if (pad.el.hidden !== was) fitCards();
  }
  async function applyStreamer(on) {
    bar.setStreamer(on);
    if (on) {
      const st = await api('home.stream_state').catch(() => ({}));
      for (const c of Object.values(cards)) {
        if (!c.def.stream) continue;
        const s = st[c.def.stream] || {};
        c.setStreamState(s.volume ?? 100, !!s.muted);
      }
    }
    for (const c of Object.values(cards)) c.setStreamVisible(on);
  }
  // reload_channel_visibility
  async function reloadVisibility() {
    await refreshGS();
    const hidden = new Set(gs.hidden_channels || []);
    for (const ch of ['mic', 'master', 'game', 'chat', 'media']) applyChannel(ch, !hidden.has(ch));
    applyAux(!!gs.aux_enabled);
    applyOutput(gs.output_channel_visible !== false);
    await applyStreamer(!!gs.streamer_mode);
  }

  async function setAuxEnabled(on) {
    await api('home.set_setting', { name: 'aux_enabled', value: !!on, notify: true }).catch(e => console.warn(e));
    gs.aux_enabled = !!on;
    applyAux(on);
  }
  async function setOutputVisible(on) {
    await api('home.set_setting', { name: 'output_channel_visible', value: !!on }).catch(e => console.warn(e));
    gs.output_channel_visible = !!on;
    applyOutput(on);
  }
  async function setStreamerMode(on) {
    await api('home.set_setting', { name: 'streamer_mode', value: !!on, notify: true }).catch(e => console.warn(e));
    gs.streamer_mode = !!on;
    await applyStreamer(on);
  }
  async function setChannelVisible(ch, on) {
    gs.hidden_channels = await api('home.set_channel_visible', { channel: ch, visible: !!on }).catch(() => gs.hidden_channels);
    applyChannel(ch, on);
  }

  // ── ChatMix channels (#249, #269) ────────────────────────────────────────
  function refreshChatmixToggles() {
    const chans = new Set(chatmixChannels());
    const auxOn = !cards.aux.el.hidden;
    for (const [ch, vis] of [['game', true], ['media', true], ['aux', auxOn]]) {
      cmChecks[ch].lbl.hidden = !vis;
      cmChecks[ch].box.checked = chans.has(ch);
    }
    refreshChatmixLabel(chans);
  }
  function refreshChatmixLabel(chans) {
    const included = ['game', 'media', 'aux'].filter(c => chans.has(c));
    cmChannelsLbl.textContent = included.map(c => t('ui', c)).join(', ') || t('ui', 'game');
    const colors = included.map(c => `var(--${CHATMIX_COLOR_KEYS[c]})`);
    if (!colors.length) colors.push('var(--COLOR_GAME)');
    // chatmix_bar_track_css: the channel colours in equal hard-edged bands on
    // the left half, Chat on the right half.
    const stops = colors.map((c, i) => `${c} ${(50 * i / colors.length).toFixed(4)}% ${(50 * (i + 1) / colors.length).toFixed(4)}%`);
    cmBar.setTrack(`linear-gradient(90deg, ${stops.join(', ')}, var(--COLOR_CHAT) 50% 100%)`);
  }
  async function chatmixToggle(ch, on) {
    let updated;
    try { updated = await api('home.chatmix_toggle', { channel: ch, enabled: on }); } catch (e) { console.warn(e); return; }
    gs.chatmix_channels = updated;
    if (updated.length === 1 && updated[0] === 'game') cmChecks.game.box.checked = true;
    refreshChatmixLabel(new Set(updated));
  }

  // ── profiles (MainApp._on_apply_profile) ─────────────────────────────────
  async function applyProfile(name) {
    try { await api('home.profile_apply', { name }); } catch (e) { toast(e.message); return; }
    await reloadVisibility();
    // Trigger EQ re-apply (single filter-chain restart for every channel).
    api('equalizer.apply_all_from_files').catch(e => console.warn('EQ re-apply after profile:', e.message));
    bar.refresh();
  }

  // ── status (update_status / update_settings) ─────────────────────────────
  function updateSettings(s) {
    if (!isDict(s)) return;
    settings = s;
  }
  function updateStatus(st) {
    status = st;
    const generic = settings.generic_device;
    if (generic != null) {
      pills.conn.value(t('ui', 'generic_mode_status', { device: (isDict(generic) && generic.output) || '—' }), STATUS_ONLINE);
      pills.headset.show(false); pills.dac.show(false);
      nameLbl.hidden = true;
      cards.master.setHwGauge('', null);
      return;
    }
    if (!isDict(st) || !Object.keys(st).length) {
      setNoDevice();
      nameLbl.hidden = true;
      cards.master.setHwGauge('', null);
      return;
    }
    const headset = isDict(st.headset) ? st.headset : {};
    const gamedac = isDict(st.gamedac) ? st.gamedac : {};
    const power = isDict(headset.headset_power_status) ? headset.headset_power_status.value : undefined;
    const hb = isDict(headset.headset_battery_charge) ? headset.headset_battery_charge : {};
    const db = isDict(gamedac.charge_slot_battery_charge) ? gamedac.charge_slot_battery_charge : {};
    let hbVal = hb.type === 'percentage' ? hb.value : null;
    let dbVal = db.type === 'percentage' ? db.value : null;
    if (dbVal == null) {
      const slot = isDict(gamedac.charge_slot_battery) ? gamedac.charge_slot_battery.value : null;
      dbVal = typeof slot === 'string' && slot ? slot : null;
    }
    if (normalizePower(power) === 'off') hbVal = null;

    pills.conn.value(power == null ? '—' : t('status_values', power), statusColor(power));
    if (hbVal != null) {
      const color = batteryColor(hbVal);
      const buds = budsLevels(st);
      if (buds.length) pills.headset.segments(buds.map(([side, r]) => [side === 'right', r]), color);
      else pills.headset.value(`Headset  ${hbVal}%`, color);
      pills.headset.show(true);
    } else pills.headset.show(false);
    if (typeof dbVal === 'string') {
      pills.dac.value(`DAC  ${t('status_values', dbVal)}`, dbVal === 'no_battery' ? '#8D96AA' : STATUS_ONLINE);
      pills.dac.show(true);
    } else if (dbVal != null) {
      pills.dac.value(`DAC  ${dbVal}%`, batteryColor(dbVal));
      pills.dac.show(true);
    } else pills.dac.show(false);
    const casePct = casePercent(st);
    if (casePct != null) {
      pills.case.value(`${t('ui', 'headset_tile_case_battery_charge')}  ${casePct}%`, batteryColor(casePct));
      pills.case.show(true);
    } else pills.case.show(false);

    const wheel = isDict(gamedac.station_volume) ? gamedac.station_volume : {};
    cards.master.setHwGauge(t('ui', 'dac_wheel'), wheel.type === 'percentage' ? wheel.value : null);

    const devName = settings.device_name || '';
    if (devName) {
      nameLbl.classList.toggle('off', normalizePower(power) === 'off');
      nameLbl.textContent = devName;
      nameLbl.hidden = false;
    } else nameLbl.hidden = true;
  }
  // battery_summary.buds_levels / case_percent
  function reading(e) {
    if (!isDict(e)) return null;
    if (e.type === 'percentage' && isInt(e.value)) return `${e.value}%`;
    if (typeof e.value === 'string') return t('status_values', e.value);
    return null;
  }
  function budsLevels(st) {
    const hs = st.headset;
    if (!isDict(hs)) return [];
    const out = [];
    for (const [side, key] of [['left', 'left_bud_battery'], ['right', 'right_bud_battery']]) {
      const r = reading(hs[key]);
      if (r != null) out.push([side, r]);
    }
    return out;
  }
  function casePercent(st) {
    const c = st.charging_case;
    const e = isDict(c) ? c.case_battery_charge : null;
    return isDict(e) && isInt(e.value) ? e.value : null;
  }

  // ── the poll (_poll_volumes, every 500 ms while shown) ───────────────────
  let polling = false;
  function setDisconnected() {
    if (!connected) return;
    connected = false;
    discLbl.hidden = false;
    for (const k of ['game', 'chat', 'media']) cards[k].setDisconnected();
  }
  function setConnected() {
    if (connected) return;
    connected = true;
    discLbl.hidden = true;
    for (const k of ['game', 'chat', 'media']) cards[k].setConnected();
  }
  async function poll() {
    if (polling) return;
    polling = true;
    const mutesSeen = muteChanges, padSeen = pad.changes();
    let r;
    try {
      r = await api('home.poll', { general: settings.general || null, physical_out: settings.physical_out || '' });
    } catch (e) {
      console.warn('home.poll', e);
      polling = false;
      setDisconnected();
      return;
    }
    polling = false;
    // _refresh_eq_presets
    for (const c of Object.values(cards)) {
      if (!c.def.preset) continue;
      if (c.presetBusy) continue;
      c.setPresets(r.presets[c.def.preset]);
    }
    for (const c of Object.values(cards)) {
      if (!c.def.out) continue;
      c.setOutputLabel(c.def.out === 'mic' ? tr(r.mic_label) : tr(r.outputs[c.def.out]));
    }
    padPresent = !!r.gamepad_present;
    showPad(r.gamepad, padSeen);
    if (!r.pulse || !r.connected) { setDisconnected(); return; }
    setConnected();
    for (const k of ['game', 'chat', 'media', 'aux', 'master']) {
      if (r.volumes[k] != null) cards[k].setVolume(r.volumes[k]);
    }
    if (mutesSeen === muteChanges) {
      for (const k of ['game', 'chat', 'media', 'aux', 'master', 'ext']) cards[k].setMuted(r.muted?.[k]);
    }
    if (r.chatmix != null && !cmBar.down && r.chatmix !== cmBar.value) cmBar.value = r.chatmix;
    if (r.ext_present) {
      cards.ext.setVolume(r.volumes.ext);
      cards.ext.setName(r.ext_name || t('ui', 'output'));
      cards.ext.setConnected();
    } else cards.ext.setDisconnected();
    for (const k of ['game', 'chat', 'media', 'aux', 'ext']) cards[k].setApps(r.apps[k] || []);
    cards.master.setApps([]);
    refreshUnassigned(r.unassigned, r.hidden_count);
    if (r.mic_present) {
      cards.mic.setConnected();
      cards.mic.setVolume(r.volumes.mic);
      cards.mic.setRecorders(r.mic_apps);
    } else {
      cards.mic.setDisconnected();
      cards.mic.clearApps();
    }
  }
  function refreshUnassigned(rows, hiddenCount) {
    if (!rows.length && !hiddenCount) { unWrap.hidden = true; unSig = null; return; }
    unWrap.hidden = false;
    unToggle.textContent = `${unExpanded ? '▾' : '▸'}  ${t('ui', 'unassigned_title')}  (${rows.length})`;
    unUnhide.textContent = t('ui', 'unassigned_show_hidden', { count: hiddenCount });
    unUnhide.hidden = hiddenCount <= 0;
    unBody.hidden = !(unExpanded && rows.length);
    const sig = JSON.stringify(rows.map(r => [r.key, r.label, r.where, r.si, r.pid]));
    if (sig === unSig || dragging) return;
    unSig = sig;
    unBody.replaceChildren(...rows.map(unassignedRow));
  }

  // ── daemon polling (DbusWrapper: GetSettings / GetStatus every second) ───
  async function pollDaemon() {
    try { updateSettings(await dbusJSON('Settings', 'GetSettings')); } catch { /* daemon away */ }
    try { updateStatus(await dbusJSON('Status', 'GetStatus')); } catch { /* keep last */ }
  }
  handlers.status = st => { if (visible) updateStatus(st); };
  handlers.settings = d => {
    if (d?.name === 'profile') bar.setActive(d.value);
    if (d && ['aux_enabled', 'output_channel_visible', 'streamer_mode', 'hidden_channels', 'chatmix_channels',
      'ducking_enabled', 'ducking_amount_db'].includes(d.name)) {
      gs[d.name] = d.value;
      if (d.name.startsWith('ducking_')) refreshDucking();
    }
  };

  // ── initial state ────────────────────────────────────────────────────────
  await bar.refresh();
  const hidden = new Set(gs.hidden_channels || []);
  applyAux(!!gs.aux_enabled);
  applyOutput(gs.output_channel_visible !== false);
  await applyStreamer(!!gs.streamer_mode);
  for (const ch of hidden) applyChannel(ch, false);
  refreshChatmixToggles();
  refreshDucking();
  void hiddenOnce;

  let pollTimer = null, daemonTimer = null;
  // Nothing is asked while the window is closed to the tray; the page catches
  // up as soon as it is shown again.
  const refresh = () => { if (!document.hidden) pollDaemon().then(poll); };
  return {
    start() {
      if (pollTimer) return;
      pollDaemon().then(poll);
      pollTimer = setInterval(() => { if (!document.hidden) poll(); }, 500);
      daemonTimer = setInterval(() => { if (!document.hidden) pollDaemon(); }, 1000);
      document.addEventListener('visibilitychange', refresh);
      health.start();
    },
    stop() {
      clearInterval(pollTimer); clearInterval(daemonTimer);
      pollTimer = daemonTimer = null;
      document.removeEventListener('visibilitychange', refresh);
      health.stop();
      hideTip();
    },
  };
}
