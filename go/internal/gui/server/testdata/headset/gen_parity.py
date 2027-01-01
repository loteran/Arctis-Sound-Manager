"""Writes parity.json for the Devices page handlers (api_headset*.go): the
real PySide6 widgets (offscreen) fed synthetic and profile-derived payloads.

Run from the repo root with a throwaway HOME (the widgets touch ~/.config):
  HOME=$(mktemp -d) QT_QPA_PLATFORM=offscreen \
    python3 go/internal/gui/server/testdata/headset/gen_parity.py
Nothing is sent to the daemon: every D-Bus write and list request is stubbed.
"""
import itertools
import json
import os
import random
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, 'src')
from PySide6.QtWidgets import QApplication  # noqa: E402

app = QApplication([])

from arctis_sound_manager.gui import dbus_wrapper as dw  # noqa: E402

dw.DbusWrapper.change_setting = staticmethod(lambda *a, **k: None)
dw.DbusWrapper.request_list_options = staticmethod(lambda *a, **k: None)
dw.call_status_method = lambda *a, **k: None
import arctis_sound_manager.telemetry as tel  # noqa: E402

tel.maybe_send = lambda *a, **k: None

from arctis_sound_manager.config import load_device_configurations  # noqa: E402
from arctis_sound_manager.gui import button_map_widget, headset_cards  # noqa: E402
from arctis_sound_manager.gui import probe_dialog as pd  # noqa: E402
from arctis_sound_manager.gui.headset_page import HeadsetPage  # noqa: E402
from arctis_sound_manager.i18n import I18n  # noqa: E402
from arctis_sound_manager.power_status import extract_power_status  # noqa: E402

rng = random.Random(7)
out = {}

# ── cards ────────────────────────────────────────────────────────────────────
payloads = []
for dev in load_device_configurations():
    configs = {c.name: c.to_dict() for c in itertools.chain.from_iterable(dev.settings.values())}
    values = {c.name: c.default_value for c in itertools.chain.from_iterable(dev.settings.values())}
    payloads.append({'settings_config': configs, 'device': values, 'general': {}})

NAMES = ['volume_limiter', 'mic_volume', 'noise_cancelling', 'anc_level', 'transparent_level',
         'noise_level', 'pm_shutdown', 'wear_sense', 'left_1_tap', 'right_2_tap', 'left_hold',
         'right_med_hold', 'left_4_tap', 'station_volume', 'sidetone', 'eq_preset', 'bt_power']
SECTIONS = ['headset', 'microphone', 'audio', 'station', 'buttons', None, 'power', 7]
for _ in range(300):
    configs, values = {}, {}
    for name in rng.sample(NAMES, rng.randint(0, len(NAMES))):
        if True:  # the widgets require a dict per setting
            c = {'type': rng.choice(['toggle', 'slider', 'button_group', 'select', '', None]),
                 'default_value': 0}
            c.update({'toggle': {'values': {'on': 1, 'off': 0}},
                      'slider': {'min': 0, 'max': 10, 'step': 1},
                      'button_group': {'values_mapping': {'0': 'off', '1': 'on'}},
                      'select': {'options_source': 'pulse_audio_devices'}}.get(c['type'], {}))
            if rng.random() < 0.85:
                c['section'] = rng.choice(SECTIONS)
            if rng.random() < 0.15:
                c['hidden'] = rng.choice([True, False, 1, 0])
            configs[name] = c
        if rng.random() < 0.85:
            values[name] = rng.choice([0, 1, True])
    payloads.append({'settings_config': configs if rng.random() < 0.95 else {},
                     'device': values, 'general': {}})

cards = []
for p in payloads:
    page = HeadsetPage()
    page.update_settings(p)
    cards.append({
        'settings': p,
        'groups': [{'section': s, 'names': list(n), 'button_map': button_map_widget.fits(n)}
                   for s, n in page._card_groups],
        'transparency_fallback': page._anc_widget._level_row_fallback,
        'anc_visible': not page._anc_section.isHidden(),
    })
    page.deleteLater()
out['cards'] = cards

# ── tiles ────────────────────────────────────────────────────────────────────
headset_cards._tile_caption = lambda key: key
I18n.translate = staticmethod(lambda section, key: f'{key}')
KEYS = ['headset_battery_charge', 'left_bud_battery', 'right_bud_battery', 'media_mix', 'chat_mix',
        'mic_status', 'headset_power_status', 'bluetooth_power_status', 'cable_charging',
        'case_battery_charge', 'anc_level', 'noise_cancelling', 'charge_slot_battery_charge', 'misc']
VALUES = [0, 48, 100, 150, -3, 33, 49.5, 2.0, 1e20, 0.00001, True, False, 'on', 'muted', None, 'cable_charging']
statuses = [{}, {'headset': {}},
            {"headset": {"headset_power_status": {"value": "on", "type": "label"},
                         "headset_battery_charge": {"value": 48, "type": "percentage"},
                         "chat_mix": {"value": 100, "type": "percentage"},
                         "media_mix": {"value": 100, "type": "percentage"},
                         "cable_charging": {"value": "off", "type": "label"}},
             "mic": {"mic_status": {"value": "muted", "type": "label"}},
             "bluetooth": {"bluetooth_power_status": {"value": "on", "type": "label"},
                           "bluetooth_auto_mute": {"value": "off", "type": "label"}}}]
for _ in range(400):
    st = {}
    for cat in rng.sample(['headset', 'mic', 'bluetooth', 'case', 'x'], rng.randint(0, 4)):
        if rng.random() < 0.05:
            st[cat] = rng.choice([None, 'x', 4])
            continue
        st[cat] = {}
        for k in rng.sample(KEYS, rng.randint(0, 8)):
            if rng.random() < 0.05:
                st[cat][k] = rng.choice([None, 3])
            else:
                st[cat][k] = {'value': rng.choice(VALUES), 'type': rng.choice(['percentage', 'label'])}
    statuses.append(st)
tiles = []
for st in statuses:
    w = headset_cards.StatusTiles()
    w.update_status(st)
    shown = [t for t in w._tiles if not t.isHidden()]
    tiles.append({
        'status': st,
        'tiles': [{'caption': t.caption.text(), 'value': t.value.text(),
                   'icon': os.path.basename(t._icon_path),
                   'bar': t.bar.value() if not t.bar.isHidden() else None} for t in shown],
        'columns': headset_cards.tile_columns(w._laid_out_count) if w._laid_out_count >= 0 else None,
        'chatmix': w.chatmix.bar.value() if not w.chatmix.isHidden() else None,
        'visible': not w.isHidden(),
        'power': extract_power_status(st).value,
    })
    w.deleteLater()
out['tiles'] = tiles
out['columns'] = [headset_cards.tile_columns(n) for n in range(0, 40)]

# ── probe ────────────────────────────────────────────────────────────────────
def frame(op=None):
    b = [rng.randint(0, 255) for _ in range(rng.randint(0, 6))]
    if op is not None and rng.random() < 0.6:
        b.insert(rng.choice([0, 1]) if b else 0, op)
    return ' '.join(f'{x:02x}' for x in b)


probes = [{'ok': False, 'error': 'dbus_timeout (is asm-daemon running?)'}, {'ok': True, 'replies': []}, {}]
for _ in range(150):
    replies = []
    for i in range(rng.randint(0, 5)):
        op = rng.randint(0, 255)
        e = {'name': rng.choice([f'q{i}', 'battery', 'ünïcode "x"', 'tab\tname']),
             'sent': ' '.join(f'{x:02x}' for x in [0x06, op])}
        if rng.random() < 0.7:
            e['frames'] = [frame(op) for _ in range(rng.randint(0, 3))]
        if rng.random() < 0.2:
            e['feature'] = frame(op)
        if rng.random() < 0.5:
            e['fields'] = {'level': 1, 'x': [2, 2]}
        if rng.random() < 0.05:
            del e['name']
        replies.append(e)
    r = {'ok': rng.random() < 0.8, 'replies': replies, 'pid': '0x22a1', 'f': 1.5}
    if rng.random() < 0.2:
        del r['ok']
    probes.append(r)
probe_cases = []
for r in probes:
    raw = json.dumps(r)  # what the daemon sends (ensure_ascii)
    res = json.loads(raw)
    probe_cases.append({'raw': raw, 'summary': [[n, a] for n, a in pd.summarize_probe(res)],
                        'hint': pd.probe_hint_key(res), 'markdown': pd.probe_markdown(res)})
out['probe'] = probe_cases

# ── hidraw holders on a fake /proc ───────────────────────────────────────────
spec = [
    {'pid': 100, 'comm': 'headsetcontrol', 'cmdline': ['headsetcontrol', '-b'], 'fds': ['/dev/hidraw3', '/dev/null', '/dev/hidraw1', '/dev/hidraw3']},
    {'pid': 7, 'comm': 'openrgb', 'cmdline': ['/usr/bin/openrgb'], 'fds': ['/dev/hidraw0']},
    {'pid': 200, 'comm': 'asm-daemon', 'cmdline': ['asm-daemon'], 'fds': ['/dev/hidraw3']},
    {'pid': 201, 'comm': 'python3', 'cmdline': ['python3', '-m', 'arctis_sound_manager.gui'], 'fds': ['/dev/hidraw3']},
    {'pid': 202, 'comm': 'ArctisTool', 'cmdline': ['x'], 'fds': ['/dev/hidraw2']},
    {'pid': 203, 'comm': 'bash', 'cmdline': ['/opt/asm-gui', 'x'], 'fds': ['/dev/hidraw2']},
    {'pid': 204, 'comm': 'node', 'cmdline': ['node', '/x/arctis-sound-manager/y'], 'fds': ['/dev/hidraw2']},
    {'pid': 205, 'comm': 'quiet', 'cmdline': ['quiet'], 'fds': ['/dev/null']},
    {'pid': 206, 'comm': 'nofd', 'cmdline': ['nofd'], 'fds': None},
    {'pid': 207, 'comm': None, 'cmdline': ['nocomm'], 'fds': ['/dev/hidraw5']},
    {'pid': 999, 'comm': 'self', 'cmdline': ['self'], 'fds': ['/dev/hidraw9']},
    {'pid': 'self', 'comm': 'notapid', 'cmdline': ['x'], 'fds': ['/dev/hidraw9']},
]


def build_proc(root: Path, spec):
    for p in spec:
        d = root / str(p['pid'])
        d.mkdir()
        if p['comm'] is not None:
            (d / 'comm').write_text(p['comm'] + '\n')
        (d / 'cmdline').write_text('\0'.join(p['cmdline']) + '\0')
        if p['fds'] is not None:
            (d / 'fd').mkdir()
            for i, t in enumerate(p['fds']):
                os.symlink(t, d / 'fd' / str(i))


with tempfile.TemporaryDirectory() as tmp:
    build_proc(Path(tmp), spec)
    holders = pd.scan_hidraw_holders(Path(tmp), own_pids={999})
out['holders'] = {'spec': spec, 'own': [999], 'holders': [list(h) for h in holders],
                  'names': ', '.join(sorted({f'{n} (pid {p})' for p, n, _ in holders}))}

Path(__file__).with_name('parity.json').write_text(json.dumps(out, indent=1))
print(len(cards), 'cards', len(tiles), 'tiles', len(probe_cases), 'probes', len(holders), 'holders')
