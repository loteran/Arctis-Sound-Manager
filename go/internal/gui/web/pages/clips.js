// Clips page (main_app's clips tab): the install screen until the capture
// runtime is present and Clips is switched on, the recorder after that
// (clips_install_page.ClipsInstallPage / clips_page.ClipsPage).

import { init, loadCSS, onClips } from './clips/util.js';
import { InstallView } from './clips/install.js';
import { RecorderView } from './clips/recorder.js';

let A, root, view = null, kind = null, visible = false;

async function sync() {
  const r = await A.api('clips.sync');
  const want = r.active ? 'recorder' : 'install';
  if (want === kind) {
    if (kind === 'recorder') await view.load();
    return;
  }
  kind = want;
  if (want === 'recorder') {
    view = new RecorderView(() => sync());
    root.replaceChildren(view.el);
    await view.load();
  } else {
    view = new InstallView(() => sync());
    root.replaceChildren(view.el);
    await view.refresh();
  }
}

export async function mount(el, asm) {
  A = asm;
  init(asm);
  loadCSS('pages/headset.css');
  loadCSS('pages/clips.css');
  root = A.h('div', { class: 'clips-page' });
  el.append(root);
  // The recorder's State, pushed by the backend once a second while capturing
  // and on every change.
  onClips(st => { if (kind === 'recorder') view.apply(st); });
  // Clips switched on/off from elsewhere (settings page, another window).
  A.on('settings', s => { if (s && s.name === 'clips_enabled') sync(); });
  await sync();
}

export function show() {
  visible = true;
  if (kind === 'install') view.refresh();
  else if (kind === 'recorder') view.refreshClips();
}

export function hide() {
  visible = false;
  document.querySelector('.clips-menu')?.remove();
  if (view?.settings) view.settings.hidden = true;
}

export function isVisible() { return visible; }
