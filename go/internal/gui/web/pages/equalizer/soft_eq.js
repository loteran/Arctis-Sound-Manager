// The Mac's software equaliser: the daemon runs the Game tab on the Mac's
// sound and the Micro tab on the microphone, through BlackHole. Its switches,
// its devices and what it says.

const REFRESH = 3000;

const fill = (text, values) => text.replace(/\{(\w+)\}/g, (m, k) => values[k] ?? m);

export class SoftEqBar {
  constructor(asm) {
    const A = this.A = asm, h = A.h, t = k => A.t('ui', k);
    const row = (toggle, title, label, select) => h('div', { class: 'eq-row' }, toggle,
      h('span', { class: 'eq-bar-title' }, title), h('span', { class: 'eq-stretch' }),
      label && h('span', { class: 'eq-output-lbl' }, label), select);
    const picker = key => {
      const select = h('select', { class: 'eq-output-select' });
      select.addEventListener('change', () => this.set({ [key]: select.value }));
      return select;
    };
    const status = () => h('div', { class: 'soft-eq-status' });
    this.enabled = A.toggle(false, on => this.set({ enabled: on }));
    this.surround = A.toggle(false, on => this.set({ surround: on }));
    this.mic = A.toggle(false, on => this.set({ mic_enabled: on }));
    this.output = picker('output_device');
    this.input = picker('mic_input_device');
    this.outputStatus = status();
    this.micStatus = status();
    const surround = row(this.surround, t('soft_eq_surround'));
    surround.title = t('soft_eq_surround_hint');
    this.el = h('div', { class: 'eq-bar soft-eq' },
      row(this.enabled, t('soft_eq_enable'), t('soft_eq_output'), this.output), surround, this.outputStatus,
      row(this.mic, t('soft_eq_mic_enable'), t('soft_eq_mic_input'), this.input), this.micStatus);
    this.writes = 0;
  }

  // Devices come and go, and it may stop later (the headset unplugged).
  show() {
    clearInterval(this.timer);
    this.timer = setInterval(() => { if (!document.hidden) this.refresh(); }, REFRESH);
    this.refresh();
  }
  hide() { clearInterval(this.timer); }

  async refresh() {
    const writes = this.writes;
    try {
      const view = await this.A.api('softeq.get');
      // Not over a switch the user has just moved.
      if (writes === this.writes) this.update(view);
    } catch (e) { console.error(e); }
  }

  async set(change) {
    const write = ++this.writes;
    try {
      const view = await this.A.api('softeq.set', change);
      if (write === this.writes) this.update(view);
    } catch (e) { this.A.toast(e.message); this.refresh(); }
  }

  fillPicker(select, devices, chosen) {
    const key = JSON.stringify(devices);
    if (select.key !== key) {
      select.key = key;
      select.replaceChildren(this.A.h('option', { value: '' }, this.A.t('ui', 'soft_eq_output_auto')),
        ...devices.map(d => this.A.h('option', { value: d.id }, d.name)));
    }
    if (document.activeElement !== select) select.value = chosen;
  }

  update({ config, outputs, inputs, status }) {
    this.enabled.input.checked = config.enabled;
    this.surround.input.checked = config.surround;
    this.mic.input.checked = config.mic_enabled;
    this.fillPicker(this.output, outputs, config.output_device);
    this.fillPicker(this.input, inputs, config.mic_input_device);

    const t = (k, values = {}) => fill(this.A.t('ui', k), values);
    // The BlackHoles as the switch is now, until the daemon says.
    const loops = ['BlackHole 2ch', 'BlackHole 16ch'];
    if (config.surround) loops.reverse();
    const available = status.available !== false, mic = status.mic || {};
    const loopback = status.loopback || loops[0], micLoopback = mic.loopback || loops[1];
    let text;
    if (!available) text = t('soft_eq_no_daemon');
    else if (status.error) text = status.error;
    else if (status.mode === 'custom') text = t('soft_eq_custom_mode');
    else if (status.running) {
      text = t('soft_eq_running', { output: status.output, loopback });
      if (status.layout === 'unset') text += '\n' + t('soft_eq_layout_unset');
      else if (status.layout) text += '\n' + t('soft_eq_layout', { layout: status.layout });
    } else text = t('soft_eq_off', { loopback });
    this.outputStatus.textContent = text;
    this.outputStatus.classList.toggle('error', available && !!status.error);

    if (!available) text = '';
    else if (mic.error) text = mic.error;
    else if (mic.running) text = t('soft_eq_mic_running', { input: mic.input, loopback: micLoopback });
    else text = t('soft_eq_mic_off', { loopback: micLoopback });
    this.micStatus.textContent = text;
    this.micStatus.classList.toggle('error', available && !!mic.error);
  }
}
