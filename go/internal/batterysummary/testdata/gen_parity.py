"""Writes parity.json: battery_summary.py on synthetic GetStatus payloads,
with I18n.translate replaced by a marker so the lookup itself is visible.
Run from the repo root: python3 go/internal/batterysummary/testdata/gen_parity.py"""
import json
import random
import sys
from pathlib import Path

sys.path.insert(0, 'src')
from arctis_sound_manager import battery_summary as bs  # noqa: E402
from arctis_sound_manager.i18n import I18n  # noqa: E402

I18n.translate = staticmethod(lambda section, key: f'<{section}:{key}>')
rng = random.Random(4)


def entry():
    r = rng.random()
    if r < 0.1:
        return rng.choice([None, 5, 'x', []])
    e = {}
    if rng.random() < 0.9:
        e['value'] = rng.choice([0, 95, 100, 'charging', 'offline', None, 2.5, True, [1]])
    if rng.random() < 0.9:
        e['type'] = rng.choice(['percentage', 'label', 'percentage'])
    return e


cases = []
for _ in range(600):
    st = {}
    r = rng.random()
    if r < 0.05:
        st = rng.choice([None, [], 'x'])
    else:
        if rng.random() < 0.85:
            if rng.random() < 0.1:
                st['headset'] = rng.choice([None, 'x', 3])
            else:
                st['headset'] = {k: entry() for k in ['left_bud_battery', 'right_bud_battery', 'headset_battery_charge']
                                 if rng.random() < 0.7}
        if rng.random() < 0.5:
            st['charging_case'] = rng.choice([None, 'x', {}, {'case_battery_charge': entry()},
                                              {'case_battery_charge': {'value': 55, 'type': 'percentage'}}])
    cases.append({'status': st, 'text': bs.buds_text(st), 'levels': [list(x) for x in bs.buds_levels(st)],
                  'case': bs.case_percent(st)})
out = Path(__file__).parent / 'parity.json'
out.write_text(json.dumps(cases))
print(len(cases), 'cases ->', out)
