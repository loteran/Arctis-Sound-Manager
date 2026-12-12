"""Record Python outputs for the Equalizer page's Go port (api_equalizer*.go).

Run from the repo root with a throwaway HOME (the module paths are computed
from it at import time):

    HOME=$(mktemp -d) QT_QPA_PLATFORM=offscreen python3 \
        go/internal/gui/server/testdata/equalizer/gen_parity.py

Writes parity.json next to this script.
"""
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[6]
sys.path.insert(0, str(ROOT / "src"))
home = Path(os.environ["HOME"])
assert "arctis" not in str(home).lower() or "tmp" in str(home), "use a temporary HOME"

import arctis_sound_manager.gui.sonar_page as sp  # noqa: E402
from arctis_sound_manager.gui import preset_share as ps  # noqa: E402
from arctis_sound_manager.sonar_pw_diff import diff_filter_conf  # noqa: E402
from arctis_sound_manager.eq_types import EqBand  # noqa: E402

out = {}

# _parse_preset_data
parse_inputs = [
    {"parametricEQ": {"filter1": {"enabled": True, "qFactor": 0.707, "frequency": 100, "gain": 3.5, "type": "peakingEQ"},
                      "filter2": {"enabled": False, "qFactor": 2, "frequency": 4000.5, "gain": -20, "type": "highShelving"},
                      "filter10": {"enabled": True, "qFactor": 1, "frequency": 30000, "gain": 1, "type": "lowPass"}}},
    {"parametricEQ": {"filter1": {"frequency": "abc", "gain": None}, "enabled": True}},
    {"parametricEQ": {}},
    {},
    {"parametricEQ": {"filter3": {"enabled": True, "qFactor": 0.5, "frequency": 250, "gain": 2, "type": "peakingEQ"},
                      "filter1": {"enabled": True, "qFactor": 0.5, "frequency": 50, "gain": -2, "type": "lowShelving"}}},
]
out["parse"] = [{"in": d, "out": [vars(b) if not hasattr(b, "__dataclass_fields__") else
                                   {"freq": b.freq, "gain": b.gain, "q": b.q, "type": b.type, "enabled": b.enabled}
                                   for b in sp._parse_preset_data(d)]} for d in parse_inputs]

# _save_custom_preset
bands = [EqBand(100.123456, 3.333333, 0.70711111, "peakingEQ", True),
         EqBand(12000.0, -4.5, 1.0, "highShelving", False)]
path = sp._save_custom_preset("chat", "My/Préset", bands,
                              macros={"basses": 1.234, "voix": 0.0, "aigus": -2.0},
                              settings={"boost": {"enabled": True, "db": 3.0}})
out["save_custom"] = {"file": Path(path).name if path else sp._preset_path("My/Préset", "[Chat]").name,
                      "text": sp._preset_path("My/Préset", "[Chat]").read_text()}

# preset_share
data = {"parametricEQ": {"filter1": {"enabled": True, "qFactor": 0.707, "frequency": 100.0, "gain": 3.5, "type": "peakingEQ"}},
        "name": "Ünïcode"}
link = ps.build_asm_link("Mé Preset", "output", data)
out["share"] = {"link": link, "decoded": ps.decode_asm_link(link),
                "sanitize": {s: ps.sanitize_filename(s) for s in ["a/b\\c:d*e?f\"g<h>i|j", "  ok  ", "\x01\x02", "", "Nice Name"]},
                "tag": {d: ps.virtual_device_to_tag(d) for d in ["game", "MEDIA", "chat", "Mic", "micro", "other"]}}

# diff_filter_conf
HDR = "      {{ type = builtin name = {n} label = bq_peaking"
CTL = "        control = {{ Freq = {f} Q = {q} Gain = {g} }} }}"
def conf(rows, tail=""):
    lines = ["context.modules = [", "  nodes = ["]
    for n, f, q, g in rows:
        lines += [HDR.format(n=n), CTL.format(f=f, q=q, g=g)]
    lines += ['      { type = ladspa name = rnnoise plugin = /x.so label = noise control = { "VAD Threshold (%)" = 50.0 } }' + tail,
              "  ]", "]"]
    return "\n".join(lines) + "\n"
base = conf([("eq_band_1", 100.0, 0.7, 0.0), ("eq_band_2", 1000.0, 1.0, 2.0)])
cases = [
    (base, base, False),
    (base, conf([("eq_band_1", 100.0, 0.7, 3.5), ("eq_band_2", 1000.0, 1.0, 2.0)]), False),
    (base, conf([("eq_band_1", 120.0, 0.5, 0.0), ("eq_band_2", 1000.0, 1.0, -2.0)]), False),
    (base, conf([("eq_band_1", 100.0, 0.7, 0.0)]), False),
    (base, conf([("eq_band_X", 100.0, 0.7, 0.0), ("eq_band_2", 1000.0, 1.0, 2.0)]), False),
    (base, base.replace("= 50.0", "= 80.0"), True),
    (base, base.replace("= 50.0", "= 80.0"), False),
    (base, base.replace("/x.so", "/y.so"), True),
]
out["diff"] = [{"old": o, "new": n, "ladspa": l, "out": diff_filter_conf(o, n, ladspa=l)} for o, n, l in cases]

# favorites / macro formats
sp._save_favorites("game", ["Flat", "Ünï"])
sp._save_macro("game", {"basses": 1.5, "voix": 0.0, "aigus": -12.0})
cfg = home / ".config" / "arctis_manager"
out["files"] = {p.name: p.read_text() for p in sorted(cfg.glob("*sonar_*game*.json"))}

Path(__file__).with_name("parity.json").write_text(json.dumps(out, indent=1, ensure_ascii=False) + "\n")
print("wrote parity.json")
