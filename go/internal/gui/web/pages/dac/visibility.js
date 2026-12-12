// main_app.on_settings_received: the DAC entry of the sidebar shows only
// while the daemon reports has_dac (hidden until it does), and leaving the
// page for Home when it goes away.

import { onSettings, startFeed } from '../headset/common.js';

let started = false;

export function initDacVisibility(asm) {
  if (started) return;
  started = true;
  startFeed(asm);
  let visible = false;
  let last = null;
  asm.setPageVisible('dac', false);
  onSettings(settings => {
    const key = JSON.stringify(settings);
    if (key === last) return;
    last = key;
    visible = !!(settings && settings.has_dac);
    asm.setPageVisible('dac', visible);
  });
  // The sidebar is rebuilt on a language change: hide the entry again.
  asm.on('language-applied', () => { if (!visible) asm.setPageVisible('dac', false); });
}
