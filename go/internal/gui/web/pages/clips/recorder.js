// clips_page.ClipsPage: the recorder (Start/Save, settings behind a gear)
// above the clip library. The capture itself runs in the asm-gui backend
// (clips.Recorder); this view draws its State and sends the user's actions.

import { askText, asm, dragFiles, messageBox, pyFixed, tr } from './util.js';
import { confirmAndRemove } from './remove.js';
import { openEditor } from './editor.js';

// The fallbacks of the status keys the backend may set.
const STATUS_FALLBACK = {
  clips_starting: 'Starting capture…',
  clips_source_forgotten: 'You will be asked what to capture when you start again.',
  clips_not_ready: 'Nothing buffered yet — give the capture a few seconds.',
  clips_shortcut_idle: 'Shortcut pressed, but capture is off — start it first.',
  clips_shortcut_no_editor: 'Your desktop did not offer a shortcut editor.',
  clips_deleted: 'Deleted {n}.',
  clips_delete_failed: '{n} could not be deleted — see the log.',
  clips_rename_invalid: 'That name cannot be used.',
  clips_rename_taken: 'A clip with that name already exists.',
  clips_rename_failed: 'Could not rename that clip.',
};

// _update_status / _on_save: the line under the actions.
export function statusText(st) {
  const s = st.status || { kind: 'idle' };
  switch (s.kind) {
    case 'error': return '⚠ ' + s.arg;
    case 'idle': return tr('clips_idle', 'Capture is off.');
    case 'key': {
      const text = tr(s.key, STATUS_FALLBACK[s.key] || s.key).replace('{n}', s.arg ?? '').replace('{name}', s.arg ?? '');
      return (s.warn ? '⚠ ' : '') + text;
    }
    case 'saved': {
      const rate = s.fps ? `  (${pyFixed(s.fps)} fps)` : '';
      return tr('clips_saved', 'Saved:') + ` ${s.name}${rate}`;
    }
    case 'live': {
      const l = st.live;
      if (!l) return tr('clips_idle', 'Capture is off.');
      const parts = [tr('clips_buffered', 'Buffered:') + ` ${pyFixed(l.ready)}s`];
      if (l.fps) {
        let text = `${pyFixed(l.fps)} fps` + (l.where ? ` (${l.where})` : '');
        if (l.buffered_fps && Math.abs(l.buffered_fps - l.fps) > Math.max(2.0, l.fps * 0.15)) {
          text += '  ' + tr('clips_clip_fps', 'clip: {n} fps').replace('{n}', pyFixed(l.buffered_fps));
        }
        parts.push(text);
      }
      if (l.game) parts.push(tr('clips_game', 'Game:') + ` ${l.game}`);
      if (l.tracks?.length) parts.push(tr('clips_tracks', 'Tracks:') + ' ' + l.tracks.join(', '));
      return parts.join('    ');
    }
  }
  return '';
}

export class RecorderView {
  constructor(onDisabled) {
    const A = asm(), { h } = A;
    this.onDisabled = onDisabled;
    this.state = null;
    this.libraryVersion = -1;
    this.items = [];
    this.selected = new Set();
    this.anchor = null;
    this.hooks = false;

    // ── title row: name and the on/off switch ──
    this.powerLbl = h('span', { class: 'clips-power-lbl' }, tr('clips_power_on', 'On'));
    this.power = A.toggle(true, on => this.powerToggled(on));
    this.power.title = tr('clips_power_tooltip',
      'Turn Clips off. The recording stops and the tab goes back to the start screen — your saved clips and the ' +
      'packages it uses are left alone.');
    const header = h('div', { class: 'clips-row' },
      h('div', { class: 'hs-section-title' }, tr('clips', 'Clips')), h('div', { class: 'clips-stretch' }),
      this.powerLbl, this.power);
    const hint = h('div', { class: 'clips-hint' }, tr('clips_hint',
      'Keeps the last seconds of your screen buffered in memory. Press Save to write what already happened — ' +
      'no need to start recording first.'));

    // ── actions ──
    this.toggleBtn = h('button', { class: 'accent', onclick: () => A.api('clips.toggle').then(s => this.apply(s)) },
      tr('clips_start', 'Start capture'));
    this.saveBtn = h('button', { disabled: true, onclick: () => A.api('clips.save').then(s => this.apply(s)) },
      tr('clips_save', 'Save last seconds'));
    this.sourceBtn = h('button', {
      title: tr('clips_source_hint', 'Ask again which screen or window to record. The picker is shown once and ' +
        'the answer is remembered, so this is the way to change it.'),
      onclick: () => A.api('clips.change_source').then(s => this.apply(s)),
    }, tr('clips_change_source', 'Change source…'));
    this.gearBtn = h('button', { class: 'clips-gear', title: tr('clips_settings', 'Capture settings'),
      onclick: e => { e.stopPropagation(); this.toggleSettings(); } }, '⚙');
    const folderBtn = h('button', { onclick: () => A.api('clips.folder.open') }, tr('clips_open_folder', 'Open folder'));
    const uninstallBtn = h('button', {
      title: tr('clips_uninstall_tooltip', 'Switch Clips off and optionally remove the packages it installed. ' +
        'Your saved clips are left alone.'),
      onclick: () => this.uninstall(),
    }, tr('clips_uninstall', 'Uninstall'));
    this.settings = this.buildSettings();
    const actions = h('div', { class: 'clips-row' }, this.toggleBtn, this.saveBtn, this.sourceBtn,
      h('div', { class: 'clips-gear-wrap' }, this.gearBtn, this.settings), folderBtn,
      h('div', { class: 'clips-stretch' }), uninstallBtn);
    document.addEventListener('click', e => {
      if (!this.settings.hidden && !this.settings.contains(e.target)) this.settings.hidden = true;
    });

    this.status = h('div', { class: 'clips-status' });

    // ── library ──
    this.selectAllBtn = h('button', { onclick: () => this.selectAll() }, tr('clips_select_all', 'Select all'));
    this.selectNoneBtn = h('button', { onclick: () => this.selectNone() }, tr('clips_select_none', 'Deselect all'));
    this.renameBtn = h('button', { onclick: () => this.rename() }, tr('clips_rename', 'Rename'));
    this.deleteBtn = h('button', { onclick: () => this.del() }, tr('clips_delete', 'Delete'));
    this.selectionLbl = h('span', { class: 'muted' });
    this.grid = h('div', { class: 'clips-grid', tabindex: '0' });
    this.grid.addEventListener('keydown', e => {
      if (e.key === 'Delete') { e.preventDefault(); this.del(); }
      else if (e.key === 'a' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); this.selectAll(); }
      else if (e.key === 'Enter' && this.selected.size === 1) this.open([...this.selected][0]);
    });
    this.grid.addEventListener('click', e => { if (e.target === this.grid) { this.selected.clear(); this.drawSelection(); } });
    this.grid.addEventListener('contextmenu', e => { if (e.target === this.grid) { e.preventDefault(); this.contextMenu(e, null); } });
    this.empty = h('div', { class: 'clips-hint' }, tr('clips_empty',
      'No clips yet. Start the capture, then press Save (or the shortcut) after something worth keeping happens.'));
    this.openHint = h('div', { class: 'clips-hint small' }, tr('clips_open_hint',
      'Double-click a clip to open it — the last seconds are already selected, and Export writes an MP4 you can ' +
      'post anywhere. Dragging a card straight out gives the original recording, which Discord uploads but cannot play.'));

    this.el = h('div', { class: 'clips-recorder' }, header, hint, actions, this.status,
      h('div', { class: 'clips-row' }, this.selectAllBtn, this.selectNoneBtn, this.renameBtn, this.deleteBtn, this.selectionLbl),
      this.grid, this.empty, this.openHint);
  }

  // ── settings popup (the gear) ──
  buildSettings() {
    const A = asm(), { h } = A;
    const row = (key, fb, ...widgets) => h('div', { class: 'clips-set-row' }, h('label', {}, tr(key, fb)), ...widgets);
    this.seconds = h('input', { type: 'number', min: '5', max: '300', step: '1', value: '30', class: 'clips-seconds' });
    this.seconds.addEventListener('change', () => {
      const n = Math.min(300, Math.max(5, Math.round(+this.seconds.value || 30)));
      this.seconds.value = n;
      A.api('clips.seconds', { n }).then(s => this.apply(s));
    });
    this.fps = h('select', { title: tr('clips_fps_hint', 'The most this will record. The screen is only captured when ' +
      'it changes, so the real rate is usually lower — a clip can be set to an exact rate when you export it.') });
    this.fps.addEventListener('change', () => A.api('clips.fps', { fps: +this.fps.value }).then(s => this.apply(s)));
    this.sourceKind = h('select', { title: tr('clips_source_kind_hint', 'A window keeps everything else off the ' +
      'recording, but the choice is tied to that one window: it ends when the window does, and the next game is a ' +
      'different window. A screen keeps working across games.') },
      h('option', { value: '0' }, tr('clips_source_screen', 'Whole screen')),
      h('option', { value: '1' }, tr('clips_source_window', 'A single window')));
    this.sourceKind.addEventListener('change', () =>
      A.api('clips.source_kind', { window: this.sourceKind.value === '1' }).then(s => this.apply(s)));
    this.folderLbl = h('span', { class: 'clips-folder muted' });
    const changeFolder = h('button', { title: tr('clips_folder_hint', 'Choose where clips are saved. Clips already ' +
      'recorded stay where they are — only new ones go to the new folder.'), onclick: () => this.changeFolder() },
    tr('clips_change_folder', 'Change…'));
    this.resetFolder = h('button', { onclick: () => this.setFolder(null) }, tr('clips_reset_folder', 'Default'));
    this.shortcutLbl = h('span', { class: 'muted' });
    this.shortcutBtn = h('button', { disabled: true, onclick: () => A.api('clips.configure_shortcut').then(s => this.apply(s)) },
      tr('clips_change_shortcut', 'Change…'));
    this.autostart = h('input', { type: 'checkbox' });
    this.autostart.addEventListener('change', () =>
      A.api('clips.autostart', { on: this.autostart.checked }).then(s => this.apply(s)));
    const auto = h('label', { class: 'clips-check', title: tr('clips_autostart_hint', 'Starts the buffer when a game ' +
      'starts playing audio and stops it when the game is gone — a capture nothing is using costs CPU and battery ' +
      'for a recording no one will ask for.') }, this.autostart, ' ',
    tr('clips_autostart', 'Capture automatically while a game is running'));
    const box = h('div', { class: 'clips-settings' },
      row('clips_length', 'Length:', this.seconds, h('span', {}, ' s')),
      row('clips_fps', 'Frame rate:', this.fps),
      row('clips_source', 'Capture:', this.sourceKind),
      row('clips_folder', 'Folder:', this.folderLbl, changeFolder, this.resetFolder),
      row('clips_shortcut', 'Shortcut:', this.shortcutLbl, this.shortcutBtn),
      auto);
    box.hidden = true;
    box.addEventListener('click', e => e.stopPropagation());
    return box;
  }

  // The popover opens under the gear, shifted left as far as it must to
  // stay inside the window (its 420 px run past the edge of a narrow one).
  toggleSettings() {
    const box = this.settings;
    box.hidden = !box.hidden;
    if (box.hidden) return;
    box.style.left = '0px';
    const over = box.getBoundingClientRect().right - (document.documentElement.clientWidth - 8);
    if (over > 0) box.style.left = `${-over}px`;
  }

  async load() {
    const A = asm();
    const p = await A.api('clips.page');
    this.hooks = p.hooks;
    this.fps.replaceChildren(...p.fps.map(v => A.h('option', { value: String(v) }, `${v} fps`)));
    this.sourceKind.value = p.window ? '1' : '0';
    this.autostart.checked = p.autostart;
    this.showFolder(p.folder);
    this.apply(p.state);
  }

  // A State from the backend (the reply to an action, or a "clips" event).
  apply(st) {
    if (!st || typeof st !== 'object' || !('capturing' in st)) return;
    this.state = st;
    this.toggleBtn.textContent = st.capturing || st.starting ? tr('clips_stop', 'Stop capture') : tr('clips_start', 'Start capture');
    this.toggleBtn.disabled = st.starting;
    this.saveBtn.disabled = !st.capturing;
    if (document.activeElement !== this.seconds) this.seconds.value = st.seconds;
    if (st.capture_fps) this.fps.value = String(st.capture_fps);
    if (st.shortcut) this.shortcutLbl.textContent = st.shortcut;
    else if (st.shortcut_exists && st.shortcut_available) {
      this.shortcutLbl.textContent = tr('clips_shortcut_pending', 'Shortcut registered — see your system shortcut settings.');
    } else {
      this.shortcutLbl.textContent = tr('clips_shortcut_none',
        'No global shortcut — this desktop does not offer the GlobalShortcuts portal.');
    }
    this.shortcutBtn.disabled = !(st.shortcut_exists && st.shortcut_available);
    this.status.textContent = statusText(st);
    if (st.library_version !== this.libraryVersion) {
      this.libraryVersion = st.library_version;
      this.refreshClips();
    }
  }

  setStatus(key, arg, warn = false) {
    return asm().api('clips.status', { kind: 'key', key, arg: arg == null ? '' : String(arg), warn }).then(s => this.apply(s));
  }

  showFolder(f) {
    // Left-to-right marks: the label is right-to-left so a long path loses
    // its start to the ellipsis, which would also move the leading / to the end.
    this.folderLbl.textContent = `\u200e${f.current}\u200e`;
    this.folderLbl.title = f.current;
    this.resetFolder.hidden = !f.configured;
  }

  async changeFolder() {
    const A = asm();
    const title = tr('clips_pick_folder', 'Where should clips be saved?');
    let r = await A.api('clips.folder.pick', { title });
    let chosen = r.path;
    if (r.error) {
      // No FileChooser portal: ask for the path as text.
      chosen = await askText(title, tr('clips_folder', 'Folder:'), this.folderLbl.title);
    }
    if (!chosen) return;
    await this.setFolder(chosen);
  }

  async setFolder(path) {
    const r = await asm().api('clips.folder.set', { path });
    if (r.unwritable) {
      await messageBox({ title: tr('clips_folder_unwritable_title', 'Cannot write there'),
        text: tr('clips_folder_unwritable', 'ASM cannot write to that folder, so clips would fail to save. Pick another one.'),
        buttons: [{ label: 'OK', value: true, accent: true }] });
      return;
    }
    if (r.save_failed) {
      await messageBox({ title: tr('clips_folder_save_failed_title', 'Not saved'),
        text: tr('clips_folder_save_failed', 'The new folder could not be saved to your settings.'),
        buttons: [{ label: 'OK', value: true, accent: true }] });
      return;
    }
    this.showFolder(r.folder);
  }

  async powerToggled(on) {
    if (on) return;
    this.powerLbl.textContent = tr('clips_power_off', 'Off');
    await asm().api('clips.power_off');
    this.onDisabled();
  }

  async uninstall() {
    if (await confirmAndRemove()) this.onDisabled();
  }

  // ── library ──
  async refreshClips() {
    const A = asm(), { h } = A;
    const r = await A.api('clips.library');
    this.hooks = r.hooks;
    const scroll = this.grid.scrollTop;
    const paths = new Set(r.clips.map(c => c.path));
    for (const p of [...this.selected]) if (!paths.has(p)) this.selected.delete(p);
    this.items = r.clips;
    this.grid.replaceChildren(...r.clips.map(c => this.card(c, h)));
    this.grid.hidden = !r.clips.length;
    this.empty.hidden = !!r.clips.length;
    this.openHint.hidden = !r.clips.length;
    this.drawSelection();
    this.grid.scrollTop = scroll;
  }

  card(c, h) {
    const img = h('img', { class: 'clips-thumb', alt: '', draggable: 'false' });
    const ph = h('div', { class: 'clips-thumb placeholder-thumb' }, '▶');
    img.hidden = true;
    img.onload = () => { img.hidden = false; ph.hidden = true; };
    if (this.hooks) img.src = c.thumb;
    else asm().api('clips.thumb_data', { path: c.path }).then(d => { if (d) img.src = d; }).catch(() => {});
    const title = h('div', { class: 'clips-card-title' + (c.untitled ? ' untitled' : '') },
      c.untitled ? tr('clips_untitled', 'Clip') : c.title);
    const el = h('div', { class: 'clips-card', draggable: 'true', title: c.name },
      ph, img, title, h('div', { class: 'clips-card-caption' }, c.caption));
    el.dataset.path = c.path;
    el.addEventListener('click', e => this.clickCard(c.path, e));
    el.addEventListener('dblclick', () => this.open(c.path));
    el.addEventListener('contextmenu', e => {
      e.preventDefault();
      if (!this.selected.has(c.path)) { this.selected = new Set([c.path]); this.anchor = c.path; this.drawSelection(); }
      this.contextMenu(e, c.path);
    });
    // ClipGrid.mimeData: the recordings themselves, as text/uri-list.
    el.addEventListener('dragstart', e => {
      if (!this.selected.has(c.path)) { this.selected = new Set([c.path]); this.drawSelection(); }
      const chosen = this.items.filter(i => this.selected.has(i.path));
      if (!dragFiles(e, chosen) && !img.hidden) e.dataTransfer.setDragImage(img, 40, 22);
    });
    return el;
  }

  clickCard(path, e) {
    this.grid.focus();
    if (e.shiftKey && this.anchor) {
      const order = this.items.map(i => i.path);
      const [a, b] = [order.indexOf(this.anchor), order.indexOf(path)].sort((x, y) => x - y);
      if (!(e.ctrlKey || e.metaKey)) this.selected.clear();
      order.slice(a, b + 1).forEach(p => this.selected.add(p));
    } else if (e.ctrlKey || e.metaKey) {
      if (this.selected.has(path)) this.selected.delete(path); else this.selected.add(path);
      this.anchor = path;
    } else {
      this.selected = new Set([path]);
      this.anchor = path;
    }
    this.drawSelection();
  }

  drawSelection() {
    for (const el of this.grid.children) el.classList.toggle('selected', this.selected.has(el.dataset.path));
    const count = this.selected.size;
    this.deleteBtn.disabled = count === 0;
    this.renameBtn.disabled = count !== 1;
    this.selectAllBtn.disabled = this.items.length === 0;
    this.selectNoneBtn.disabled = count === 0;
    this.selectionLbl.textContent = count === 0 ? '' : tr('clips_selected', '{n} selected').replace('{n}', String(count));
  }

  selectAll() { this.selected = new Set(this.items.map(i => i.path)); this.drawSelection(); this.grid.focus(); }
  selectNone() { this.selected.clear(); this.drawSelection(); this.grid.focus(); }

  selectedClips() { return this.items.filter(i => this.selected.has(i.path)); }

  async contextMenu(e) {
    const A = asm(), { h } = A;
    document.querySelector('.clips-menu')?.remove();
    const FB = { clips_open_folder: 'Open folder', clips_open: 'Open', clips_rename_menu: 'Rename…',
      clips_delete_one_menu: 'Delete', clips_delete_many_menu: 'Delete {n} clips' };
    const actions = await A.api('clips.context_actions', { n: this.selected.size });
    const handlers = {
      open: () => this.open(this.selectedClips()[0].path),
      rename: () => this.rename(),
      delete: () => this.del(),
      folder: () => A.api('clips.folder.open'),
    };
    const menu = h('div', { class: 'clips-menu' }, actions.map(a => (a.name
      ? h('button', { disabled: !a.enabled, onclick: () => { menu.remove(); handlers[a.name](); } },
        tr(a.key, FB[a.key] || a.key).replace('{n}', String(a.n ?? '')))
      : h('hr'))));
    menu.style.left = e.clientX + 'px';
    menu.style.top = e.clientY + 'px';
    document.body.append(menu);
    const r = menu.getBoundingClientRect();
    if (r.right > innerWidth) menu.style.left = Math.max(0, innerWidth - r.width - 4) + 'px';
    if (r.bottom > innerHeight) menu.style.top = Math.max(0, innerHeight - r.height - 4) + 'px';
    const close = ev => {
      if (ev.type === 'keydown' && ev.key !== 'Escape') return;
      if (ev.type === 'mousedown' && menu.contains(ev.target)) return;
      menu.remove();
      document.removeEventListener('mousedown', close, true);
      document.removeEventListener('keydown', close, true);
    };
    document.addEventListener('mousedown', close, true);
    document.addEventListener('keydown', close, true);
  }

  async del() {
    const chosen = this.selectedClips();
    if (!chosen.length) return;
    const question = chosen.length === 1
      ? tr('clips_delete_one', 'Delete “{name}”?').replace('{name}', chosen[0].name)
      : tr('clips_delete_many', 'Delete {n} clips?').replace('{n}', String(chosen.length));
    const ok = await messageBox({ title: tr('clips_delete', 'Delete'),
      text: question + '\n\n' + tr('clips_delete_trash', 'They go to your system trash, so this can be undone there.'),
      buttons: [{ label: 'Yes', value: true }, { label: 'No', value: false, accent: true }] });
    if (ok !== true) return;
    const r = await asm().api('clips.delete', { paths: chosen.map(c => c.path) });
    await this.refreshClips();
    if (r.failed) await this.setStatus('clips_delete_failed', r.failed, true);
    else await this.setStatus('clips_deleted', r.gone);
  }

  async rename() {
    const chosen = this.selectedClips();
    if (chosen.length !== 1) return;
    const clip = chosen[0];
    const stem = clip.name.includes('.') ? clip.name.slice(0, clip.name.lastIndexOf('.')) : clip.name;
    const value = await askText(tr('clips_rename', 'Rename'), tr('clips_rename_prompt', 'New name:'), stem);
    if (value == null) return;
    const r = await asm().api('clips.rename', { path: clip.path, stem: value });
    if (r.error) { await this.setStatus(r.error, '', true); return; }
    if (r.ok) {
      this.selected.delete(clip.path);
      if (r.path) this.selected.add(r.path);
      await this.refreshClips();
    }
  }

  open(path) {
    openEditor(path, () => this.refreshClips());
  }
}
