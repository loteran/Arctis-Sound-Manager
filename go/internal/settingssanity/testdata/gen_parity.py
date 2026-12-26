"""Writes parity.json: settings_sanity.check/apply on GeneralSettings
objects holding random (often wrong) values. In-memory only; nothing is
written to disk.
Run from the repo root: python3 go/internal/settingssanity/testdata/gen_parity.py"""
import json
import random
import sys
from pathlib import Path

sys.path.insert(0, 'src')
from arctis_sound_manager import settings_sanity as ss  # noqa: E402
from arctis_sound_manager.settings import GeneralSettings  # noqa: E402

rng = random.Random(8)
KEYS = sorted({c.name for c in GeneralSettings.settings_config + GeneralSettings.dac_settings_config}
              | {'external_output_device', 'redirect_audio_on_disconnect_device', 'preferred_device',
                 'headset_idle_off_minutes'})
NAMES = ['Arctis Nova Pro Wireless', 'arctis nova pro wireless ', 'STRASSE', 'Stra\u00dfe', 'Arctis_Game',
         'arctis_chat', 'Arctis_Media\n', 'effect_input.sonar-game-eq', 'Effect_Input.Sonar-x', 'Arctis_Gamex',
         'alsa_output.usb-Speakers', "it's", '', 'x\ty', 'Arctis_Aux\n\n', 'Caf\u00e9']
NUMS = [0, 1, 2, 3, 5, 7, 10, 11, 30, 300, 301, 1024, 2048, -1, 2.0, True, False, '5', None, 15, 45, 90, 100]
cases = []
for _ in range(1500):
    g = GeneralSettings()
    for k in KEYS:
        if rng.random() < 0.35:
            if k in ('external_output_device', 'redirect_audio_on_disconnect_device', 'preferred_device'):
                v = rng.choice(NAMES + [None, 5])
            else:
                v = rng.choice(NUMS)
            setattr(g, k, v)
    values = {k: getattr(g, k, None) for k in KEYS}
    headset = rng.sample(NAMES, rng.randint(0, 3))
    ids = rng.sample(['1038:12e0', '1038:2202:abc', 'Arctis Nova Pro Wireless', "it's"], rng.randint(0, 3))
    findings = ss.check(g, headset_names=set(headset), connected_device_ids=set(ids), available_sinks=set())
    changed = ss.apply(g, findings)
    cases.append({'values': values, 'headset': headset, 'ids': ids,
                  'findings': [{'key': f.key, 'problem': f.problem, 'action': f.action, 'message': f.message,
                                'new_value': f.new_value} for f in findings],
                  'changed': changed, 'after': {k: getattr(g, k, None) for k in KEYS}})
out = Path(__file__).parent / 'parity.json'
out.write_text(json.dumps(cases))
print(len(cases), 'cases ->', out)
