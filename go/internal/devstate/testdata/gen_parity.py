"""Writes parity.json: device_state.py's getters after random set/clear calls.
Run from the repo root: python3 go/internal/devstate/testdata/gen_parity.py"""
import json
import random
import sys
from pathlib import Path

sys.path.insert(0, 'src')
from arctis_sound_manager import device_state as ds  # noqa: E402

rng = random.Random(3)
PCMS = ['', 'alsa_output.usb-SteelSeries_Arctis-00.pro-output-1', 'alsa_output.x.analog-stereo',
        'alsa_output.usb-SteelSeries_Arctis-00.pro-output-0']
NAMES = ['', 'SteelSeries Arctis Nova Pro Wireless', 'Arctis 7+', 'SteelSeries SteelSeries Arctis',
         'Generic audio device', 'SteelSeries']
ops = []
for _ in range(400):
    if rng.random() < 0.2:
        ds.clear()
        op = {'op': 'clear'}
    else:
        args = [rng.choice(PCMS), rng.choice(PCMS), rng.choice(PCMS),
                rng.choice(['hesuvi', 'sonar', '']), rng.choice(NAMES), rng.choice(['', 'Arctis', 'Headset'])]
        ds.set_current_device(*args)
        op = {'op': 'set', 'args': args}
    op['state'] = [ds.is_device_set(), ds.get_physical_out_game(), ds.get_physical_out_chat(),
                   ds.get_physical_out(), ds.get_physical_in(), ds.get_spatial_engine(),
                   ds.get_device_name(), ds.get_channel_label()]
    ops.append(op)
out = Path(__file__).parent / 'parity.json'
out.write_text(json.dumps(ops))
print(len(ops), 'ops ->', out)
