"""Writes parity.json: telemetry.py's consent file as ruamel's safe dumper
writes it. Run from the repo root:
python3 go/internal/gui/server/testdata/settings/gen_parity.py"""
import io
import json
from pathlib import Path
from ruamel.yaml import YAML

y = YAML(typ='safe')
cases = []
for d in [{'consent': False}, {'consent': True},
          {'last_sent': '2026-01-01', 'consent': True, 'installation_id': '0123456789abcdef0123456789abcdef'},
          {'installation_id': '3f1c2a9e-4b7d-4c1e-9a77-1d2e3f4a5b6c', 'consent': False},
          {'consent': True, 'x': 'yes', 'n': None, 'z': 'a: b', 'e': '', 'num': '123', 'f': 1.5, 'i': 3}]:
    buf = io.StringIO()
    y.dump(d, buf)
    cases.append({'data': d, 'text': buf.getvalue()})
Path('go/internal/gui/server/testdata/settings/parity.json').write_text(json.dumps(cases, indent=0))
