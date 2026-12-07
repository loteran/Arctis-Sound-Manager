"""Writes parity.json: hardware_eq.py's output for random curves.
Run from the repo root: python3 go/internal/hweq/testdata/gen_parity.py"""
import json, random, sys
from pathlib import Path
sys.path.insert(0, 'src')
from arctis_sound_manager import hardware_eq as h

random.seed(7)
cases = []
for i in range(400):
    gains = [random.choice([random.randint(-24, 24) / 2, random.uniform(-14, 14)]) for _ in range(10)]
    layout = random.choice(['graphic', 'shelving'])
    enc = random.choice(['decibel_signed', 'offset_binary'])
    opts = {'gain_encoding': enc, 'bands_carry_connection': random.choice([True, False])}
    if random.random() < .5:
        opts['commit_command'] = 0x27
    bands = h.BAND_LAYOUTS[layout](gains)
    frames = h.encode_parametric_eq(bands, **opts)
    elite = h.encode_elite_parametric_eq(h.BAND_LAYOUTS[layout](gains))
    raw = bytes(random.randrange(256) for _ in range(70))
    dec = [b.__dict__ for b in h.decode_eq_preset_data(list(raw), 2, enc)]
    cases.append({'gains': gains, 'layout': layout, 'opts': opts,
                  'frames': [list(f) for f in frames], 'elite': [list(f) for f in elite],
                  'raw': list(raw), 'encoding': enc, 'decoded': dec})
tb = [{'kind': k, 'slot': p.slot, 'frame': h.encode_ten_band_eq(0x1D, p)} for k, ps in h.ONBOARD_PRESETS.items() for p in ps]
out = Path(__file__).parent / 'parity.json'
out.write_text(json.dumps({'cases': cases, 'ten_band': tb}))
print(len(cases), 'cases ->', out)
