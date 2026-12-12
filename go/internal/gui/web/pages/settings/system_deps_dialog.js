// SystemDepsDialog (gui/system_deps_dialog.py) as an in-page modal: one row
// per failing BLOCKING/DEGRADED dependency, per-row Install/Run, Copy cmd,
// Install all missing (one elevation prompt per package manager), Re-check,
// and "Don't show again until ASM is upgraded" (written on Close only, like
// the Qt dialog; Escape / the backdrop is the window's close box).
//
// The backend (api_settings_sysdeps.go) runs the checks and the install
// actions; the processes' output streams into the log under the rows.
import { modal, btn, copyText, loadCSS } from './common.js';

loadCSS('pages/settings/system_deps_dialog.css');

// _SEVERITY_BADGE
const BADGE = {
  blocking: ['BLOCKING', '#c0392b'],
  degraded: ['DEGRADED', '#d68910'],
  optional: ['OPTIONAL', '#7f8c8d'],
};

// One {key,args,count}|{text} part, or a list of them joined by a space.
function msgText(asm, m) {
  if (!m) return '';
  if (Array.isArray(m)) return m.map(x => msgText(asm, x)).join(' ');
  if (m.key) {
    if (m.count != null) return asm.tn('ui', m.key, m.count, m.args || {});
    return asm.t('ui', m.key, m.args || {});
  }
  return m.text || '';
}

export async function openSystemDepsDialog(asm) {
  const h = asm.h;
  const m = modal({ title: 'System dependencies — Arctis Sound Manager', minWidth: 720, minHeight: 520, className: 'sysdeps-dialog' });

  const header = h('div', { class: 'asm-dlg-title' }, asm.t('ui', 'sysdeps_header'));
  const sub = h('div', { class: 'asm-dlg-text' });
  const rowsBox = h('div', { class: 'sysdeps-rows' });
  const status = h('div', { class: 'asm-dlg-status' });
  const log = h('pre', { class: 'asm-dlg-log sysdeps-log' });
  log.hidden = true;

  const skip = h('input', { type: 'checkbox' });
  const skipLabel = h('label', { class: 'sysdeps-skip' }, skip, ' ', asm.t('ui', 'skip_until_upgrade'));
  const refreshBtn = btn(asm.t('ui', 'recheck'), () => refresh(false));
  const installAllBtn = btn(asm.t('ui', 'install_all_missing'), () => install({ all: true }), 'accent');
  const closeBtn = btn(asm.t('ui', 'close'), async () => {
    if (skip.checked) {
      try { await asm.api('sysdeps.skip'); } catch (e) { console.warn('sysdeps.skip', e); }
    }
    m.close(true);
  });
  const bottom = h('div', { class: 'asm-dlg-buttons sysdeps-bottom' },
    skipLabel, h('span', { class: 'stretch' }), refreshBtn, installAllBtn, closeBtn);

  m.body.append(header, sub, rowsBox, status, log, bottom);

  let rowButtons = [];   // the rows' Install/Run buttons (_set_busy)
  let busy = false;

  function setStatus(text) { status.textContent = text; }

  // _set_busy
  function setBusy(b) {
    busy = b;
    installAllBtn.disabled = b;
    refreshBtn.disabled = b;
    for (const x of rowButtons) x.disabled = b;
  }

  function appendLog(text) {
    if (!text) return;
    log.hidden = false;
    const atEnd = log.scrollTop + log.clientHeight >= log.scrollHeight - 4;
    log.textContent += text;
    if (atEnd) log.scrollTop = log.scrollHeight;
  }

  function copyButton(line, enabled) {
    const b = btn(asm.t('ui', 'copy_cmd'), async () => {
      if (!line) return;
      await copyText(line);
      b.textContent = asm.t('ui', 'copy_cmd_done');
      setTimeout(() => { if (b.isConnected) b.textContent = asm.t('ui', 'copy_cmd'); }, 1500);
    });
    b.classList.add('sysdeps-small');
    b.disabled = !enabled;
    return b;
  }

  // _DepRow
  function renderRow(r) {
    const [badgeText, badgeBg] = BADGE[r.severity] || BADGE.optional;
    const badge = h('div', { class: 'sysdeps-badge', style: { background: badgeBg } }, badgeText);
    const text = h('div', { class: 'sysdeps-text' },
      h('div', { class: 'sysdeps-name' }, r.name),
      h('div', { class: 'sysdeps-feature' }, asm.t('ui', 'dep_breaks', { feature: r.feature })));
    if (r.user_action) text.append(h('div', { class: 'sysdeps-note' }, asm.t('ui', 'dep_note', { note: r.user_action })));
    const row = h('div', { class: 'sysdeps-row' }, badge, text);
    if (r.action) {
      const b = btn(asm.t('ui', r.action), () => install({ name: r.name }), 'accent');
      b.classList.add('sysdeps-small');
      b.disabled = busy;
      rowButtons.push(b);
      row.append(b);
    } else {
      // The immutable-host path puts its Copy cmd (the distrobox script
      // line) before the label; the plain "no path" row has it after.
      if (r.immutable_script) row.append(copyButton(r.copy_line, true));
      row.append(h('div', { class: 'sysdeps-nopath' }, msgText(asm, r.no_path)));
    }
    if (!r.immutable_script) row.append(copyButton(r.copy_line, r.copy_enabled));
    return row;
  }

  // _refresh
  async function refresh(open) {
    let v;
    try {
      v = await asm.api('sysdeps.check', { open: !!open });
    } catch (e) {
      setStatus(String(e.message || e));
      return;
    }
    sub.textContent = msgText(asm, v.sub);
    rowsBox.replaceChildren();
    rowButtons = [];
    for (const r of v.rows || []) rowsBox.append(renderRow(r));
    installAllBtn.disabled = !v.install_all_enabled;
    setStatus(msgText(asm, v.status));
  }

  // _install_one / _install_all: the backend drives the elevated batches and
  // the un-elevated commands; this follows its status, busy state and jobs.
  async function install(args) {
    let id;
    try {
      ({ id } = await asm.api('sysdeps.install', args));
    } catch (e) {
      setStatus(String(e.message || e));
      return;
    }
    const offsets = new Map();   // job id → bytes read
    const finished = new Set();  // jobs read to the end
    let seq = -1;
    const drain = async (jobs) => {
      for (const j of jobs) {
        if (finished.has(j)) continue;
        let st;
        try { st = await asm.api('settings.job.poll', { id: j, offset: offsets.get(j) || 0 }); } catch { finished.add(j); continue; }
        appendLog(st.output);
        offsets.set(j, st.offset);
        if (st.done) {
          if (st.error) appendLog(st.error + '\n');
          finished.add(j);
        }
      }
    };
    for (;;) {
      let st;
      try {
        st = await asm.api('sysdeps.install.poll', { id });
      } catch (e) {
        setStatus(String(e.message || e));
        setBusy(false);
        return;
      }
      if (st.status_seq !== seq) {
        seq = st.status_seq;
        if (st.status) setStatus(msgText(asm, st.status));
      }
      if (st.busy !== busy) setBusy(st.busy);
      await drain(st.jobs || []);
      if (st.done) {
        if (st.refresh) await refresh(false);
        return;
      }
      if (m.closed) return;
      await new Promise(r => setTimeout(r, 200));
    }
  }

  setBusy(false);
  await refresh(true);
  return m.done;
}
