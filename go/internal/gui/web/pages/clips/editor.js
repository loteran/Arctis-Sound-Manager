// clip_editor.ClipEditor: trim a clip, set its channel levels, and export it
// at a share size; clip_share_dialog.ClipShareDialog once the export is done.

import { asm, dragFiles, mmss, pyFixed, tr } from './util.js';
import { DEFAULT_TAIL_S, LENGTH_PRESETS_S, TrimBand } from './trim_band.js';

const SIZE_LABELS = ['Original quality', '10 MB', '25 MB', '50 MB', '100 MB'];
const CHANNEL_COLOURS = ['#ff5a1f', '#3fa7ff', '#3fb950', '#d29922', '#bc8cff', '#f778ba'];

// slider_gain: a squared taper, the same gain the export applies.
function sliderGain(position) {
  const p = Math.max(0, Math.min(100, Math.trunc(position))) / 100;
  return Math.round(p * p * 10000) / 10000;
}

// _Choices: a row of exclusive buttons; the None/0 option starts checked.
function choices(options, onChange) {
  const { h } = asm();
  let value = options.some(o => o.value == null) ? null : options[0]?.value;
  const btns = options.map(o => {
    const b = h('button', { class: 'clips-choice', onclick: () => {
      value = o.value; btns.forEach(x => x.classList.toggle('checked', x === b)); onChange();
    } }, o.label);
    if (o.value === value) b.classList.add('checked');
    return b;
  });
  const el = h('div', { class: 'clips-choices' }, btns);
  el.value = () => value;
  return el;
}

let openOne = null;

export async function openEditor(path, onClosed) {
  if (openOne) return;
  openOne = true;
  try {
    const A = asm();
    const data = await A.api('clips.editor.open', { path });
    new ClipEditor(data, onClosed);
  } catch (e) {
    openOne = null;
    asm().toast(String(e.message || e));
  }
}

class ClipEditor {
  constructor(d, onClosed) {
    const A = asm(), { h } = A;
    this.d = d; this.onClosed = onClosed;
    this.duration = d.duration;
    this.seekedToStart = false;
    this.audios = [];
    this.gains = [];
    this.ctx = null;

    // ── preview ──
    let preview;
    if (d.hooks) {
      this.video = h('video', { class: 'clips-video', preload: 'auto', src: d.video });
      this.video.addEventListener('click', () => this.togglePlay());
      this.video.addEventListener('timeupdate', () => this.onPosition());
      this.video.addEventListener('loadedmetadata', () => this.onMediaDuration());
      preview = h('div', { class: 'clips-preview' }, this.video,
        h('div', { class: 'clips-hint small' }, tr('clip_preview_hint',
          'Click to play or pause. Drag the playhead on the band below to scrub.')));
    } else {
      preview = h('div', { class: 'clips-preview clips-hint' }, tr('clip_no_preview',
        'Preview unavailable (Qt Multimedia not installed) — trimming and levels still work.'));
    }

    // ── trim ──
    this.band = new TrimBand(this.duration, { onRange: () => this.updateEstimate(), onScrub: s => this.seek(s) });
    if (d.trim) this.band.setRange(d.trim[0], d.trim[1]);
    this.trimLabel = h('span', { class: 'clips-trim-label muted' });
    const preset = (text, fn) => h('button', { class: 'clips-preset', onclick: fn }, text);
    const trim = h('div', { class: 'clips-trim' },
      h('div', { class: 'clips-hint small' }, tr('clip_trim_hint', 'Opens on the last {n} seconds. Drag the lit block ' +
        'to move it, its edges to resize it, or anywhere else to scrub.').replace('{n}', pyFixed(DEFAULT_TAIL_S))),
      this.band.canvas,
      h('div', { class: 'clips-row' }, h('span', {}, tr('clip_trim', 'Trim:')),
        LENGTH_PRESETS_S.map(s => preset(`${pyFixed(s)}s`, () => this.band.selectLast(s))),
        preset(tr('clip_trim_all', 'All'), () => this.band.selectAll()),
        h('div', { class: 'clips-stretch' }), this.trimLabel));

    // ── channels ──
    this.rows = [];
    let tracks;
    if (!d.tracks.length) {
      tracks = h('div', {}, tr('clip_no_tracks', 'No audio tracks found.'));
    } else {
      const grid = h('div', { class: 'clips-channels' });
      d.tracks.forEach((t, i) => {
        const colour = CHANNEL_COLOURS[i % CHANNEL_COLOURS.length];
        const slider = h('input', { type: 'range', min: '0', max: '100', value: String(t.position), class: 'clips-fader' });
        slider.style.setProperty('--ACCENT', colour); slider.style.setProperty('--ACCENT2', colour);
        A.syncRange(slider);
        const level = h('span', { class: 'clips-level' });
        const mute = h('button', { class: 'clips-mute' + (t.muted ? ' checked' : '') }, tr('clip_mute', 'Mute'));
        const silent = h('span', { class: 'muted clips-silent' });
        const row = { name: t.name, slider, mute, level, silent };
        slider.addEventListener('input', () => this.levelsChanged());
        mute.addEventListener('click', () => { mute.classList.toggle('checked'); this.levelsChanged(); });
        grid.append(h('span', { class: 'clips-ch-name' }, h('span', { style: { color: colour } }, '●'), '  ', t.name),
          slider, level, mute, silent);
        this.rows.push(row);
      });
      tracks = h('div', {},
        h('div', { class: 'clips-row' }, h('b', {}, tr('clip_tracks', 'Audio channels')), h('div', { class: 'clips-stretch' }),
          h('span', { class: 'muted small' }, tr('clip_channels_hint',
            'All channels play together — mute the ones you do not want. This is exactly what gets exported.'))),
        grid);
    }

    // ── export row ──
    this.size = choices(d.sizes.map((v, i) => ({ label: SIZE_LABELS[i] ?? `${v} MB`, value: v })), () => this.updateEstimate());
    this.fps = choices(d.fps_options.map(o => ({
      label: o.label || (o.key === 'clip_fps_source' ? tr('clip_fps_source', 'As recorded')
        : tr('clip_fps_original', '{n} fps (original)').replace('{n}', o.n)),
      value: o.value || null,
    })), () => this.updateEstimate());
    this.fps.title = tr('clip_fps_hint', 'The screen is captured whenever it changes, so a recording holds whatever ' +
      'rate it managed. Choosing one here re-encodes the clip to hold it exactly — use it if a clip plays back unevenly.');
    this.exportBtn = h('button', { class: 'accent', onclick: () => this.export() }, tr('clip_export', 'Export'));
    const openBtn = h('button', { onclick: () => A.api('clips.open_external', { path: d.path }) },
      tr('clip_open_player', 'Open in player'));
    this.status = h('div', { class: 'clips-text clips-editor-status' });

    const closeBtn = h('button', { class: 'clips-close', title: 'Close', onclick: () => this.close() }, '✕');
    this.dialog = h('div', { class: 'dialog clips-editor' },
      h('div', { class: 'clips-row' }, h('b', {}, `${tr('clips_edit', 'Edit clip')} — ${d.name}`),
        h('div', { class: 'clips-stretch' }), closeBtn),
      preview, trim, tracks,
      h('div', { class: 'clips-row' }, h('span', {}, tr('clip_size', 'Share size:')), this.size,
        h('span', { class: 'clips-gap' }), h('span', {}, tr('clip_fps', 'Frame rate:')), this.fps),
      h('div', { class: 'clips-row' }, h('div', { class: 'clips-stretch' }), openBtn, this.exportBtn),
      this.status);
    this.back = h('div', { class: 'dialog-backdrop' }, this.dialog);
    this.onKey = e => {
      const backs = document.querySelectorAll('.dialog-backdrop');
      if (backs[backs.length - 1] !== this.back) return;   // a box on top of the editor has the keys
      if (e.key === 'Escape') { e.preventDefault(); this.close(); }
      else if (e.key === ' ' && !['INPUT', 'BUTTON'].includes(e.target.tagName)) { e.preventDefault(); this.togglePlay(); }
    };
    document.addEventListener('keydown', this.onKey);
    document.body.append(this.back);
    requestAnimationFrame(() => this.band.paint());

    this.levelsChanged();
    this.updateEstimate();
    if (d.tracks.length) this.prepTracks();
  }

  // ── playback ──
  playing() { return this.video && !this.video.paused; }
  position() { return this.video ? this.video.currentTime : 0; }

  togglePlay() {
    if (!this.video) return;
    if (this.playing()) { this.video.pause(); this.audios.forEach(a => a.pause()); return; }
    let pos = this.position();
    if (!(this.band.start <= pos && pos < this.band.end)) { pos = this.band.start; this.video.currentTime = pos; }
    this.ctx?.resume();
    this.video.play();
    this.audios.forEach(a => { a.currentTime = pos; a.play().catch(() => {}); });
  }

  seek(seconds) {
    if (!this.video) return;
    const s = Math.max(0, seconds);
    this.video.currentTime = s;
    this.audios.forEach(a => { a.currentTime = s; });
  }

  onPosition() {
    const pos = this.position();
    this.band.setPosition(pos);
    if (this.playing()) {
      // _ChannelMixer.resync: pull a channel back once it drifts.
      this.audios.forEach(a => { if (Math.abs(a.currentTime - pos) > 0.08) a.currentTime = pos; });
      if (pos >= this.band.end) {
        this.video.pause(); this.audios.forEach(a => a.pause());
        this.seek(this.band.start);
      }
    }
  }

  onMediaDuration() {
    const length = this.video.duration;
    if (Number.isFinite(length) && length > 0 && Math.abs(length - this.duration) > 0.25) {
      this.duration = length;
      this.band.setDuration(length);
      if (this.d.trim && this.d.trim[1] <= length + 0.5) this.band.setRange(this.d.trim[0], this.d.trim[1]);
    }
    if (!this.seekedToStart && this.band.start > 0) { this.seekedToStart = true; this.seek(this.band.start); }
  }

  // ── channels ──
  mix() {
    return this.rows.map(r => ({ name: r.name, position: +r.slider.value, muted: r.mute.classList.contains('checked') }));
  }

  levelsChanged() {
    this.applyLevels();
    this.updateEstimate();
  }
  applyLevels() {
    this.rows.forEach((r, i) => {
      const muted = r.mute.classList.contains('checked');
      r.level.textContent = muted ? tr('clip_muted', 'muted') : `${r.slider.value}%`;
      if (this.gains[i]) this.gains[i].gain.value = muted ? 0 : sliderGain(+r.slider.value);
    });
  }

  async prepTracks() {
    const A = asm();
    let files = [];
    try { files = await A.api('clips.editor.split', { id: this.d.id }); } catch { files = []; }
    if (!document.body.contains(this.back)) return;
    if (files.length && this.video) {
      // Every channel plays together through its own gain (above unity too).
      this.ctx = new AudioContext();
      files.forEach(url => {
        const a = new Audio(url);
        a.preload = 'auto';
        const node = this.ctx.createMediaElementSource(a);
        const gain = this.ctx.createGain();
        node.connect(gain).connect(this.ctx.destination);
        this.audios.push(a); this.gains.push(gain);
      });
      this.video.muted = true;
      this.applyLevels();
      const pos = this.playing() ? this.position() : this.band.start;
      this.audios.forEach(a => { a.currentTime = pos; if (this.playing()) a.play().catch(() => {}); });
    } else {
      this.warn(!this.d.has_ffmpeg
        ? tr('clip_no_ffmpeg', 'ffmpeg is not installed, so clips cannot be exported and the preview plays one track only.')
        : tr('clip_no_channel_preview', "Could not separate this clip's channels, so the preview plays one track and " +
          'the level sliders only affect the export.'));
    }
    let flags = [];
    try { flags = await A.api('clips.editor.scan', { id: this.d.id }); } catch { flags = []; }
    if (!document.body.contains(this.back)) return;
    let audible = false;
    flags.forEach((s, i) => {
      if (this.rows[i]) this.rows[i].silent.textContent = s ? tr('clip_track_silent', 'silent') : '';
      audible = audible || !s;
    });
    if (flags.length && !audible) {
      this.warn(tr('clip_all_silent', 'Every audio channel in this clip is empty. Check that ' +
        'the game and chat are routed through the Sonar channels on the Home page.'));
    }
  }

  // A warning found while preparing the clip; an export's own status wins.
  warn(text) { if (!this.exporting) this.status.textContent = '⚠ ' + text; }

  // ── export ──
  async updateEstimate() {
    if (!this.trimLabel) return;
    const target = this.size.value(), start = this.band.start, end = this.band.end;
    const length = Math.max(0, end - start);
    this.trimLabel.textContent = `${mmss(start)} – ${mmss(end)}  (${length.toFixed(1)}s)`;
    // While an export runs, the status line and the button are its own.
    if (this.exporting) return;
    const seq = (this.estSeq = (this.estSeq || 0) + 1);
    if (!target) {
      this.status.textContent = !this.fps.value() ? '' : tr('clip_fps_reencode',
        'Fixing the frame rate re-encodes the clip — this takes longer than a plain export.');
      this.exportBtn.disabled = false;
      return;
    }
    const r = await asm().api('clips.editor.estimate', { target, length, tracks: Math.max(1, this.rows.length) });
    if (seq !== this.estSeq || this.exporting) return;
    if (r.error) { this.status.textContent = '⚠ ' + r.error; this.exportBtn.disabled = true; return; }
    this.status.textContent = tr('clip_estimate', 'About {kbps} kbit/s video at this length.').replace('{kbps}', String(r.kbps));
    this.exportBtn.disabled = false;
  }

  async export() {
    if (this.exporting) return;
    const A = asm();
    this.exporting = true;
    this.exportBtn.disabled = true;
    this.estSeq = (this.estSeq || 0) + 1;
    this.status.textContent = tr('clip_exporting', 'Exporting…');
    let r;
    try {
      r = await A.api('clips.editor.export', { id: this.d.id, start: this.band.start, end: this.band.end,
        mix: this.mix(), target: this.size.value() || 0, fps: this.fps.value() || 0 });
    } catch (e) { r = { error: String(e.message || e) }; }
    this.exporting = false;
    this.exportBtn.disabled = false;
    if (r.error || r.failed) {
      this.status.textContent = '⚠ ' + (r.error || tr('clip_export_failed', 'Export failed.'));
      return;
    }
    this.status.textContent = tr('clip_exported', 'Exported:') + ` ${r.name} (${r.size_mb.toFixed(1)} MB)`;
    shareDialog(r);
  }

  close() {
    if (this.closed) return;
    this.closed = true;
    this.video?.pause();
    this.audios.forEach(a => { a.pause(); a.src = ''; });
    this.ctx?.close();
    if (this.video) { this.video.removeAttribute('src'); this.video.load(); }
    document.removeEventListener('keydown', this.onKey);
    this.back.remove();
    openOne = null;
    asm().api('clips.editor.close', { id: this.d.id, remember: true, start: this.band.start, end: this.band.end, mix: this.mix() })
      .finally(() => this.onClosed?.());
  }
}

// ClipShareDialog: the finished file, and the ways out of here.
function shareDialog(info) {
  const A = asm(), { h } = A;
  const dragHint = tr('clip_share_drag_hint', 'Drag this into Discord, a browser, anywhere');
  const card = h('div', { class: 'clips-share-card', draggable: 'true', title: dragHint });
  if (info.thumb) {
    const img = h('img', { src: info.thumb, alt: '', draggable: 'false' });
    img.onerror = () => { card.replaceChildren('📎'); };
    card.append(img);
  } else {
    card.textContent = '📎';
  }
  card.addEventListener('dragstart', e => dragFiles(e, [info]));
  const detail = h('div', { class: 'muted small clips-center' }, `${info.name}   ·   ${info.size_mb.toFixed(1)} MB`);
  const copy = h('button', { onclick: async () => {
    const r = await A.api('clips.share.copy', { path: info.path });
    if (!r.copied) { try { await navigator.clipboard.writeText(info.path); } catch { /* headless */ } }
    detail.textContent = tr('clip_share_copied', 'Copied — paste it anywhere.');
  } }, tr('clip_share_copy', 'Copy file'));
  const folder = h('button', { onclick: () => A.api('clips.share.folder', { path: info.path }) }, tr('clip_share_folder', 'Open folder'));
  const body = h('div', { class: 'clips-share' },
    h('div', { class: 'clips-share-title' }, tr('clip_share_title', 'Share clip')),
    h('div', { class: 'clips-share-ready' }, tr('clip_share_ready', 'Your clip is ready to share.')),
    h('div', { class: 'clips-center' }, card),
    h('div', { class: 'muted small clips-center' }, dragHint),
    detail,
    h('div', { class: 'clips-row' }, copy, folder));
  return A.dialog(body, [{ label: tr('clip_share_done', 'Done'), value: true, accent: true }]);
}
