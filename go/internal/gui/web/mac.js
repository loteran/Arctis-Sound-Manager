// What only the Mac's window does: it offers to restart a daemon that runs the
// code from before an update, and follows the system's light, dark and accent.

import { loadCSS, onSettings, startFeed } from './pages/headset/common.js';

const CHECK_INTERVAL = 10000;

function staleBanner(A) {
  const t = k => A.t('ui', k);
  const label = A.h('span', {}, t('daemon_stale'));
  const button = A.h('button', { class: 'accent' }, t('restart_daemon_button'));
  const el = A.h('div', { id: 'daemon-stale', hidden: true }, label, button);
  let checked = 0, pid = null, restarting = false;
  button.onclick = async () => {
    restarting = true;
    button.disabled = true;
    label.textContent = t('restart_daemon_progress');
    const ok = await A.api('daemon.restart').catch(() => false);
    label.textContent = t(ok ? 'daemon_stale' : 'restart_daemon_failed');
    if (ok) el.hidden = true;
    button.disabled = false;
    checked = 0;
    restarting = false;
  };
  // Another daemon is looked at once, the same one now and then.
  onSettings(async s => {
    const now = Date.now();
    if (restarting || (s?.runtime?.pid === pid && now - checked < CHECK_INTERVAL)) return;
    checked = now;
    pid = s?.runtime?.pid;
    const stale = await A.api('daemon.stale').catch(() => false);
    if (!restarting) el.hidden = !stale;
  });
  A.on('language-applied', () => {
    label.textContent = t('daemon_stale');
    button.textContent = t('restart_daemon_button');
  });
  return el;
}

export function init(A) {
  document.documentElement.classList.add('mac');
  loadCSS('mac.css');
  startFeed(A);
  document.body.append(staleBanner(A));

  const follow = async () => {
    if (A.currentTheme() !== 'system') return;
    await A.loadThemes();
    A.applyTheme('system');
  };
  matchMedia('(prefers-color-scheme: dark)').addEventListener('change', follow);
  // The accent has no event of its own.
  addEventListener('focus', follow);
}
