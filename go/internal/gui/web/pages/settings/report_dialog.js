// ReportBugDialog (gui/report_dialog.py) as an in-page modal: a description
// box, a read-only preview of the full diagnostic, and the buttons that file
// it — "Open GitHub issue" (full report saved to ~/.cache/arctis-sound-
// manager/reports, short summary in the issue URL) and, when the gh CLI is
// installed and logged in, "Submit automatically" (secret gist + issue).
//
// The backend (api_settings_report.go → package bugreport) collects the
// report, writes the file and runs gh. Opened by the Help page and by the
// startup sequence (crash left by the previous session).
import { modal, btn, copyText, openURL, loadCSS } from './common.js';

loadCSS('pages/settings/report_dialog.css');

// openReportDialog(asm, {traceback, isCrash, live}) → resolves when closed.
// live: snapshot what is playing right now and reuse it for every variant
// ("Report a problem now").
export async function openReportDialog(asm, { traceback = null, isCrash = false, live = false } = {}) {
  const h = asm.h;
  const t = key => asm.t('ui', key);
  const m = modal({ title: 'Report a bug — Arctis Sound Manager', minWidth: 720, minHeight: 580, className: 'report-dialog' });

  let snapshotId = '';
  let reportPath = null; // set when the user clicks "Open issue"
  let ghReady = false;

  const title = h('div', { class: 'asm-dlg-title' }, t(isCrash ? 'report_crash_title' : 'report_bug'));
  const sub = h('div', { class: 'asm-dlg-text' }, t(isCrash ? 'report_crash_sub' : 'report_bug_sub'));
  const descHint = h('div', { class: 'asm-dlg-small' }, t('report_desc_hint'));
  const description = h('textarea', { class: 'report-desc', placeholder: t('report_desc_placeholder') });
  const previewHint = h('div', { class: 'asm-dlg-small' }, t('report_preview_hint'));
  const preview = h('textarea', { class: 'report-preview', readonly: true, spellcheck: 'false' });
  const status = h('div', { class: 'asm-dlg-status' });

  const copyBtn = btn(t('copy_full_report'), copy);
  const folderBtn = btn(t('open_folder'), openFolder);
  folderBtn.disabled = true;
  const closeBtn = btn(t('close'), () => m.close(true));
  const githubBtn = btn(t('open_github_issue'), openGithub, 'accent');
  let autoBtn = null;
  const row = h('div', { class: 'asm-dlg-buttons report-buttons' },
    copyBtn, folderBtn, h('div', { class: 'stretch' }), closeBtn, githubBtn);

  m.body.append(title, sub, descHint, description, previewHint, preview, status, row);

  // The Qt dialog built the report before showing itself; here the window is
  // up at once and the actions wait for the preview.
  copyBtn.disabled = githubBtn.disabled = true;
  preview.value = '…';
  try {
    const r = await asm.api('report.build', { traceback: traceback || '', live });
    preview.value = r.text;
    snapshotId = r.snapshot_id || '';
    ghReady = !!r.gh_ready;
  } catch (e) {
    preview.value = '';
    status.textContent = `Could not build the report: ${e.message}`;
  }
  copyBtn.disabled = githubBtn.disabled = false;

  // gh CLI installed and authenticated: one-click submission.
  if (ghReady) {
    autoBtn = btn(t('submit_auto_gh'), submitAuto, 'accent');
    autoBtn.title = 'Creates a secret GitHub gist with the full diagnostic, '
      + 'then opens a new issue linking to it. Uses your gh CLI auth.';
    row.insertBefore(autoBtn, githubBtn);
    githubBtn.textContent = t('open_manually');
    githubBtn.className = 'asm-dlg-btn plain';
  }

  // Clear the crash file as soon as the dialog is shown.
  if (isCrash) asm.api('report.clear_crash').catch(e => console.error('report.clear_crash', e));

  function state() {
    return { description: description.value, traceback: traceback || '', is_crash: !!isCrash, snapshot_id: snapshotId };
  }

  async function copy() {
    await copyText(preview.value);
    copyBtn.textContent = t('copied');
    copyBtn.disabled = true;
    setTimeout(() => { copyBtn.textContent = t('copy_full_report'); copyBtn.disabled = false; }, 2000);
  }

  function openFolder() {
    if (reportPath == null) return;
    asm.api('report.open_folder', { path: reportPath }).catch(e => console.error('report.open_folder', e));
  }

  async function submitAuto() {
    autoBtn.disabled = true;
    autoBtn.textContent = t('uploading');
    let r;
    try {
      r = await asm.api('report.submit_gh', state());
    } catch (e) {
      r = { write_error: `Could not write diagnostic file: ${e.message}` };
    }
    if (r.write_error) {
      status.textContent = r.write_error;
      autoBtn.disabled = false;
      autoBtn.textContent = t('submit_auto_gh');
      return;
    }
    reportPath = r.path;
    if (!r.issue_url) {
      status.textContent = 'gh CLI submission failed (auth expired or network issue). '
        + 'Falling back to the manual flow — opening browser now.';
      autoBtn.disabled = false;
      autoBtn.textContent = t('submit_auto_gh');
      await openGithub();
      return;
    }
    status.textContent = `Issue filed: ${r.issue_url}`;
    openURL(r.issue_url);
    autoBtn.textContent = t('issue_filed');
    folderBtn.disabled = false;
  }

  async function openGithub() {
    let r;
    try {
      r = await asm.api('report.open_github', state());
    } catch (e) {
      r = { write_error: `Could not write diagnostic file: ${e.message}` };
    }
    if (r.write_error) {
      status.textContent = r.write_error;
      return;
    }
    reportPath = r.path;
    // Browsers cap URLs around 8 kB: past that the URL carries no body and
    // the short summary goes to the clipboard instead.
    if (r.too_long) {
      await copyText(r.short);
      status.textContent = `Diagnostic saved to ${reportPath}. `
        + 'Short summary copied to clipboard (URL was too long for the browser) — '
        + 'paste it as the issue body, then drag-and-drop the file as an attachment.';
    } else {
      status.textContent = `Diagnostic saved to ${reportPath}. `
        + 'GitHub editor will open with the summary pre-filled — drag-and-drop '
        + 'the file from the folder below into the editor as an attachment.';
    }
    openURL(r.url);
    folderBtn.disabled = false;
    githubBtn.textContent = t('issue_opened');
    githubBtn.disabled = true;
    setTimeout(() => { githubBtn.textContent = t('open_github_issue'); githubBtn.disabled = false; }, 6000);
  }

  return m.done;
}
