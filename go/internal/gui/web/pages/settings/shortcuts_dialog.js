// DeviceShortcutsDialog (gui/device_shortcuts_dialog.py): for each channel,
// the devices a shortcut goes through, their order, and the key.
import { modal, btn, copyText, loadCSS } from './common.js';

loadCSS('pages/settings/shortcuts_dialog.css');

const CHANNELS = ['micro', 'game', 'chat', 'media', 'aux', 'output'];

// ── keys, as Qt's portable text ─────────────────────────────────────────────

// F13 to F24 reach most Linux desktops under other names. The browser tells
// the key's place: "F16" with a key that is not "F16".
const RENAMED = {
  F13: 'Tools', F14: 'Launch (5)', F15: 'Launch (6)', F16: 'Launch (7)', F17: 'Launch (8)', F18: 'Launch (9)',
  F20: 'Microphone Mute', F21: 'Touchpad Toggle', F22: 'Touchpad On', F23: 'Touchpad Off',
};
const NAMED = {
  ' ': 'Space', Enter: 'Return', Home: 'Home', End: 'End', ArrowUp: 'Up', ArrowDown: 'Down', ArrowLeft: 'Left',
  ArrowRight: 'Right', PageUp: 'PgUp', PageDown: 'PgDown', Insert: 'Ins', Delete: 'Del', Tab: 'Tab',
  Backspace: 'Backspace', MicrophoneToggle: 'Microphone Mute', MicrophoneVolumeMute: 'Microphone Mute',
};
const MODIFIERS = ['Control', 'Alt', 'AltGraph', 'Shift', 'Meta', 'OS', 'Super', 'Hyper', 'CapsLock', 'NumLock', 'Dead', 'Process'];

// "" while only modifiers are held.
export function keyText(e) {
  if (MODIFIERS.includes(e.key)) return '';
  let key;
  if (/^F\d+$/.test(e.key)) key = e.key;
  else if (/^F(1[3-9]|2[0-4])$/.test(e.code)) key = RENAMED[e.code] || e.code;
  else if (NAMED[e.key]) key = NAMED[e.key];
  else if ([...e.key].length === 1) key = e.key.toUpperCase();
  else return '';
  const held = [['Meta', e.metaKey], ['Ctrl', e.ctrlKey], ['Alt', e.altKey], ['Shift', e.shiftKey]];
  return [...held.filter(([, on]) => on).map(([name]) => name), ...(e.location === 3 && !/^F\d/.test(key) ? ['Num'] : []), key].join('+');
}

// ── the dialog ──────────────────────────────────────────────────────────────

let open = false;
let listening = false;
let onKeysChanged = null;

export async function openShortcutsDialog(asm) {
  if (open) return;
  open = true;
  try { await run(asm); } finally { open = false; }
}

async function run(asm) {
  const { h, t } = asm;
  const tr = (key, ...args) => args.reduce((s, a, i) => s.replace(`{${i}}`, a), t('ui', key));
  const nameOf = ch => tr(ch === 'micro' ? 'mic' : ch);
  const state = await asm.api('shortcuts.get');
  const draft = state.config;
  const saved = structuredClone(state.config);
  let triggers = state.triggers;
  let channel = null;
  let items = []; // {id, label, on}
  let selected = -1;
  let turn = 0; // of the lists asked for, the last one counts

  const m = modal({ title: tr('device_shortcuts'), className: 'sc-dialog' });
  const tabs = CHANNELS.map(ch => h('button', { class: 'sc-tab', role: 'tab', onclick: () => show(ch) }, nameOf(ch)));
  const list = h('div', { class: 'sc-list', role: 'listbox', tabindex: 0, 'aria-label': tr('devices') });
  const tool = (icon, name, fn) => {
    const b = btn(icon, fn);
    b.title = tr(name);
    b.setAttribute('aria-label', tr(name));
    return b;
  };
  const key = h('input', { type: 'text', class: 'sc-key', readonly: true, 'aria-label': tr('device_cycle_key') });
  const clearKey = btn('✕', () => setKey(''));
  const configure = btn(tr('device_cycle_configure'), async () => {
    if (!await asm.api('shortcuts.configure').catch(() => false)) error.textContent = tr('clips_shortcut_no_editor');
  });
  const direct = h('input', { type: 'checkbox', onchange: () => describe() });
  const directRow = h('label', { class: 'sc-row' }, direct, tr('device_cycle_hyprland'));
  if (!state.hyprland) directRow.style.display = 'none';
  const active = h('div', { class: 'asm-dlg-text' });
  const command = h('div', { class: 'sc-command' });
  const copy = btn(tr('copy_command'), async () => {
    if (await copyText(command.textContent)) copy.textContent = tr('copy_cmd_done');
  });
  const error = h('div', { class: 'asm-dlg-status', role: 'alert' });
  const save = btn(tr('theme_save'), onSave, 'accent');
  m.body.append(
    h('div', { class: 'sc-tabs', role: 'tablist' }, tabs),
    h('div', { class: 'asm-dlg-text' }, tr('device_cycle_hint')),
    h('div', { class: 'sc-row top' }, list, h('div', { class: 'sc-tools' },
      tool('↑', 'device_cycle_up', () => move(-1)), tool('↓', 'device_cycle_down', () => move(1)),
      tool('↻', 'device_cycle_refresh', () => show(channel)))),
    h('div', { class: 'sc-row' }, h('span', {}, tr('device_cycle_key')), key, clearKey, configure),
    directRow, active,
    h('div', { class: 'sc-row' }, command, copy),
    error,
    h('div', { class: 'asm-dlg-buttons' }, btn(tr('device_cycle_disable'), onClear), h('div', { class: 'stretch' }),
      btn(tr('theme_cancel'), () => m.close()), save),
  );

  function remember() {
    if (!channel) return;
    const devices = items.filter(i => i.on).map(i => i.id);
    if (!devices.length && !key.value) { delete draft[channel]; return; }
    draft[channel] = { devices, key: key.value };
    // Another desktop leaves Hyprland's choice alone.
    if (state.hyprland ? direct.checked : key.value && saved[channel]?.hyprland) draft[channel].hyprland = true;
  }

  function describe() {
    const now = triggers[channel];
    let text;
    if (state.hyprland && direct.checked) {
      const there = saved[channel]?.hyprland && now === key.value;
      text = there ? tr('device_cycle_hyprland_active', now) : tr('device_cycle_hyprland_hint');
    } else if (now) text = tr('device_cycle_active', now);
    else text = tr(saved[channel]?.key && key.value ? 'device_cycle_fallback' : 'device_cycle_request');
    active.textContent = text;
  }

  function onKeys(view) {
    triggers = view.triggers;
    configure.style.display = view.configurable ? '' : 'none';
    describe();
  }

  function setKey(text) {
    key.value = text;
    describe();
  }

  key.addEventListener('keydown', e => {
    const bare = !e.ctrlKey && !e.altKey && !e.metaKey;
    if (bare && (e.key === 'Tab' || e.key === 'Escape')) return; // to leave the field, and the dialog
    e.preventDefault();
    e.stopPropagation();
    if (bare && (e.key === 'Backspace' || e.key === 'Delete')) setKey('');
    else if (keyText(e)) setKey(keyText(e));
  });

  function draw() {
    list.replaceChildren(...items.map((item, i) => {
      const box = h('input', { type: 'checkbox', tabindex: -1, onchange: () => { item.on = box.checked; } });
      box.checked = item.on;
      const row = h('div', {
        class: 'sc-device' + (i === selected ? ' selected' : ''), role: 'option', 'aria-selected': String(i === selected),
        draggable: 'true', title: item.label,
        onclick: () => { selected = i; mark(); },
        ondragstart: e => { selected = i; mark(); row.classList.add('dragged'); e.dataTransfer.setData('text/plain', ''); e.dataTransfer.effectAllowed = 'move'; },
        ondragend: () => row.classList.remove('dragged'),
        ondragover: e => e.preventDefault(),
        ondrop: e => { e.preventDefault(); if (selected >= 0) move(i - selected); },
      }, box, h('span', {}, item.label));
      return row;
    }));
  }

  function mark() {
    [...list.children].forEach((row, i) => {
      row.classList.toggle('selected', i === selected);
      row.setAttribute('aria-selected', String(i === selected));
    });
    list.children[selected]?.scrollIntoView({ block: 'nearest' });
  }

  function move(step) {
    const to = selected + step;
    if (selected < 0 || to < 0 || to >= items.length) return;
    items.splice(to, 0, items.splice(selected, 1)[0]);
    selected = to;
    draw();
    mark();
  }

  list.addEventListener('keydown', e => {
    const step = { ArrowUp: -1, ArrowDown: 1 }[e.key];
    if (step && e.altKey) move(step);
    else if (step) { selected = Math.max(0, Math.min(items.length - 1, selected + step)); mark(); }
    else if (e.key === ' ' && items[selected]) { items[selected].on = !items[selected].on; draw(); }
    else return;
    e.preventDefault();
  });

  async function show(ch) {
    remember();
    const mine = ++turn;
    channel = null; // nothing to remember before the list is there
    tabs.forEach((tab, i) => tab.setAttribute('aria-selected', String(CHANNELS[i] === ch)));
    const cfg = draft[ch] || { devices: [], key: '' };
    error.textContent = '';
    let found = { available: [], chosen: cfg.devices };
    try {
      found = await asm.api('shortcuts.options', { channel: ch, devices: cfg.devices });
      if (mine === turn && !found.available.length) error.textContent = tr('device_cycle_empty');
    } catch {
      if (mine === turn) error.textContent = tr('device_cycle_load_error');
    }
    if (mine !== turn || m.closed) return;
    channel = ch;
    const labels = new Map(found.available.map(d => [d.id, d.label || tr('headset_output')]));
    // Devices that are unplugged keep their place in the list.
    items = [...new Set([...found.chosen, ...labels.keys()])].map(id => ({
      id, on: found.chosen.includes(id), label: labels.get(id) ?? tr('device_cycle_offline', id || tr('headset_output')),
    }));
    selected = -1;
    direct.checked = !!cfg.hyprland;
    key.value = cfg.key;
    command.textContent = `asm-cli cycle ${ch}`;
    copy.textContent = tr('copy_command');
    draw();
    describe();
  }

  function onClear() {
    items.forEach(i => { i.on = false; });
    direct.checked = false;
    error.textContent = '';
    setKey('');
    draw();
  }

  async function onSave() {
    remember();
    const config = Object.fromEntries(CHANNELS.filter(ch => draft[ch]).map(ch => [ch, draft[ch]]));
    const keyless = CHANNELS.find(ch => config[ch]?.hyprland && !config[ch].key);
    save.disabled = true;
    let r;
    try {
      r = keyless ? { channel: keyless, error: tr('device_cycle_hyprland_choose') } : await asm.api('shortcuts.save', { config });
    } catch (e) { r = { error: e.message }; }
    save.disabled = false;
    if (r.ok) { m.close(true); return; }
    if (r.channel && r.channel !== channel) await show(r.channel);
    error.textContent = r.error;
  }

  onKeysChanged = onKeys;
  if (!listening) asm.on('shortcuts', view => onKeysChanged?.(view));
  listening = true;
  onKeys(state);
  await show('micro');
  await m.done;
  onKeysChanged = null;
}
