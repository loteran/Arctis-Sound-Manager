// gui/health_strip.py: one-line audio/USB health summary, the "audio
// stalled" banner with its Repair button, the auto-repair note and the
// dismissible settings findings. Polls GetHealth every 2 s while the page is
// shown (30 s while the daemon has no GetHealth).

const STATE_COLORS = { ok: '#04C5A8', warn: '#FFA040', bad: '#E04040', unknown: '#8D96AA' };

export function healthStrip(asm) {
  const { h, t, api } = asm;
  const labels = {};
  const row = h('div', { class: 'health-row' });
  for (const key of ['pipewire', 'filter_chain', 'usb', 'headset']) {
    labels[key] = h('span', { class: 'health-item' });
    row.append(labels[key]);
  }
  const bannerLbl = h('span', { class: 'grow' });
  const repairBtn = h('button', { class: 'health-repair' });
  const banner = h('div', { class: 'health-banner', hidden: true }, bannerLbl, repairBtn);
  const info = h('div', { class: 'health-info', hidden: true });
  const findingsLbl = h('span', { class: 'grow' });
  const dismiss = h('button', { class: 'x-btn' }, '✕');
  const findingsRow = h('div', { class: 'health-findings', hidden: true }, findingsLbl, dismiss);
  const el = h('div', { class: 'health-strip', hidden: true }, row, banner, info, findingsRow);

  let repairRunning = false, sticky = false, stickyTimer = null;
  let dismissed = null, lastRaw = null, timer = null, running = false;

  function texts() {
    bannerLbl.textContent = t('ui', 'health_stalled');
    if (!repairRunning) repairBtn.textContent = t('ui', 'health_repair');
  }
  texts();

  function update(res) {
    if (!res) { lastRaw = null; el.hidden = true; return; }
    lastRaw = res.raw;
    const view = res.view;
    for (const item of view.items) {
      let text = t('ui', 'health_' + item.key);
      if (item.detail) text += ` (${item.detail})`;
      labels[item.key].replaceChildren(
        h('span', { style: { color: STATE_COLORS[item.state] } }, '●'), ' ',
        h('span', { class: 'muted' }, text));
    }
    if (!repairRunning) {
      banner.hidden = !view.stalled;
      if (view.auto_repaired_at) {
        info.textContent = t('ui', 'health_auto_repaired', { time: view.auto_repaired_at });
        info.hidden = false;
      } else if (!sticky) {
        info.hidden = true;
      }
    }
    const findings = JSON.stringify(view.findings);
    if (view.findings.length && findings !== dismissed) {
      findingsLbl.textContent = t('ui', 'health_findings', { items: view.findings.join('; ') });
      findingsRow.hidden = false;
    } else {
      findingsRow.hidden = true;
    }
    el.hidden = false;
  }

  repairBtn.addEventListener('click', async () => {
    if (repairRunning) return;
    repairRunning = true;
    repairBtn.disabled = true;
    repairBtn.textContent = t('ui', 'health_repairing');
    sticky = false;
    let result;
    try { result = await api('home.repair'); } catch { result = null; }
    repairRunning = false;
    repairBtn.disabled = false;
    repairBtn.textContent = t('ui', 'health_repair');
    if (result && result.ok) {
      banner.hidden = true;
      info.textContent = t('ui', 'health_repair_ok');
    } else {
      info.textContent = t('ui', 'health_repair_failed', { error: (result && result.error) || 'unknown' });
    }
    sticky = true;
    info.hidden = false;
    clearTimeout(stickyTimer);
    stickyTimer = setTimeout(() => { sticky = false; }, 15000);
  });
  dismiss.addEventListener('click', () => {
    if (lastRaw) dismissed = JSON.stringify((lastRaw.settings_findings || []).filter(f => f).map(String));
    findingsRow.hidden = true;
  });

  async function loop() {
    if (!running) return;
    let res = null;
    try { res = await api('home.health'); } catch { res = null; }
    if (!running) return;
    update(res);
    timer = setTimeout(loop, res ? 2000 : 30000);
  }
  return {
    el,
    start() { if (running) return; running = true; loop(); },
    stop() { running = false; clearTimeout(timer); },
    retranslate() { texts(); },
  };
}
