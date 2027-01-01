// clips_setup.confirm_and_remove: ask whether to remove the Clips packages,
// do it, and say what happened. Resolves false only when the user called the
// whole thing off (Cancel); "no, keep the packages" is still a yes to being
// done with Clips.

import { asm, messageBox, tr } from './util.js';

export async function confirmAndRemove() {
  const A = asm();
  const pv = await A.api('clips.remove.preview');
  let answer = 'no';
  if (pv.has_argvs) {
    let detail = tr('clips_remove_packages_hint', 'Affected: {0}').replace('{0}', pv.packages.join(', '));
    if (pv.removable.length || pv.blocked.length) {
      detail = '';
      if (pv.removable.length) {
        detail += tr('clips_remove_will_go', 'These would be removed: {0}').replace('{0}', pv.removable.join(', '));
      }
      if (pv.blocked.length) {
        const held = pv.blocked.map(b => (b.holders.length
          ? `  • ${b.package} — ${b.holders.join(', ')}` : `  • ${b.package}`)).join('\n');
        detail += (detail ? '\n\n' : '') + tr('clips_remove_held',
          'These would stay, because other software still needs them:') + '\n' + held;
      }
    }
    const info = detail + (pv.command
      ? '\n\n' + tr('clips_remove_command', 'The command this runs:') + '\n' + pv.command : '');
    const picked = await messageBox({
      title: tr('clips_uninstall', 'Uninstall'),
      text: tr('clips_remove_packages_q', 'Also remove the packages Clips installed?'),
      info, selectable: true,
      buttons: [{ label: 'Yes', value: 'yes' }, { label: 'No', value: 'no', accent: true },
                { label: A.t('ui', 'cancel'), value: 'cancel' }],
    });
    // Escape on a Yes/No/Cancel box is Cancel.
    if (picked === undefined || picked === 'cancel') return false;
    answer = picked;
  }
  const res = await A.api('clips.remove.run', { answer });
  const lines = [];
  if (res.gone.length) lines.push(tr('clips_removed', 'Removed: {0}').replace('{0}', res.gone.join(', ')));
  if (res.kept.length) {
    lines.push(tr('clips_removal_kept',
      'Kept, because other software on this machine still needs them: {0}').replace('{0}', res.kept.join(', ')));
  }
  if (lines.length) {
    await messageBox({ title: tr('clips_uninstall', 'Uninstall'), text: lines.join('\n\n'), selectable: true,
      buttons: [{ label: 'OK', value: true, accent: true }] });
  }
  return true;
}
