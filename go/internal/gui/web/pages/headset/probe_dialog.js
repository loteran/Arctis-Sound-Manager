// probe_dialog.ProbeDialog — "Help map your headset": checks that the
// headset is on and that no other program holds it, runs ProbeDevice, and
// formats the result for GitHub issue 331.

import { loadCSS } from './common.js';

const PROBE_ISSUE_URL = 'https://github.com/loteran/Arctis-Sound-Manager/issues/331';

let open = null;

// openProbeDialog(asm, status): status is the last GetStatus payload, or
// null to ask the daemon (call_status_method).
export function openProbeDialog(asm, status = null) {
  loadCSS('pages/headset.css');
  if (open) return open;
  const { h, t } = asm;
  const dot = (color, text) => [h('span', { style: { color } }, '●'), ' ', text];
  const step = () => h('div', { class: 'hs-probe-step' });

  const step1 = step(), step2 = step(), step3 = step();
  step3.textContent = t('ui', 'probe_step3');
  const progress = h('div', { class: 'hs-probe-progress' }, h('div'));
  progress.hidden = true;
  const hint = h('div', { class: 'hs-probe-hint' });
  hint.hidden = true;
  const summary = h('textarea', { class: 'hs-probe-summary', readonly: true });

  let result = null;
  const btn = (text, accent = false) => h('button', { class: 'hs-probe-btn' + (accent ? ' accent' : '') }, text);
  const runBtn = btn(t('ui', 'probe_run'), true);
  const copyBtn = btn(t('ui', 'probe_copy'));
  copyBtn.disabled = true;
  const issueBtn = btn(t('ui', 'probe_open_issue'));
  const closeBtn = btn(t('ui', 'close'));

  const back = h('div', { class: 'dialog-backdrop hs-scope' });
  const box = h('div', { class: 'dialog hs-probe' },
    h('div', { class: 'hs-probe-title' }, t('ui', 'probe_title')),
    h('div', { class: 'hs-probe-intro' }, t('ui', 'probe_intro')),
    step1, step2, step3, progress, hint, summary,
    h('div', { class: 'hs-probe-buttons' }, runBtn, copyBtn, issueBtn, h('span', { class: 'hs-stretch' }), closeBtn));
  back.append(box);
  document.body.append(back);
  let closed = false;
  const close = () => {
    // The probe keeps running in the backend when closed mid-way, as the
    // Python worker outlived its dialog.
    closed = true;
    back.remove();
    document.removeEventListener('keydown', onKey);
    open = null;
  };
  const onKey = e => { if (e.key === 'Escape') close(); };
  document.addEventListener('keydown', onKey);
  closeBtn.onclick = close;
  issueBtn.onclick = () => window.open(PROBE_ISSUE_URL, '_blank');

  // Step 1: the headset is online.
  async function showHeadset(st) {
    let text, color;
    const power = st ? await asm.api('headset.probe_power', { status: st }).catch(() => 'unknown') : null;
    if (!st) { text = t('ui', 'probe_daemon_unreachable'); color = '#E04040'; }
    else if (power === 'off') { text = t('ui', 'probe_headset_off'); color = '#FFA040'; }
    else { text = t('ui', 'probe_headset_ok'); color = '#04C5A8'; }
    if (!closed) step1.replaceChildren(...dot(color, text));
  }
  if (status && Object.keys(status).length) showHeadset(status);
  else {
    step1.textContent = t('ui', 'probe_checking');
    asm.dbusJSON('Status', 'GetStatus')
      .then(st => showHeadset(st && typeof st === 'object' && !Array.isArray(st) ? st : null))
      .catch(() => showHeadset(null));
  }

  // Step 2: no other program holds the device.
  async function refreshHolders() {
    let r;
    try { r = await asm.api('headset.probe_holders'); } catch { r = { holders: [], names: '' }; }
    if (closed) return;
    if (r.holders.length) step2.replaceChildren(...dot('#FFA040', t('ui', 'probe_holders_found', { names: r.names })));
    else step2.replaceChildren(...dot('#04C5A8', t('ui', 'probe_holders_none')));
  }
  refreshHolders();

  // Step 3: run.
  runBtn.onclick = async () => {
    runBtn.disabled = true;
    copyBtn.disabled = true;
    hint.hidden = true;
    summary.value = t('ui', 'probe_running');
    progress.hidden = false;
    refreshHolders();
    let r;
    try { r = await asm.api('headset.probe'); } catch (e) {
      r = { summary: [], hint: 'probe_failed', markdown: '', error: String(e.message || e), has_replies: false };
    }
    if (closed) return;
    progress.hidden = true;
    runBtn.disabled = false;
    result = r;
    const lines = r.summary.map(({ name, answered }) =>
      `${answered ? '+' : '-'} ${name}: ${t('ui', answered ? 'probe_answered' : 'probe_no_answer')}`);
    if (!lines.length) lines.push(r.error || t('ui', 'probe_failed'));
    summary.value = lines.join('\n');
    if (r.hint) { hint.textContent = t('ui', r.hint); hint.hidden = false; }
    copyBtn.disabled = !r.has_replies;
  };

  copyBtn.onclick = async () => {
    if (!result) return;
    try { await navigator.clipboard.writeText(result.markdown); } catch {
      const ta = h('textarea', { style: { position: 'fixed', opacity: '0' } });
      ta.value = result.markdown;
      document.body.append(ta);
      ta.select();
      document.execCommand('copy');
      ta.remove();
    }
    copyBtn.textContent = t('ui', 'copied');
  };

  open = { close };
  return open;
}
