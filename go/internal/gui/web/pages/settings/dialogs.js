// The small dialogs around the Settings page, and the startup sequence of
// scripts/gui.py that shows them:
//   telemetry_dialog.TelemetryConsentDialog, udev_dialog.UdevRulesDialog,
//   first_run_dialog.FirstRunDialog, install_dialogs.show_multi_install_warning,
//   and the "Update available" dialog of DevicePage._do_install_update.

import { btn, copyText, modal, openURL, pollJob } from './common.js';

const APP_NAME = 'Arctis Sound Manager';

function el(asm, cls, text, html = false) {
  const e = asm.h('div', { class: cls });
  if (html) e.innerHTML = text; else e.textContent = text;
  return e;
}

// TelemetryConsentDialog → true (opted in) / false (opted out or closed).
export async function openTelemetryDialog(asm) {
  const { t } = asm;
  const m = modal({ title: `${APP_NAME} — Anonymous statistics`, minWidth: 500, minHeight: 300 });
  const body = el(asm, 'asm-dlg-text', t('ui', 'telemetry_body'), true);
  body.style.flex = '1';
  m.body.append(
    el(asm, 'asm-dlg-title', t('ui', 'telemetry_title')),
    body,
    el(asm, 'asm-dlg-small', t('ui', 'telemetry_note'), true),
    asm.h('div', { class: 'asm-dlg-buttons' },
      btn(t('ui', 'no_thanks'), () => m.close(false), 'plain bordered'),
      btn(t('ui', 'yes_share'), () => m.close(true), 'accent')),
  );
  return (await m.done) === true;
}

// UdevRulesDialog(mode) → true when asm-cli succeeded (Accepted).
export async function openUdevDialog(asm, mode = 'write') {
  const { t } = asm;
  const [title, body, label] = mode === 'write'
    ? [t('ui', 'udev_write_title'), t('ui', 'udev_write_body'), t('ui', 'udev_write_btn')]
    : [t('ui', 'udev_reload_title'), t('ui', 'udev_reload_body'), t('ui', 'udev_reload_btn')];
  const m = modal({ title: `USB permissions — ${APP_NAME}`, minWidth: 540, minHeight: 300 });
  const text = el(asm, 'asm-dlg-text', body);
  text.style.flex = '1';
  const status = el(asm, 'asm-dlg-status', '');
  const action = btn(label, async () => {
    action.disabled = true;
    action.textContent = t('ui', 'working');
    let r;
    try { r = await asm.api('settings.udev.run', { mode }); } catch (e) { r = { ok: false, code: -1, args: '' }; }
    if (r.missing) {
      status.textContent = `asm-cli not found in PATH. Run manually: asm-cli ${r.args}`;
    } else if (r.ok) {
      m.close(true);
      return;
    } else {
      status.textContent = `Failed (code ${r.code}). Try: sudo asm-cli ${r.args}`;
    }
    action.disabled = false;
    action.textContent = label;
  }, 'accent');
  m.body.append(el(asm, 'asm-dlg-title', title), text, status,
    asm.h('div', { class: 'asm-dlg-buttons' }, btn(t('ui', 'ignore'), () => m.close(false)), action));
  // The permissions variant can become obsolete while open (main_app):
  // the caller may close it through the returned handle.
  openUdevDialog.current = m;
  const v = await m.done;
  if (openUdevDialog.current === m) openUdevDialog.current = null;
  return v === true;
}

// FirstRunDialog: runs asm-setup and streams its output.
export async function openFirstRunDialog(asm) {
  const { t } = asm;
  const m = modal({ title: `First-time setup — ${APP_NAME}`, minWidth: 620, minHeight: 440 });
  const log = asm.h('pre', { class: 'asm-dlg-log' });
  log.hidden = true;
  const append = s => { log.textContent += s; log.scrollTop = log.scrollHeight; };
  const skip = btn(t('ui', 'skip'), () => m.close(false));
  let onAction = null;
  const action = btn(t('ui', 'run_setup'), () => onAction?.(), 'accent');
  const start = async () => {
    let r;
    try { r = await asm.api('settings.firstrun.start'); } catch { r = { missing: true }; }
    if (r.missing) {
      log.hidden = false;
      append((log.textContent ? '\n' : '') + '[!] asm-setup not found in PATH.\n    Run manually:  asm-setup');
      return;
    }
    action.disabled = true;
    action.textContent = t('ui', 'running');
    skip.disabled = true;
    log.hidden = false;
    const res = await pollJob(asm, r.job, append);
    skip.disabled = false;
    action.disabled = false;
    if (res.error) {
      append('\n\n[!] Could not launch asm-setup process.');
      action.textContent = 'Close';
      onAction = () => m.close(false);
    } else if (res.code === 0) {
      action.textContent = t('ui', 'close');
      onAction = () => m.close(true);
      append('\n\n[ok] Setup complete. You can close this window.');
    } else {
      action.textContent = `Retry (exit ${res.code})`;
      onAction = start;
      append(`\n\n[!] asm-setup exited with code ${res.code}. You can retry, or close this dialog and run \`asm-setup\` manually from a terminal.`);
    }
  };
  onAction = start;
  m.body.append(el(asm, 'asm-dlg-title', t('ui', 'first_run_welcome')), el(asm, 'asm-dlg-text', t('ui', 'first_run_desc')),
    log, asm.h('div', { class: 'asm-dlg-buttons' }, skip, action));
  return (await m.done) === true;
}

// install_dialogs.show_multi_install_warning.
export async function openMultiInstallWarning(asm, labels, cleanCmd) {
  const { t } = asm;
  const m = modal({ title: 'Multiple ASM installations detected', minWidth: 560 });
  const title = el(asm, 'asm-dlg-title', t('ui', 'multi_install_title'));
  title.style.fontSize = '13pt';
  const copy = btn(t('ui', 'copy_command'), async () => {
    await copyText(cleanCmd);
    copy.textContent = t('ui', 'copied');
    copy.disabled = true;
  }, 'accent');
  m.body.append(title, el(asm, 'asm-dlg-text', t('ui', 'multi_install_body')),
    el(asm, 'asm-dlg-text', t('ui', 'detected_install_methods')),
    el(asm, 'asm-dlg-code', labels.map(l => `  • ${l}`).join('\n')),
    el(asm, 'asm-dlg-text', t('ui', 'multi_install_fix_intro')),
    el(asm, 'asm-dlg-code', cleanCmd),
    asm.h('div', { class: 'asm-dlg-buttons' }, copy, btn(t('ui', 'close'), () => m.close(true))));
  m.box.querySelector('.asm-modal-body').style.padding = '22px 24px 18px';
  m.body.style.gap = '12px';
  await m.done;
}

// The package-manager "Update available" dialog of _do_install_update.
export async function openPackageUpdateDialog(asm, cmd, terminal) {
  const { t } = asm;
  const m = modal({ title: 'Update available', minWidth: 480 });
  m.body.style.padding = '20px 24px';
  m.body.style.gap = '12px';
  const msg = terminal
    ? 'ASM was installed via your package manager.\nClick "Update now" to open a terminal and run the update:'
    : 'ASM was installed via your package manager.\nRun this command in a terminal to update:';
  const row = asm.h('div', { class: 'asm-dlg-buttons' });
  if (terminal) {
    row.append(btn('Update now', async () => {
      await asm.api('settings.update.open_terminal', { cmd }).catch(() => {});
      m.close(true);
    }, 'accent'));
  }
  let timer = null;
  const copy = btn('Copy command', async () => {
    await copyText(cmd);
    copy.textContent = t('ui', 'copied');
    copy.disabled = true;
    timer = setTimeout(() => {
      if (!m.closed) { copy.textContent = t('ui', 'copy_command'); copy.disabled = false; }
    }, 2000);
  }, terminal ? 'plain outline' : 'accent');
  row.append(copy, btn('Close', () => m.close(true)));
  m.body.append(el(asm, 'asm-dlg-text', msg), el(asm, 'asm-dlg-code', cmd), row);
  await m.done;
  clearTimeout(timer);
}

// install_dialogs.show_ppa_stuck_dialog: the PPA no longer serves this Ubuntu
// release; the ways out are a newer one, or the .deb of the latest release.
export async function openPpaStuckDialog(asm, stuck, cmd) {
  const { t } = asm;
  const m = modal({ title: t('ui', 'ppa_stuck_title'), minWidth: 560 });
  m.body.style.padding = '20px 24px';
  m.body.style.gap = '12px';
  const copy = btn(t('ui', 'ppa_stuck_copy'), async () => {
    await copyText(cmd);
    copy.textContent = t('ui', 'ppa_stuck_copied');
    setTimeout(() => { copy.textContent = t('ui', 'ppa_stuck_copy'); }, 2000);
  }, 'plain outline');
  m.body.append(
    el(asm, 'asm-dlg-text', t('ui', 'ppa_stuck_body', { series: stuck.series })),
    el(asm, 'asm-dlg-text', t('ui', 'ppa_stuck_opt_upgrade')),
    el(asm, 'asm-dlg-text', t('ui', 'ppa_stuck_opt_deb')),
    el(asm, 'asm-dlg-code', cmd),
    asm.h('div', { class: 'asm-dlg-buttons' }, copy,
      btn(t('ui', 'ppa_stuck_open_release'), () => openURL(stuck.releases_url), 'accent'),
      btn('OK', () => m.close(true))));
  await m.done;
}

// scripts/gui.py's startup dialogs, one after another, in its order and
// with its delays: first-run setup, last session's crash report, udev
// rules, telemetry consent, system dependencies. Call once when the window
// opens.
let started = false;
export async function runStartupDialogs(asm) {
  if (started) return;
  started = true;
  const wait = ms => new Promise(r => setTimeout(r, ms));
  let info = {};
  try { info = await asm.api('settings.startup'); } catch { /* backend without it */ }
  const t0 = Date.now();
  const at = async ms => { const d = t0 + ms - Date.now(); if (d > 0) await wait(d); };

  if (info.setup_missing) { await at(300); await openFirstRunDialog(asm); }

  let crash = null;
  try { crash = await asm.api('report.crash'); } catch { crash = null; }
  if (crash) {
    await at(1500);
    const { openReportDialog } = await import('./report_dialog.js');
    await openReportDialog(asm, { traceback: crash.traceback ?? null, isCrash: true });
  }

  await at(info.setup_missing ? 2500 : 500);
  try {
    const status = await asm.api('settings.udev.status');
    if (status === 'missing') await openUdevDialog(asm, 'write');
    else if (status === 'outdated') {
      // Silently re-written by asm-cli (one pkexec prompt); the dialog only
      // when asm-cli is missing.
      if (!(await asm.api('settings.udev.rewrite'))) await openUdevDialog(asm, 'write');
    }
  } catch (e) { console.error(e); }

  if (info.telemetry_unset && !asm.mac) { // no statistics are sent from a Mac
    await at(2000);
    const yes = await openTelemetryDialog(asm);
    await asm.api('settings.telemetry.set', { value: yes }).catch(() => {});
  }

  await at(2500);
  try {
    if (await asm.api('sysdeps.should_show')) {
      const { openSystemDepsDialog } = await import('./system_deps_dialog.js');
      await openSystemDepsDialog(asm);
    }
  } catch (e) { console.error(e); }
}

// main_app._check_permission_error: the daemon flagged EACCES on the USB
// device (rules valid but not applied to it yet) — offer a one-click
// reload; dismissed by itself once access recovers.
export async function watchPermissionError(asm) {
  const { startFeed, onSettings } = await import('../headset/common.js');
  startFeed(asm);
  let shown = false;
  onSettings(async settings => {
    if (!settings || !Object.keys(settings).length) return;
    if (settings.permission_error && !shown && document.visibilityState === 'visible') {
      shown = true;
      if (await openUdevDialog(asm, 'reload')) {
        asm.dbus('Config', 'ReloadConfigs').catch(e => console.error('Error in reload_configs:', e));
        shown = false;
      }
    } else if (!settings.permission_error) {
      shown = false;
      if (openUdevDialog.current) {
        console.info('USB access recovered while the permissions dialog was open — closing it, there is nothing left to fix.');
        openUdevDialog.current.close(false);
      }
    }
  });
}
