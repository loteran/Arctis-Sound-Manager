// clips_install_page.ClipsInstallPage: what the Clips tab shows until the
// capture runtime is present and the feature is switched on.

import { asm, tr } from './util.js';
import { confirmAndRemove } from './remove.js';

export class InstallView {
  constructor(onInstalled) {
    const A = asm(), { h } = A;
    this.onInstalled = onInstalled;
    this.title = h('div', { class: 'hs-section-title' }, tr('clips_install_title', 'Video Clips'));
    const intro = h('div', { class: 'clips-text clips-intro' }, [
      tr('clips_install_intro',
        'Record the last seconds of play in the background and save them on a keypress — with Game, Chat and ' +
        'Mic on separate audio tracks, so a clip stays remixable afterwards. A library, a trim editor and ' +
        'drag-to-Discord sharing come with it.'),
      tr('clips_install_intro2',
        "Clips is optional: it needs a screen recorder's software (GStreamer, PyGObject and ffmpeg) that an " +
        'audio-only setup has no other use for, so it is installed only when you ask for it here. Nothing ' +
        'below is touched until you press Install.'),
    ].join('\n\n'));
    this.list = h('div', { class: 'clips-install-list' });
    this.manualHint = h('div', { class: 'clips-text' }, tr('clips_install_manual',
      "Prefer to install these yourself? Run this in a terminal, then press “I've installed it”:"));
    this.manual = h('input', { type: 'text', readonly: true, class: 'clips-manual' });
    this.installBtn = h('button', { class: 'accent', onclick: () => this.install() }, tr('clips_install', 'Install'));
    this.recheckBtn = h('button', { onclick: () => this.recheck() }, tr('clips_install_recheck', "I've installed it"));
    this.removeBtn = h('button', { onclick: () => this.remove() }, tr('clips_remove_packages', 'Remove packages'));
    this.status = h('div', { class: 'clips-text clips-install-status' });
    this.el = h('div', { class: 'clips-install' }, this.title, intro, h('hr'),
      h('div', { class: 'clips-subtitle' }, tr('clips_install_what', 'What gets installed')),
      this.list, this.manualHint, this.manual,
      h('div', { class: 'clips-row' }, this.installBtn, this.recheckBtn, h('div', { class: 'clips-stretch' }), this.removeBtn),
      this.status);
  }

  async refresh() {
    const A = asm(), { h } = A;
    this.status.textContent = this.status.textContent || tr('clips_install_checking', 'Checking what is installed…');
    const p = await A.api('clips.install.probe');
    if (this.status.textContent === tr('clips_install_checking', 'Checking what is installed…')) this.status.textContent = '';
    this.list.replaceChildren(...p.rows.map(r => h('div', { class: 'clips-install-row' },
      h('span', { class: r.present ? 'clips-ok' : 'muted' }, r.present ? '✓' : '•'), '  ',
      h('b', {}, r.name), ' — ',
      h('span', { class: 'muted' }, r.has_argv ? r.packages : tr('clips_install_own_pm', '(install via your package manager)')),
      r.present ? h('i', {}, `  (${tr('clips_install_present', 'already present')})`) : null)));
    this.manual.value = p.manual || '';
    this.manual.hidden = this.manualHint.hidden = !p.manual;
    this.removeBtn.hidden = !p.remove_visible;
    this.installBtn.disabled = false;
    if (!p.missing) {
      this.installBtn.textContent = tr('clips_install_enable', 'Enable');
      this.recheckBtn.hidden = true;
      this.status.textContent = tr('clips_install_all_present', 'Everything Clips needs is already installed.');
    } else {
      this.installBtn.textContent = tr('clips_install', 'Install');
      this.recheckBtn.hidden = false;
    }
  }

  async install() {
    const A = asm();
    this.installBtn.disabled = true;
    this.status.textContent = tr('clips_install_running', 'Installing… a password prompt will appear.');
    let r;
    try { r = await A.api('clips.install.run'); } finally { this.installBtn.disabled = false; }
    if (r.status === 'no_pkexec') {
      this.status.textContent = tr('clips_install_no_pkexec',
        "pkexec is not available — install the packages listed above manually, then press “I've installed it”.");
      return;
    }
    if (r.status === 'partial_upgrade') {
      this.status.textContent = tr('clips_install_partial_upgrade',
        "Install failed: this machine's packages and its repositories disagree, so the capture packages cannot " +
        'be resolved. Update the whole system first, then try again:') +
        (r.upgrade ? '\n\n' + r.upgrade : '') + '\n\n' + r.last;
      await this.refresh();
      return;
    }
    if (r.status === 'failed') {
      this.status.textContent = tr('clips_install_failed', 'Install failed: {0}').replace('{0}',
        r.last || tr('clips_pkg_failed', 'The package manager refused. Nothing was changed.'));
      await this.refresh();
      return;
    }
    await this.finished(r, false);
  }

  async recheck() {
    await this.refresh();
    await this.finished(await asm().api('clips.install.finish'), true);
  }

  async finished(r, manual) {
    if (!r.ready) {
      await this.refresh();
      if (manual) {
        this.status.textContent = tr('clips_install_still_missing',
          'Still missing some components — check the list above. You may need to open a terminal and run the command shown.');
      }
      return;
    }
    this.status.textContent = tr('clips_install_done', '✓ Installed. Opening the recorder…');
    this.onInstalled();
  }

  async remove() {
    await confirmAndRemove();
    await this.refresh();
  }
}
