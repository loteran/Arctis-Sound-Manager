"""Write parity.json.gz for the Go port of stream_guard.py and
scripts/stream_guard.py (asm-stream-guard).

Pure functions run on synthetic pw-dumps and config files. The service main
loop runs against a scripted fake world: select/os.read/Popen (pw-mon),
time.sleep/time.monotonic and _pw_run (pw-dump, pw-link) are all replaced, so
nothing touches the real graph. The Go test replays every case.

Run from the repo root:  python3 go/internal/streamguard/testdata/gen_parity.py
"""
import errno
import json
import logging
import os
import random
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
TMP = tempfile.mkdtemp(prefix="sg-parity-")
os.environ["HOME"] = TMP          # CONFIG_FILE / _PID_FILE resolve at import
os.environ.pop("ARCTIS_LOG_LEVEL", None)
sys.path.insert(0, "src")

from arctis_sound_manager import log_setup, singleton, stream_guard as sg  # noqa: E402
from arctis_sound_manager.scripts import stream_guard as sgs  # noqa: E402

rng = random.Random(20261207)
out = {"home": TMP}

# ── log capture ─────────────────────────────────────────────────────────────
RECORDS = []


class Cap(logging.Handler):
    def emit(self, r):
        RECORDS.append({"ev": "log", "level": r.levelno, "msg": r.getMessage()})


root = logging.getLogger()
root.handlers = [Cap()]
root.setLevel(logging.DEBUG)


def take_logs():
    got = list(RECORDS)
    RECORDS.clear()
    return got


out["channel_sinks"] = {k: list(v) for k, v in sg.CHANNEL_SINKS.items()}

# ── resolve_level ───────────────────────────────────────────────────────────
levels = []
for raw in ["", " ", "debug", "DEBUG", " info ", "warn", "warning", "error", "crit", "critical",
            "trace", "10", "0", "35", "+5", "-5", "abc", "1.5", "007"]:
    os.environ["ARCTIS_LOG_LEVEL"] = raw
    levels.append({"env": raw, "level": log_setup.resolve_level(logging.INFO)})
os.environ.pop("ARCTIS_LOG_LEVEL", None)
out["levels"] = levels

# ── GuardConfig / load / save ───────────────────────────────────────────────
CHANS = ["game", "chat", "media", "aux", "Game", "voice", ""]

configs = []
for _ in range(200):
    chans = tuple(rng.choice(CHANS) for _ in range(rng.randint(0, 5)))
    enabled = rng.random() < 0.7
    c = sg.GuardConfig(enabled, chans)
    p = Path(TMP) / "cfgdir" / "sub" / "stream_guard.json"
    sg.save_config(c, p)
    configs.append({"enabled": enabled, "channels": list(chans),
                    "kept": list(c.channels), "allowed": sorted(c.allowed_sinks()),
                    "repr": repr(c), "saved": p.read_text(),
                    "tmp_left": p.with_suffix(".tmp").exists()})
out["configs"] = configs

LOAD_TEXTS = [
    None, "", "{}", "[]", "null", "42", '"x"', "{bad", '{"enabled": false}',
    '{"enabled": 0}', '{"enabled": "no"}', '{"enabled": null}', '{"enabled": []}',
    '{"enabled": NaN}', '{"channels": "game"}', '{"channels": null}', '{"channels": {}}',
    '{"channels": []}', '{"channels": ["chat", "media"]}', '{"channels": ["chat", 1, null, true]}',
    '{"channels": ["chat", [1]]}', '{"channels": [{"a": 1}]}', '{"channels": ["CHAT", "aux"]}',
    '{"enabled": true, "channels": ["media", "media"]}', '{"enabled": 1.5, "channels": ["game"]} ',
    '{"channels": ["game"]} trailing', '{"channels": ["game"], "channels": ["chat"]}',
    b'{"channels": ["\xff"]}', "﻿{}", '{"enabled": false, "channels": ["aux", "game"], "x": 1}',
    "DIR",
]
loads = []
for i, text in enumerate(LOAD_TEXTS):
    p = Path(TMP) / "load" / f"c{i}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    if text == "DIR":
        p.mkdir(exist_ok=True)
    elif isinstance(text, bytes):
        p.write_bytes(text)
    elif text is not None:
        p.write_text(text)
    try:
        c = sg.load_config(p)
        res = {"enabled": c.enabled, "channels": list(c.channels)}
    except Exception as exc:  # noqa: BLE001
        res = {"error": type(exc).__name__}
    loads.append({"path": str(p), "text": text.decode("latin-1") if isinstance(text, bytes) else text,
                  "bytes": isinstance(text, bytes), "result": res, "logs": take_logs()})
out["loads"] = loads

# ── decision functions on synthetic dumps ───────────────────────────────────
NAMES = ["discord_capture", "discord_capture", "Arctis_Game", "effect_input.sonar-game-eq",
         "Arctis_Chat", "effect_input.sonar-chat-eq", "Arctis_Media", "effect_input.sonar-media-eq",
         "Arctis_Aux", "Firefox", "spotify", "alsa_output.usb", "", None, 7, 2.5, "x"]


def rid(ids):
    r = rng.random()
    if r < 0.85:
        return rng.choice(ids)
    if r < 0.9:
        return float(rng.choice(ids))
    if r < 0.95:
        return str(rng.choice(ids))
    return rng.choice([None, 999, 1.5])


def gen_dump():
    ids = list(range(1, rng.randint(2, 12)))
    dump = []
    for i in ids:
        props = {}
        if rng.random() < 0.92:
            props["node.name"] = rng.choice(NAMES)
            if rng.random() < 0.01:
                props["node.name"] = [1]
        node = {"type": "PipeWire:Interface:Node", "info": {"props": props}}
        r = rng.random()
        node["id"] = i if r < 0.9 else rng.choice([float(i), str(i), None])
        if rng.random() < 0.03:
            node["info"] = None
        if rng.random() < 0.03:
            node["type"] = "PipeWire:Interface:Port"
        dump.append(node)
    for k in range(rng.randint(0, 20)):
        props = {"link.output.node": rid(ids), "link.input.node": rid(ids),
                 "link.output.port": rng.choice([200 + k, 200 + k, 200 + k, "p", None, 3.0]),
                 "link.input.port": rng.choice([300 + k, 300 + k, 300 + k, None])}
        for key in list(props):
            if rng.random() < 0.04:
                del props[key]
        lid = 100 + k if rng.random() < 0.92 else rng.choice([float(100 + k), str(100 + k), None, 100])
        dump.append({"id": lid, "type": "PipeWire:Interface:Link", "info": {"props": props}})
    rng.shuffle(dump)
    return dump


decisions = []
for _ in range(600):
    dump = gen_dump()
    chans = tuple(rng.choice(CHANS) for _ in range(rng.randint(0, 4)))
    allowed = sg.GuardConfig(True, chans).allowed_sinks()
    try:
        cut = sg.links_to_cut(dump, allowed)
        err = None
    except TypeError:
        cut, err = None, "TypeError"
    probe = [x for x in ([100 + rng.randint(0, 22) for _ in range(rng.randint(0, 5))])]
    ids = cut if cut else probe
    decisions.append({
        "dump": dump, "allowed": sorted(allowed), "cut": cut, "error": err,
        "ids": ids, "ports": [list(p) for p in sg.link_ports(dump, ids)],
        "describe": sg.describe_cut(dump, ids),
        "present": sgs.capture_node_present(dump),
    })
out["decisions"] = decisions

out["mentions"] = [{"chunk": c, "hit": sgs._mentions_capture_node(c.encode())}
                   for c in ["", "node.name = \"discord_capture\"", "discord_captur", "xx discord_capture_2",
                             "added: id 5 type PipeWire:Interface:Link"]]

# ── singleton ───────────────────────────────────────────────────────────────
proc = Path(TMP) / "proc"
singleton._PROC_ROOT = str(proc)
singles = []
for i, (content, cmd) in enumerate([
        (None, None), ("", None), ("abc", None), ("4242", None), ("4242", b"/usr/bin/python3\0/usr/bin/asm-stream-guard\0"),
        (" 4242\n", b"/usr/bin/asm-stream-guard-fixed\0"), ("4242", b"/usr/bin/asm-router\0"),
        ("4242", b""), ("+4242", b"asm-stream-guard"), ("42_42", b"asm-stream-guard"), (str(os.getpid()), b"asm-stream-guard"),
        ("4_242", b"asm-stream-guard"), ("4242.0", b"asm-stream-guard"), ("-1", b"asm-stream-guard")]):
    pid_file = Path(TMP) / "single" / f"p{i}" / "x.pid"
    if content is not None:
        pid_file.parent.mkdir(parents=True, exist_ok=True)
        pid_file.write_text(content)
    for d in proc.glob("*"):
        for f in d.iterdir():
            f.unlink()
        d.rmdir()
    if cmd is not None:
        for pid in ("4242", "4_242", "-1"):
            (proc / pid).mkdir(parents=True, exist_ok=True)
            (proc / pid / "cmdline").write_bytes(cmd)
    ok = singleton.acquire(pid_file, "asm-stream-guard", logging.getLogger("stream_guard"))
    singles.append({"content": content, "cmdline": cmd.decode() if cmd is not None else None,
                    "ok": ok, "after": pid_file.read_text().replace(str(os.getpid()), "SELF")
                    if pid_file.exists() else None,
                    "self_in": content == str(os.getpid()), "logs": take_logs()})
out["self_pid"] = os.getpid()
out["singleton"] = singles

# ── the service main loop ───────────────────────────────────────────────────


class Stop(Exception):
    pass


class LoopWorld:
    def __init__(self, sc):
        self.sc = sc
        self.steps = list(sc["steps"])
        self.trace = []
        self.mono = 1000.0
        self.dump_idx = 0
        self.dump_raise = False
        self.link_fail = set(sc.get("link_fail", []))

    def rec(self, ev):
        self.trace.extend(take_logs())
        self.trace.append(ev)

    def apply(self, st):
        if "config" in st:
            p = sg.CONFIG_FILE
            if st["config"] is None:
                p.unlink(missing_ok=True)
            else:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(st["config"])
                os.utime(p, ns=(st["mtime"] * 10**9, st["mtime"] * 10**9))
        if "dump" in st:
            self.dump_idx = st["dump"]
        if "dump_raise" in st:
            self.dump_raise = st["dump_raise"]

    def peek(self, kind):
        if self.steps and self.steps[0]["t"] == kind:
            st = self.steps.pop(0)
            self.apply(st)
            return True
        return False

    # time
    def sleep(self, s):
        self.rec({"ev": "sleep", "s": s})
        self.mono += s

    def monotonic(self):
        return self.mono

    # pw-mon
    def popen(self, argv, **kw):
        if self.peek("spawnfail"):
            self.rec({"ev": "spawn", "ok": False})
            raise FileNotFoundError(2, "No such file or directory", "pw-mon")
        self.rec({"ev": "spawn", "ok": True})
        w = self

        class Mon:
            stdout = SimpleNamespace(fileno=lambda: 99)

            def poll(self):
                w.rec({"ev": "poll"})
                return 1 if w.peek("exit") else None

            def terminate(self):
                w.rec({"ev": "terminate"})
        return Mon()

    def select(self, r, wl, xl, timeout):
        self.rec({"ev": "select", "timeout": timeout})
        if not self.steps:
            raise KeyboardInterrupt
        st = self.steps.pop(0)
        self.apply(st)
        if st["t"] == "timeout":
            self.mono += timeout
            self.pending = None
            return [], [], []
        self.mono += st.get("dt", 0.01)
        self.pending = st
        return r, [], []

    def read(self, fd, n):
        st = self.pending
        if st["t"] == "data":
            return st["b"].encode()
        if st["t"] == "again":
            raise OSError(errno.EAGAIN, "again")
        if st["t"] == "readerr":
            raise OSError(errno.EIO, "io")
        return b""

    def pw_run(self, argv, **kw):
        self.rec({"ev": "run", "argv": list(argv)})
        if argv[0] == "pw-dump":
            if self.dump_raise:
                raise subprocess.TimeoutExpired(argv, 3)
            d = self.sc["dumps"][self.dump_idx]
            text = d if isinstance(d, str) else json.dumps(d)
            return SimpleNamespace(returncode=0, stdout=text, stderr="")
        key = f"{argv[2]}:{argv[3]}"
        if key in self.link_fail:
            return SimpleNamespace(returncode=1, stdout="", stderr="failed to unlink ports\n")
        return SimpleNamespace(returncode=0, stdout="", stderr="")


class OsProxy:
    def __init__(self, w):
        self.read = w.read

    def __getattr__(self, k):
        return getattr(os, k)


def run_loop(sc):
    w = LoopWorld(sc)
    sgs._cfg_cache = None
    sg.CONFIG_FILE.unlink(missing_ok=True)
    sgs.time = SimpleNamespace(sleep=w.sleep, monotonic=w.monotonic)
    sgs.select = SimpleNamespace(select=w.select)
    sgs.os = OsProxy(w)
    sgs.subprocess = SimpleNamespace(Popen=w.popen, PIPE=-1, DEVNULL=-3)
    sgs._pw_run = w.pw_run
    sgs._abs_exe = lambda n: n
    take_logs()
    try:
        sgs._main_loop()
    except KeyboardInterrupt:
        pass
    w.trace.extend(take_logs())
    return w.trace


def node(i, name):
    return {"id": i, "type": "PipeWire:Interface:Node", "info": {"props": {"node.name": name}}}


def lnk(i, o, inn, op, ip):
    return {"id": i, "type": "PipeWire:Interface:Link",
            "info": {"props": {"link.output.node": o, "link.input.node": inn,
                               "link.output.port": op, "link.input.port": ip}}}


BASE = [node(1, "Arctis_Game"), node(2, "Arctis_Media"), node(3, "Firefox"), node(4, "Game.exe"),
        node(5, "Arctis_Chat"), node(6, "Discord")]
SHARE = BASE + [node(9, "discord_capture"),
                lnk(20, 3, 2, 301, 201), lnk(21, 4, 1, 401, 101), lnk(22, 6, 5, 601, 501),
                lnk(30, 3, 9, 302, 901), lnk(31, 4, 9, 402, 902), lnk(32, 6, 9, 602, 903),
                lnk(33, 1, 9, 102, 904), lnk(34, 9, 9, 905, 906)]
SHARE_CLEAN = BASE + [node(9, "discord_capture"), lnk(21, 4, 1, 401, 101), lnk(31, 4, 9, 402, 902)]

T = {"t": "timeout"}
scenarios = [
    {"name": "idle", "dumps": [BASE], "steps": [T, T, T, T]},
    {"name": "share", "dumps": [BASE, SHARE, SHARE_CLEAN],
     "steps": [T, {"t": "data", "b": "changed: node.name = \"discord_capture\"", "dump": 1}, T,
               {"t": "data", "b": "x", "dump": 2}, {"t": "data", "b": "y"}, T, T, T, T]},
    {"name": "share_link_fail", "dumps": [SHARE], "link_fail": ["302:901", "602:903"],
     "steps": [T, T, T, T]},
    {"name": "churn_ignored", "dumps": [BASE],
     "steps": [T, {"t": "data", "b": "added link"}, {"t": "again"}, T, {"t": "data", "b": "z", "dt": 70.0}, T]},
    {"name": "eof_respawn", "dumps": [BASE],
     "steps": [T, {"t": "eof"}, T, {"t": "readerr"}, {"t": "spawnfail"}, {"t": "spawnfail"}, T]},
    {"name": "exit_respawn", "dumps": [SHARE],
     "steps": [T, {"t": "exit"}, T, T, {"t": "exit"}, {"t": "spawnfail"}, T]},
    {"name": "config", "dumps": [SHARE, SHARE_CLEAN],
     "steps": [{"t": "timeout", "config": '{"enabled": false}', "mtime": 1700000000}, T,
               {"t": "data", "b": "discord_capture", "config": '{"channels": ["media", "chat"]}', "mtime": 1700000100},
               T, {"t": "timeout", "config": '{"channels": [[1]]}', "mtime": 1700000200}, T,
               {"t": "data", "b": "discord_capture", "config": "{oops", "mtime": 1700000300}, T,
               {"t": "data", "b": "discord_capture", "config": None}, T]},
    {"name": "dump_problems", "dumps": [SHARE, "", "[1,2] [3]", '[{"type":"x"}]\n[]', "null", '{"a": 1}', "{}", '"x"', "0", '[{"type": "PipeWire:Interface:Node"}, 5]'],
     "steps": [{"t": "timeout", "dump_raise": True}, {"t": "data", "b": "discord_capture", "dump_raise": False, "dump": 1}, T,
               {"t": "data", "b": "discord_capture", "dump": 2}, T, {"t": "data", "b": "discord_capture", "dump": 3}, T,
               {"t": "data", "b": "discord_capture", "dump": 4}, T,
               {"t": "data", "b": "discord_capture", "dump": 5}, T, {"t": "data", "b": "discord_capture", "dump": 6}, T,
               {"t": "data", "b": "discord_capture", "dump": 7}, T, {"t": "data", "b": "discord_capture", "dump": 8}, T,
               {"t": "data", "b": "discord_capture", "dump": 9}, T]},
    {"name": "safety_active", "dumps": [SHARE_CLEAN],
     "steps": [T, T, {"t": "data", "b": "a", "dt": 3.0}, T, T, {"t": "data", "b": "b", "dt": 1.0}, T, T]},
]
for _ in range(25):
    steps = []
    for _k in range(rng.randint(3, 25)):
        r = rng.random()
        if r < 0.45:
            st = {"t": "timeout"}
        elif r < 0.75:
            st = {"t": "data", "b": rng.choice(["discord_capture", "noise", "Link"]), "dt": rng.choice([0.01, 0.5, 6.0])}
        elif r < 0.8:
            st = {"t": "again"}
        elif r < 0.85:
            st = {"t": "eof"}
        elif r < 0.9:
            st = {"t": "exit"}
        elif r < 0.93:
            st = {"t": "spawnfail"}
        else:
            st = {"t": "timeout", "config": rng.choice(['{"channels": ["chat"]}', '{"enabled": false}', "{}"]),
                  "mtime": 1700000000 + rng.randint(0, 10**6)}
        if rng.random() < 0.3:
            st["dump"] = rng.randint(0, 2)
        steps.append(st)
    scenarios.append({"name": "random", "dumps": [BASE, SHARE, SHARE_CLEAN], "steps": steps,
                      "link_fail": ["402:902"] if rng.random() < 0.3 else []})

for sc in scenarios:
    sc["trace"] = run_loop(sc)
out["loops"] = scenarios

import gzip  # noqa: E402
(HERE / "parity.json.gz").write_bytes(gzip.compress(
    json.dumps(out, separators=(",", ":"), sort_keys=True).encode(), mtime=0))
import shutil  # noqa: E402
shutil.rmtree(TMP, ignore_errors=True)
n = sum(len(out[k]) for k in ("levels", "configs", "loads", "decisions", "mentions", "singleton", "loops"))
print(f"wrote {HERE / 'parity.json.gz'}: {n} cases")
