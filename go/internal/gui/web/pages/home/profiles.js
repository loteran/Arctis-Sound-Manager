// gui/profile_bar.py: "Profiles :" chips, update / save buttons, the
// Channels visibility menu and the Streamer mode switch.
//
// cb: {apply(name), toggleAux(on), toggleOutput(on), toggleStreamer(on),
//      toggleChannel(channel, on), gamepad() → is one plugged in,
//      settings() → general dict}

import { popupMenu } from './pick.js';

// Menu order = the cards' order on the page.
const CHANNEL_ROWS = [['master', 'master'], ['mic', 'mic'], ['game', 'game'], ['aux', 'aux_channel'],
  ['media', 'media'], ['chat', 'chat'], ['output', 'output_channel']];

export function profileBar(asm, cb) {
  const { h, t, api, toggle } = asm;
  const el = h('div', { class: 'profile-bar' });
  let streamer = null, updateBtn = null, chips = {};

  async function refresh() {
    let data = { profiles: [], active: null };
    try { data = await api('home.profiles'); } catch (e) { console.error(e); }
    const gs = await cb.settings();
    el.replaceChildren();
    chips = {};
    el.append(h('span', { class: 'pb-label' }, t('ui', 'profiles_label') + ' :'));
    if (!data.profiles.length) {
      el.append(h('span', { class: 'pb-label pb-hint' }, t('ui', 'no_profiles_yet')));
    } else {
      for (const name of data.profiles) {
        const chip = h('button', { class: 'pb-chip' + (name === data.active ? ' active' : '') }, name);
        chip.addEventListener('click', () => { setActive(name); cb.apply(name); });
        chip.addEventListener('contextmenu', ev => {
          ev.preventDefault();
          chipMenu(name, ev.clientX, ev.clientY);
        });
        el.append(chip);
        chips[name] = chip;
      }
    }
    updateBtn = null;
    if (data.active && data.profiles.includes(data.active)) {
      updateBtn = h('button', { class: 'pb-dashed' }, '↺  ' + t('ui', 'update_profile'));
      updateBtn.addEventListener('click', onUpdate);
      el.append(updateBtn);
    }
    const add = h('button', { class: 'pb-dashed' }, '＋  ' + t('ui', 'save_current_settings'));
    add.addEventListener('click', onAdd);
    el.append(add);

    const chBtn = h('button', { class: 'pb-dashed' }, t('ui', 'channels_visibility') + '  ▾');
    chBtn.addEventListener('click', () => {
      const r = chBtn.getBoundingClientRect();
      channelsMenu(r.left, r.bottom);
    });
    el.append(chBtn);

    const tip = t('ui', 'streamer_mode_tooltip');
    el.append(h('span', { class: 'pb-label pb-streamer', title: tip }, t('ui', 'streamer_mode')));
    streamer = toggle(!!gs.streamer_mode, on => cb.toggleStreamer(on));
    streamer.classList.add('pb-toggle');
    streamer.title = tip;
    el.append(streamer);
  }

  async function chipMenu(name, x, y) {
    popupMenu(asm, x, y, [...await outputItems(name), { label: t('ui', 'delete'), onclick: async () => {
      await api('home.profile_delete', { name });
      refresh();
    } }]);
  }

  // A profile per output device: ties this one to the output playing now, or
  // makes it the one for outputs without any; then the feature's switches.
  async function outputItems(name) {
    let cfg;
    try { cfg = await api('home.profile_outputs'); } catch { return []; }   // not in every backend
    const item = (label, checked, change, disabled = false) => ({ label, checked, disabled,
      onclick: () => api('home.profile_outputs_set', change).catch(e => asm.toast(e.message)) });
    const items = [];
    if (cfg.output) {
      const mine = cfg.outputs[cfg.output.key]?.profile === name;
      items.push(item(t('ui', 'output_profile_use_for').replace('{output}', () => cfg.output.label), mine,
        { output: cfg.output, profile: mine ? null : name }));
    }
    const fallback = cfg.fallback === name;
    items.push(item(t('ui', 'output_profile_fallback'), fallback, { fallback: fallback ? null : name }));
    const used = Object.values(cfg.outputs).filter(o => o.profile === name).map(o => o.label);
    if (used.length) {
      items.push({ label: t('ui', 'output_profile_used_for').replace('{outputs}', () => used.join(', ')),
        checked: false, disabled: true });
    }
    items.push({ separator: true },
      item(t('ui', 'output_profile_enabled'), cfg.enabled, { enabled: !cfg.enabled }),
      item(t('ui', 'output_profile_volumes'), cfg.include_volumes, { include_volumes: !cfg.include_volumes }, !cfg.enabled),
      { separator: true });
    return items;
  }

  async function channelsMenu(x, y) {
    const gs = await cb.settings();
    const hidden = new Set(gs.hidden_channels || []);
    const rows = [...CHANNEL_ROWS];
    if (cb.gamepad() || hidden.has('gamepad')) rows.push(['gamepad', 'gamepad']);
    const items = rows.map(([channel, key]) => {
      const box = h('input', { type: 'checkbox' });
      if (channel === 'aux') {
        box.checked = !!gs.aux_enabled;
        box.addEventListener('change', () => cb.toggleAux(box.checked));
      } else if (channel === 'output') {
        box.checked = gs.output_channel_visible !== false;
        box.addEventListener('change', () => cb.toggleOutput(box.checked));
      } else {
        box.checked = !hidden.has(channel);
        box.addEventListener('change', () => cb.toggleChannel(channel, box.checked));
      }
      return { widget: h('label', { class: 'pb-check' }, box, t('ui', key)) };
    });
    popupMenu(asm, x, y, items);
  }

  function setActive(name) {
    for (const [n, chip] of Object.entries(chips)) chip.classList.toggle('active', n === name);
  }

  async function onUpdate() {
    const ok = await api('home.profile_update');
    if (!ok || !updateBtn) return;
    const btn = updateBtn;
    btn.textContent = t('ui', 'profile_updated');
    btn.disabled = true;
    setTimeout(() => {
      btn.textContent = '↺  ' + t('ui', 'update_profile');
      btn.disabled = false;
    }, 1500);
  }

  // SaveProfileDialog
  function onAdd() {
    const name = h('input', { type: 'text', class: 'pb-name', placeholder: t('ui', 'profile_name_placeholder') });
    const check = (key, on) => {
      const box = h('input', { type: 'checkbox' });
      box.checked = on;
      return { box, row: h('label', { class: 'pb-dlg-check' }, box, t('ui', key)) };
    };
    const vol = check('include_volumes', true), sp = check('include_spatial_audio', true);
    const eq = check('include_eq_mode', true), out = check('include_output_devices', false);
    const back = h('div', { class: 'dialog-backdrop' });
    const close = () => back.remove();
    const save = async () => {
      if (!name.value.trim()) { name.focus(); return; }
      try {
        await api('home.profile_save', { name: name.value, volumes: vol.box.checked,
          spatial: sp.box.checked, eq_mode: eq.box.checked, output_devices: out.box.checked });
      } catch (e) { asm.toast(e.message); return; }
      close();
      refresh();
    };
    name.addEventListener('keydown', e => { if (e.key === 'Enter') save(); if (e.key === 'Escape') close(); });
    back.append(h('div', { class: 'dialog pb-dialog' },
      h('div', { class: 'pick-title' }, t('ui', 'save_profile')),
      h('div', { class: 'pb-desc' }, t('ui', 'save_profile_desc')),
      name, vol.row, sp.row, eq.row, out.row,
      h('div', { class: 'buttons' },
        h('button', { class: 'pb-save', onclick: save }, 'Save'),
        h('button', { class: 'pb-cancel', onclick: close }, t('ui', 'cancel')))));
    document.body.append(back);
    name.focus();
  }

  return {
    el, refresh, setActive,
    // set_streamer: reflect a change made elsewhere without echoing it.
    setStreamer(on) {
      if (streamer && streamer.input.checked !== !!on) streamer.input.checked = !!on;
    },
  };
}
