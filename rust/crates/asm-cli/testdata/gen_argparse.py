"""Records argparse.json anew: what the Python asm-cli
makes of the command lines that are in there already and of those below.

    python3 gen_argparse.py    # with the dependencies of the Python version
"""
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
FILE = HERE / "argparse.json"
ENV = {"LANG": "C.UTF-8", "TERM": "xterm"}
NEW = [["cycle"], ["cycle", "game"], ["cycle", "x"], ["cycle", "game", "chat"], ["cycle", "--", "micro"],
       ["cycle", "--"], ["cycle", "--x"], ["cycle", "game", "--x"], ["cycle", "-h"],
       ["watch"], ["watch", "on"], ["watch", "off", "x"], ["watch", "status"], ["watch", "x"], ["watch", "live"],
       ["watch", "live", "--duration", "1.5"], ["watch", "live", "--duration=2"],
       ["watch", "live", "--duration", "x"], ["watch", "live", "--duration"], ["watch", "-h"],
       ["watch", "live", "-h"]]

CHILD = r"""
import argparse, json, sys
sys.argv = ["asm-cli", *json.loads(sys.argv[1])]
parse = argparse.ArgumentParser.parse_args
def show(self, *args):
    ns = parse(self, *args)
    print("\0" + json.dumps(vars(ns), default=str), end="")
    raise SystemExit(0)
argparse.ArgumentParser.parse_args = show
from arctis_sound_manager.scripts import cli
cli.project_version = lambda: '9.9.9-parity'
cli.main()
"""


def record(argv, env):
    out = subprocess.run([sys.executable, "-c", CHILD, json.dumps(argv)], capture_output=True, text=True,
                         env={**env, "PATH": os.environ["PATH"], "PYTHONPATH": str(HERE.parents[3] / "src")})
    text, _, ns = out.stdout.partition("\0")
    return {"argv": argv, "env": env, "stdout": text, "stderr": out.stderr, "code": out.returncode,
            "ns": json.loads(ns) if ns else None}


def main():
    cases = [(c["argv"], c["env"]) for c in json.loads(FILE.read_text())]
    home = cases[0][1]["HOME"]  # that of parity.json, for the test
    known = {json.dumps(argv) for argv, _ in cases}
    for argv in NEW:
        if json.dumps(argv) not in known:
            widths = ["80", "24", "40", "140"] if argv[-1] in ("-h", "x") or len(argv) == 1 else ["80"]
            cases += [(argv, {"HOME": home, **ENV, "COLUMNS": w}) for w in widths]
            if argv[-1] == "-h":
                cases.append((argv, {"HOME": home, **ENV, "COLUMNS": "80", "FORCE_COLOR": "1"}))
    all_cases = [record(argv, env) for argv, env in cases]
    FILE.write_text(json.dumps(all_cases, indent=1, ensure_ascii=False) + "\n")


main()
