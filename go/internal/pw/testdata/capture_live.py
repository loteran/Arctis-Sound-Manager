"""Capture read-only fixtures of this machine's audio graph.

Writes live_pwdump.json.gz (raw `pw-dump` output) and live_pactl.json.gz:
the `pactl --format=json` lists the Go port reads, plus pulsectl's own view
of the same objects (what the Python sees), so the Go test can check that
its pactl parsing reproduces pulsectl field for field.

Only reads: pw-dump, `pactl --format=json list/info`, pulsectl *_list().
Run from the repo root:  python3 go/internal/pw/testdata/capture_live.py
"""
import gzip
import json
import subprocess
from pathlib import Path

import pulsectl

HERE = Path(__file__).resolve().parent


def run(*argv):
    return subprocess.run(argv, capture_output=True, check=True, timeout=10).stdout


def view_sink(s):
    return {"index": s.index, "name": s.name, "description": s.description,
            "proplist": dict(s.proplist), "channel_count": s.channel_count,
            "volume": list(s.volume.values), "card": s.card}


def main():
    dump = run("pw-dump")
    pactl = {k: json.loads(run("pactl", "--format=json", "list", k))
             for k in ("sinks", "sink-inputs", "sources", "cards")}
    pactl["info"] = json.loads(run("pactl", "--format=json", "info"))
    with pulsectl.Pulse("asm-capture-ro") as p:
        si = p.server_info()
        view = {
            "sinks": [view_sink(s) for s in p.sink_list()],
            "sources": [view_sink(s) for s in p.source_list()],
            "sink-inputs": [{"index": x.index, "sink": x.sink, "proplist": dict(x.proplist),
                             "volume": list(x.volume.values)} for x in p.sink_input_list()],
            "cards": [{"index": c.index, "name": c.name, "proplist": dict(c.proplist),
                       "profiles": [[q.name, bool(q.available)] for q in c.profile_list],
                       "active_profile": c.profile_active.name if c.profile_active else ""}
                      for c in p.card_list()],
            "info": {"default_sink_name": si.default_sink_name,
                     "default_source_name": si.default_source_name},
        }
    pactl["pulsectl_view"] = view
    (HERE / "live_pwdump.json.gz").write_bytes(gzip.compress(dump, mtime=0))
    (HERE / "live_pactl.json.gz").write_bytes(
        gzip.compress(json.dumps(pactl).encode(), mtime=0))
    print(f"pw-dump {len(dump)} bytes; {len(pactl['sinks'])} sinks, "
          f"{len(pactl['sink-inputs'])} sink-inputs, {len(pactl['cards'])} cards")


if __name__ == "__main__":
    main()
