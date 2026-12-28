"""Write parity.json: frames and the status the Python daemon parses from them.

Run from the repo root:  python3 go/internal/profile/testdata/gen_parity.py
"""
import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "src"))

from arctis_sound_manager.config import DeviceConfiguration, parsed_status  # noqa: E402
from ruamel.yaml import YAML  # noqa: E402

rng = random.Random(7)
yaml = YAML(typ="safe")
cases = []
for f in sorted((ROOT / "src/arctis_sound_manager/devices").glob("*.yaml")):
    cfg = DeviceConfiguration(yaml.load(f))
    if cfg.status is None:
        continue
    for mapping in cfg.status.response_mapping:
        for _ in range(25):
            frame = [rng.randrange(256) for _ in range(64)]
            if mapping.starts_with is not None:
                sw = f"{mapping.starts_with:02x}"
                sw = ("0" + sw) if len(sw) % 2 else sw
                head = bytes.fromhex(sw)
                frame[: len(head)] = list(head)
            raw = {}
            hexs = "".join(f"{b:02x}" for b in frame)
            for m in cfg.status.response_mapping:
                if m.reply_to is not None:
                    continue
                s = "" if m.starts_with is None else f"{m.starts_with:02x}"
                s = ("0" + s) if len(s) % 2 else s
                if hexs.startswith(s):
                    raw.update(m.get_status_values(frame))
            if not raw:
                continue
            cases.append({"file": f.name, "frame": frame, "raw": raw,
                          "parsed": parsed_status(raw, cfg)})

out = Path(__file__).with_name("parity.json")
out.write_text(json.dumps(cases))
print(f"{len(cases)} cases -> {out}")
