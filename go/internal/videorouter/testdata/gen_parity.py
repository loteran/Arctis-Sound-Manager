"""Write parity.json.gz for the Go port of scripts/video_router.py (asm-router).

Every case drives the real Python module against a scripted fake world:
pulsectl.Pulse is replaced by an object that serves sinks / sink-inputs /
cards / sources / source-outputs from a JSON state and logs each call as the
`pactl` argv the Go port issues for it; _pw_run (pw-dump, pw-metadata), the
D-Bus power query, time, and /proc/<pid>/environ are faked too. Nothing
touches the real audio graph or the real ~/.config. The Go test rebuilds the
same world and compares the full trace: commands, logs, sleeps, power
queries, and routing_overrides.json after every tick.

Run from the repo root:  python3 go/internal/videorouter/testdata/gen_parity.py [output]

The Rust port follows streams instead of applications since 1.7.25 and has a
recording of its own: rust/crates/asm-videorouter/tests/parity.json.gz.
"""
import copy
import gzip
import json
import logging
import os
import random
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
TMP = tempfile.mkdtemp(prefix="vr-parity-")
os.environ["HOME"] = TMP
os.environ["XDG_RUNTIME_DIR"] = TMP + "/run"
os.environ.pop("ARCTIS_LOG_LEVEL", None)
sys.path.insert(0, "src")

import pulsectl  # noqa: E402
from arctis_sound_manager import audio_reconfig, external_output, pw_graph_mirror, pw_utils  # noqa: E402
from arctis_sound_manager.power_status import HeadsetPower  # noqa: E402
from arctis_sound_manager.scripts import video_router as vr  # noqa: E402

CFG = Path(TMP) / ".config" / "arctis_manager"
FILES = {
    "overrides": CFG / "routing_overrides.json",
    "channels": CFG / "channel_output_devices.json",
    "passthrough": CFG / "sonar_output_passthrough.json",
    "settings": CFG / "settings" / "general_settings.yaml",
    "reconfig": Path(TMP) / "run" / "arctis_manager" / "audio_reconfig",
}
PROC = Path(TMP) / "proc"

RECORDS = []


class Cap(logging.Handler):
    def emit(self, r):
        RECORDS.append({"ev": "log", "level": r.levelno, "msg": r.getMessage()})


logging.getLogger().handlers = [Cap()]
logging.getLogger().setLevel(logging.DEBUG)


class Stop(BaseException):
    pass


# ── the fake world ──────────────────────────────────────────────────────────

class World:
    def __init__(self):
        self.state = {}
        self.trace = []
        self.mono = 1000.0
        self.wall = 1.8e9
        self.loop_steps = []

    def rec(self, ev):
        self.trace.extend(RECORDS)
        RECORDS.clear()
        self.trace.append(ev)

    def flush(self):
        self.trace.extend(RECORDS)
        RECORDS.clear()

    def failing(self, argv):
        line = " ".join(argv)
        return any(line.startswith(f) for f in self.state.get("fail", []))

    def pactl(self, *args):
        argv = ["pactl", *[str(a) for a in args]]
        self.rec({"ev": "run", "argv": argv})
        if self.failing(argv):
            raise pulsectl.PulseOperationFailed(argv[1])

    # time
    def monotonic(self):
        return self.mono

    def time(self):
        return self.wall

    def sleep(self, s):
        self.rec({"ev": "sleep", "s": s})
        self.mono += s
        self.wall += s

    # pw tools
    def pw_run(self, argv, **kw):
        argv = [os.path.basename(argv[0]), *[str(a) for a in argv[1:]]]
        self.rec({"ev": "run", "argv": argv})
        if self.failing(argv):
            if kw.get("check"):
                raise subprocess.CalledProcessError(1, argv)
            return subprocess.CompletedProcess(argv, 1, "", "failed")
        if argv[0] == "pw-dump":
            return subprocess.CompletedProcess(argv, 0, json.dumps(self.state.get("dump", [])), "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    # D-Bus
    async def power(self):
        self.rec({"ev": "power"})
        p = self.state.get("power", "on")
        if p == "raise":
            raise RuntimeError("no daemon")
        return {"on": HeadsetPower.ON, "off": HeadsetPower.OFF}.get(p, HeadsetPower.UNKNOWN)


W = World()


def ns_sink(s):
    return SimpleNamespace(index=s["index"], name=s["name"], proplist=dict(s.get("props", {})),
                           description="")


class FakePulse:
    def __init__(self, *a, **kw):
        W.rec({"ev": "connect"})

    def event_mask_set(self, *m):
        pass

    def event_callback_set(self, f):
        pass

    def event_listen_stop(self):
        pass

    def close(self):
        W.rec({"ev": "close"})

    def event_listen(self, timeout=None):
        W.rec({"ev": "listen", "timeout": timeout})
        if not W.loop_steps:
            raise Stop()
        st = W.loop_steps.pop(0)
        apply_step(st)
        if st.get("listen") == "disconnect":
            raise pulsectl.PulseDisconnected()

    def sink_list(self):
        W.pactl("--format=json", "list", "sinks")
        return [ns_sink(s) for s in W.state.get("sinks", [])]

    def source_list(self):
        W.pactl("--format=json", "list", "sources")
        return [ns_sink(s) for s in W.state.get("sources", [])]

    def server_info(self):
        W.pactl("--format=json", "info")
        return SimpleNamespace(default_sink_name=W.state.get("default"))

    def sink_input_list(self):
        W.pactl("--format=json", "list", "sink-inputs")
        return [SimpleNamespace(index=i["index"], sink=i["sink"], proplist=dict(i.get("props", {})))
                for i in W.state.get("inputs", [])]

    def source_output_list(self):
        W.pactl("--format=json", "list", "source-outputs")
        return [SimpleNamespace(index=i["index"], source=i["source"], proplist=dict(i.get("props", {})))
                for i in W.state.get("outputs", [])]

    def card_list(self):
        W.pactl("--format=json", "list", "cards")
        out = []
        for c in W.state.get("cards", []):
            profs = [SimpleNamespace(name=p) for p in c["profiles"]]
            # pactl reports the active profile by name; Go reads it the same way.
            act = SimpleNamespace(name=c["active"]) if c.get("active") is not None else None
            out.append(SimpleNamespace(index=c["index"], name=c["name"], profile_list=profs,
                                       profile_active=act))
        return out

    def card_profile_set(self, card, name):
        W.pactl("set-card-profile", card.index, name)
        for c in W.state.get("cards", []):
            if c["index"] == card.index:
                c["active"] = name

    def sink_input_move(self, idx, sink):
        W.pactl("move-sink-input", idx, sink)
        for i in W.state.get("inputs", []):
            if i["index"] == idx:
                i["sink"] = sink

    def source_output_move(self, idx, src):
        W.pactl("move-source-output", idx, src)
        for i in W.state.get("outputs", []):
            if i["index"] == idx:
                i["source"] = src


class FakeTime:
    monotonic = staticmethod(lambda: W.monotonic())
    time = staticmethod(lambda: W.time())
    sleep = staticmethod(lambda s: W.sleep(s))


def drive(coro):
    try:
        coro.send(None)
    except StopIteration as e:
        return e.value
    raise RuntimeError("coroutine did not finish")


def fake_open(path, mode="r", *a, **kw):
    p = str(path)
    if p.startswith("/proc/"):
        p = str(PROC) + p[len("/proc"):]
    return open(p, mode, *a, **kw)


vr.pulsectl = SimpleNamespace(Pulse=FakePulse, PulseLoopStop=pulsectl.PulseLoopStop,
                              PulseDisconnected=pulsectl.PulseDisconnected)
vr.time = FakeTime
audio_reconfig.time = FakeTime
vr.asyncio = SimpleNamespace(
    wait_for=lambda c, timeout: c,
    new_event_loop=lambda: SimpleNamespace(run_until_complete=drive, is_closed=lambda: False, close=lambda: None))
vr._fetch_headset_power_async = W.power
vr.open = fake_open
pw_utils._pw_run = W.pw_run
pw_graph_mirror.get_snapshot = lambda: None


def write_file(key, text):
    p = FILES[key]
    if text is None:
        if p.is_dir():
            shutil.rmtree(p)
        else:
            p.unlink(missing_ok=True)
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.is_dir():
        shutil.rmtree(p)
    if text == "DIR":
        p.unlink(missing_ok=True)
        p.mkdir(exist_ok=True)
        return
    p.write_text(text)


def apply_step(st):
    W.mono += st.get("dt", 0.0)
    W.wall += st.get("dt", 0.0)
    if "state" in st:
        W.state = copy.deepcopy(st["state"])
    for k, v in st.get("files", {}).items():
        if k == "reconfig" and v is not None and v.startswith("+"):
            v = f"{W.wall + float(v[1:]):.3f}\n"
        write_file(k, v)
    for pid, env in st.get("environ", {}).items():
        d = PROC / pid
        d.mkdir(parents=True, exist_ok=True)
        (d / "environ").write_bytes(env.encode())


def reset():
    shutil.rmtree(CFG, ignore_errors=True)
    shutil.rmtree(Path(TMP) / "run", ignore_errors=True)
    shutil.rmtree(PROC, ignore_errors=True)
    CFG.mkdir(parents=True)
    W.trace, W.state, W.mono, W.wall, W.loop_steps = [], {}, 1000.0, 1.8e9, []
    RECORDS.clear()
    for d in (vr._pa_placed, vr._last_channel, vr._native_placed, vr._native_targeted,
              vr._move_times, vr._pending_moves, vr._passthrough_moved, vr._pa_seen_streams):
        d.clear()
    vr._last_native_check = 0.0
    vr._power_cache = (0.0, HeadsetPower.UNKNOWN)
    external_output._setting_cache.update(key=None, value="")


def overrides_text():
    p = FILES["overrides"]
    if p.is_dir():
        return "DIR"
    return p.read_text() if p.is_file() else None


def run_ticks(sc):
    reset()
    pulse = FakePulse.__new__(FakePulse)
    for st in sc["steps"]:
        apply_step(st)
        try:
            vr._process_tick(pulse)
            err = False
        except Exception:  # noqa: BLE001
            err = True
        W.flush()
        W.trace.append({"ev": "tick_end", "error": err, "overrides": overrides_text()})
    return W.trace


def run_loop(sc):
    reset()
    apply_step(sc.get("init", {}))
    W.loop_steps = list(sc["steps"])
    try:
        vr._main_loop()
    except Stop:
        pass
    W.flush()
    W.trace.append({"ev": "end", "overrides": overrides_text()})
    return W.trace


# ── world builders ──────────────────────────────────────────────────────────

HEADSET = "alsa_output.usb-SteelSeries_Arctis_Nova_Pro_Wireless-00.analog-stereo"
SINKS = [
    (1, "Arctis_Game", {}), (2, "Arctis_Chat", {}), (3, "Arctis_Media", {}),
    (4, "effect_input.sonar-game-eq", {}), (5, "effect_input.sonar-output-eq", {}),
    (6, HEADSET, {"device.vendor.id": "0x1038"}),
    (7, "alsa_output.pci-0000_00_1f.3.hdmi-stereo", {"node.nick": "HDMI TV"}),
    (8, "bluez_output.AA_BB.1", {"node.nick": "Buds"}),
    (9, "SoundDeck_Virtual_Mic", {}),
    (10, "effect_input.virtual-surround-7.1-hesuvi", {}),
    (11, "effect_input.sonar-micro-eq", {}),
    (12, "effect_input.my-own-chain", {}),
]
CORE = {1, 2, 3}

APPS = [
    {"application.name": "Firefox", "application.process.binary": "firefox"},
    {"application.name": "Chromium", "application.process.binary": "vesktop"},
    {"application.name": "Chromium", "application.process.binary": "pear-desktop"},
    {"application.name": "Discord"},
    {"application.name": "WEBRTC VoiceEngine", "application.process.binary": "discord"},
    {"application.name": "game.exe", "application.process.binary": "wine64-preloader"},
    {"application.name": "tf_linux64", "application.process.binary": "tf_linux64", "application.process.id": "4242"},
    {"application.name": "Native", "pipewire.sec.pid": "777"},
    {"application.name": "mpv", "application.process.binary": "mpv"},
    {"application.name": "Spotify", "application.process.id": "abc"},
    {"application.name": "SoundDeck", "target.object": "SoundDeck_Virtual_Mic"},
    {"application.name": "Pinned2", "node.target": "SoundDeck_Virtual_Mic"},
    {"application.name": "Feedback", "target.object": "Arctis_Game"},
    {"application.name": "chain", "node.name": "effect_output.sonar-chat-eq"},
    {"application.name": ""},
    {"application.name": "Élan Vidéo", "application.process.binary": "élan"},
]

SOURCES = [(201, "Arctis_Game.monitor"), (202, "Arctis_Chat.monitor"), (203, "Arctis_Media.monitor"),
           (204, "alsa_input.usb-mic"), (205, "alsa_output.pci-0000_00_1f.3.hdmi-stereo.monitor")]
RECORDERS = [
    {"application.name": "Steam", "application.process.binary": "steam"},
    {"application.name": "cava"},
    {"application.name": "gpu-screen-recorder"},
    {"application.name": "Discord"},
    {"application.name": "asm-clip", "node.name": "asm-clip-game"},
    {"application.name": ""},
]

OVR_KEYS = ["Firefox", "Chromium|vesktop", "Chromium", "Discord", "mpv", "Spotify", "cava", "Steam",
            "Native", "game.exe", "effect_output.sonar-chat-eq", "Élan Vidéo", "SoundDeck"]
OVR_VALUES = ["Arctis_Game", "Arctis_Chat", "Arctis_Media", "Arctis_Media", "effect_input.sonar-output-eq",
              "effect_input.chaos-nan", "effect_input.sonar-media-eq", "effect_input.my-own-chain",
              "alsa_output.pci-0000_00_1f.3.hdmi-surround-71", "HDMI TV", "bluez_output.AA_BB.1",
              HEADSET, "gone_sink", None]


def gen_sinks(rng):
    out = []
    for idx, name, props in SINKS:
        if idx in CORE and rng.random() < 0.93 or idx not in CORE and rng.random() < 0.55:
            out.append({"index": idx, "name": name, "props": props})
    return out


def gen_inputs(rng, sinks, n=None):
    idxs = [s["index"] for s in sinks] + [99]
    out = []
    for k in range(n if n is not None else rng.randint(0, 6)):
        props = dict(rng.choice(APPS))
        out.append({"index": 50 + k, "sink": rng.choice(idxs), "props": props})
    return out


def gen_dump(rng, sinks):
    dump = []
    for s in sinks:
        dump.append({"id": 1000 + s["index"], "type": "PipeWire:Interface:Node",
                     "info": {"props": {"media.class": "Audio/Sink", "node.name": s["name"]}}})
    for k in range(rng.randint(0, 4)):
        props = {"media.class": "Stream/Output/Audio", **rng.choice(APPS)}
        if rng.random() < 0.15:
            props["node.dont-reconnect"] = rng.choice([True, "true", "false", 1, 0, " YES "])
        if rng.random() < 0.1:
            props["client.api"] = "pipewire-pulse"
        if rng.random() < 0.1:
            props["target.object"] = "effect_input.sonar-output-eq"
        if rng.random() < 0.1:
            props["application.process.binary"] = rng.choice([5, ""])
        sid = 2000 + k
        dump.append({"id": sid, "type": "PipeWire:Interface:Node", "info": {"props": props}})
        if sinks and rng.random() < 0.7:
            s = rng.choice(sinks)
            dump.append({"id": 3000 + k, "type": "PipeWire:Interface:Link",
                         "info": {"output-node-id": sid, "input-node-id": 1000 + s["index"]}})
    return dump


def gen_overrides(rng):
    r = rng.random()
    if r < 0.15:
        return None
    if r < 0.18:
        return rng.choice(["[]", "{bad", '"x"', "null", "DIR"])
    d = {}
    for _ in range(rng.randint(0, 6)):
        d[rng.choice(OVR_KEYS)] = rng.choice(OVR_VALUES)
    if rng.random() < 0.04:
        d[rng.choice(OVR_KEYS)] = rng.choice([0, "", [], 5, 1.5])
    return json.dumps(d, indent=rng.choice([None, 2]))


def gen_state(rng):
    sinks = gen_sinks(rng)
    names = [s["name"] for s in sinks]
    st = {
        "sinks": sinks,
        "inputs": gen_inputs(rng, sinks),
        "default": rng.choice(names + [None, "Arctis_Game", HEADSET, "nope"]) if names else None,
        "power": rng.choices(["on", "off", "unknown", "raise"], [60, 25, 10, 5])[0],
        "sources": [{"index": i, "name": n} for i, n in SOURCES if rng.random() < 0.85],
        "outputs": [{"index": 300 + k, "source": rng.choice([201, 202, 203, 204, 205, 299]),
                     "props": dict(rng.choice(RECORDERS))} for k in range(rng.randint(0, 3))],
        "dump": gen_dump(rng, sinks),
    }
    if rng.random() < 0.4:
        cards = [{"index": 40, "name": "alsa_card.usb-SteelSeries_Arctis_Nova_Pro_Wireless-00",
                  "profiles": rng.choice([["off", "output:analog-stereo+input:mono-fallback"],
                                          ["off", "output:analog-stereo+input:mono-fallback",
                                           "output:analog-stereo+input:analog-stereo"],
                                          ["off", "pro-audio"], ["off", "a", "b"], ["off"]]),
                  "active": rng.choice(["off", "pro-audio", None, "output:analog-stereo+input:mono-fallback"])}]
        if rng.random() < 0.15:
            cards.append(dict(cards[0], index=41, name="alsa_card.usb-SteelSeries_Arctis_Nova_7-00"))
        cards.append({"index": 42, "name": "alsa_card.pci-0000_00_1f.3", "profiles": ["off", "hdmi"],
                      "active": "hdmi"})
        st["cards"] = cards
    if rng.random() < 0.08:
        st["fail"] = [rng.choice(["pactl move-sink-input", "pactl --format=json list sources",
                                  "pactl move-source-output", "pw-metadata", "pactl set-card-profile",
                                  "pactl --format=json list cards"])]
    return st


def gen_files(rng):
    f = {}
    if rng.random() < 0.7:
        f["overrides"] = gen_overrides(rng)
    if rng.random() < 0.3:
        f["channels"] = rng.choice([None, '{"game": "bluez_output.AA_BB.1"}',
                                    '{"media": "alsa_output.pci-0000_00_1f.3.hdmi-surround-71"}',
                                    '{"chat": "' + HEADSET + '"}', '{"game": ""}', '{"aux": "x"}',
                                    "[1]", "[]", '{"game": 5}', "{bad", '{"media": "Buds"}'])
    if rng.random() < 0.3:
        f["passthrough"] = rng.choice([None, '{"enabled": true}', '{"enabled": false}', "[]"])
    if rng.random() < 0.2:
        f["settings"] = rng.choice([None, "external_output_device: HDMI TV\n",
                                    "external_output_device: bluez_output.AA_BB.1\n", "other: 1\n"])
    if rng.random() < 0.15:
        f["reconfig"] = rng.choice([None, "+50", "+-50", "garbage"])
    return f


def mutate(rng, st):
    st = copy.deepcopy(st)
    r = rng.random()
    idxs = [s["index"] for s in st["sinks"]]
    if r < 0.45 and st["inputs"] and idxs:
        rng.choice(st["inputs"])["sink"] = rng.choice(idxs)
    elif r < 0.55:
        st["inputs"] = gen_inputs(rng, st["sinks"])
    elif r < 0.65:
        st["power"] = rng.choice(["on", "off", "unknown"])
    elif r < 0.72:
        st["sinks"] = gen_sinks(rng)
    elif r < 0.8:
        st["default"] = rng.choice(idxs and [s["name"] for s in st["sinks"]] or [None])
    elif r < 0.88:
        st["dump"] = gen_dump(rng, st["sinks"])
    return st


ENVIRON = {"4242": "PATH=/bin\0SteamGameId=440\0", "777": "SteamGameId=0\0",
           "1": "SteamGameId= \0"}


def gen_scenario(rng):
    st = gen_state(rng)
    steps = [{"dt": 0.0, "state": st, "files": gen_files(rng), "environ": ENVIRON}]
    for _ in range(rng.randint(1, 9)):
        # The tick's own moves are in W.state; mutate from there next time.
        steps.append({"dt": rng.choice([0.2, 1.0, 2.5, 3.5, 6.0, 31.0]), "mutate": True,
                      "files": gen_files(rng) if rng.random() < 0.3 else {}})
    return steps


def materialise(rng, steps):
    """Run a scenario whose later steps mutate the live state, recording the
    concrete state of every step so the Go side replays it verbatim."""
    reset()
    pulse = FakePulse.__new__(FakePulse)
    out = []
    for st in steps:
        st = dict(st)
        if st.pop("mutate", False):
            st["state"] = mutate(rng, W.state)
        out.append(st)
        apply_step(st)
        try:
            vr._process_tick(pulse)
            err = False
        except Exception:  # noqa: BLE001
            err = True
        W.flush()
        W.trace.append({"ev": "tick_end", "error": err, "overrides": overrides_text()})
    return out, W.trace


# ── handcrafted scenarios ───────────────────────────────────────────────────

def sinks_of(*idx):
    return [{"index": i, "name": n, "props": p} for i, n, p in SINKS if i in idx]


def inp(i, sink, **props):
    return {"index": i, "sink": sink, "props": props}


def stp(dt=1.0, files=None, **state):
    base = {"sinks": sinks_of(1, 2, 3, 6, 7), "inputs": [], "default": "Arctis_Game", "power": "on",
            "sources": [], "outputs": [], "dump": []}
    base.update(state)
    d = {"dt": dt, "state": base}
    if files:
        d["files"] = files
    return d


FF = {"application.name": "Firefox"}
HAND = []
# Manual move: stable for >= 2 s is saved; then anti-flap.
moves = [stp(0, inputs=[inp(50, 3, **FF)])]
for dt, sink in [(1, 3), (1, 1), (1, 1), (1.5, 1), (1, 2), (1, 1), (1, 2), (1, 1), (1, 2), (3, 2), (1, 2)]:
    moves.append(stp(dt, inputs=[inp(50, sink, **FF)]))
HAND.append({"name": "manual_move_and_flap", "steps": moves})
# WirePlumber restoring the physical sink; eviction (placed sink gone); replug.
HAND.append({"name": "wp_evict_replug", "steps": [
    stp(0, inputs=[inp(50, 2, **{"application.name": "mpv"})]),
    stp(1, inputs=[inp(50, 6, **{"application.name": "mpv"})]),
    stp(1, inputs=[inp(50, 2, **{"application.name": "mpv"})]),
    stp(1, sinks=sinks_of(1, 3, 6, 7), inputs=[inp(50, 7, **{"application.name": "mpv"})]),
    stp(1, sinks=sinks_of(1, 3, 6, 7), inputs=[inp(50, 6, **{"application.name": "mpv"})]),
    stp(1, inputs=[inp(50, 6, **{"application.name": "mpv"})]),
    stp(1, inputs=[inp(50, 2, **{"application.name": "mpv"})]),
]})
# Reconfiguration window swallows a move.
HAND.append({"name": "reconfig", "steps": [
    stp(0, inputs=[inp(50, 3, **FF)], files={"overrides": '{"Firefox": "Arctis_Media"}'}),
    stp(1, inputs=[inp(50, 1, **FF)], files={"reconfig": "+10"}),
    stp(3, inputs=[inp(50, 1, **FF)]),
    stp(11, inputs=[inp(50, 1, **FF)]),
    stp(3, inputs=[inp(50, 1, **FF)]),
]})
# Headset off: everything dead, then a channel with its own device.
HAND.append({"name": "headset_off", "steps": [
    stp(0, power="off", default="alsa_output.pci-0000_00_1f.3.hdmi-stereo",
        inputs=[inp(50, 1, **FF), inp(51, 3, **{"application.name": "mpv"}),
                inp(52, 1, **{"application.name": "SoundDeck", "target.object": "Arctis_Chat"})]),
    stp(4, power="off", default="alsa_output.pci-0000_00_1f.3.hdmi-stereo", sinks=sinks_of(1, 2, 3, 7, 8),
        inputs=[inp(50, 1, **FF), inp(51, 3, **{"application.name": "mpv"})],
        files={"channels": '{"game": "bluez_output.AA_BB.1"}', "overrides": '{"mpv": "Arctis_Media", "Firefox": "Arctis_Game"}'}),
    stp(4, power="on", inputs=[inp(50, 7, **FF), inp(51, 7, **{"application.name": "mpv"})]),
]})
# Card profile restore.
HAND.append({"name": "card_profile", "steps": [
    stp(0, sinks=sinks_of(1, 2, 3), cards=[{"index": 40, "name": "alsa_card.usb-SteelSeries_Arctis_Nova_7-00",
                                            "profiles": ["off", "output:analog-stereo+input:mono-fallback"],
                                            "active": "off"}]),
    stp(4, sinks=sinks_of(1, 2, 3)),
    stp(4, sinks=sinks_of(1, 2, 3, 6)),
]})
# Passthrough on and off.
pt_files = {"passthrough": '{"enabled": true}', "settings": "external_output_device: HDMI TV\n",
            "overrides": '{"mpv": "effect_input.sonar-output-eq"}'}
HAND.append({"name": "passthrough", "steps": [
    stp(0, sinks=sinks_of(1, 2, 3, 5, 7), inputs=[inp(50, 5, **{"application.name": "mpv"}),
                                                 inp(51, 5, **{"application.name": "vlc"})], files=pt_files),
    stp(6, sinks=sinks_of(1, 2, 3, 5, 7), inputs=[inp(50, 7, **{"application.name": "mpv"}),
                                                 inp(51, 7, **{"application.name": "vlc"})]),
    stp(6, sinks=sinks_of(1, 2, 3, 5, 7), inputs=[inp(50, 7, **{"application.name": "mpv"}),
                                                 inp(51, 7, **{"application.name": "vlc"})],
        files={"passthrough": '{"enabled": false}'}),
    stp(6, sinks=sinks_of(1, 2, 3, 5, 7), inputs=[inp(50, 7, **{"application.name": "mpv"}),
                                                 inp(51, 7, **{"application.name": "vlc"})]),
]})
# Native streams: unlinked stream targeted once (#349), dont-reconnect.
nat = [{"id": 1001, "type": "PipeWire:Interface:Node", "info": {"props": {"media.class": "Audio/Sink", "node.name": "Arctis_Game"}}},
       {"id": 1003, "type": "PipeWire:Interface:Node", "info": {"props": {"media.class": "Audio/Sink", "node.name": "Arctis_Media"}}},
       {"id": 2000, "type": "PipeWire:Interface:Node", "info": {"props": {"media.class": "Stream/Output/Audio", "application.name": "haruna"}}},
       {"id": 2001, "type": "PipeWire:Interface:Node", "info": {"props": {"media.class": "Stream/Output/Audio", "application.name": "plasmashell", "node.dont-reconnect": True}}}]
HAND.append({"name": "native", "steps": [
    stp(0, dump=nat, files={"overrides": '{"haruna": "Arctis_Game", "plasmashell": "Arctis_Chat"}'}),
    stp(6, dump=nat), stp(6, dump=nat), stp(2, dump=nat),
    stp(6, dump=nat + [{"id": 3000, "type": "PipeWire:Interface:Link", "info": {"output-node-id": 2000, "input-node-id": 1003}}]),
    stp(6, dump=nat + [{"id": 3000, "type": "PipeWire:Interface:Link", "info": {"output-node-id": 2000, "input-node-id": 1003}}]),
    stp(6, dump=nat + [{"id": 3000, "type": "PipeWire:Interface:Link", "info": {"output-node-id": 2000, "input-node-id": 1003}}]),
    stp(6, dump=nat + [{"id": 3000, "type": "PipeWire:Interface:Link", "info": {"output-node-id": 2000, "input-node-id": 1003}}]),
]})
HAND.append({"name": "native_fail", "steps": [
    stp(0, dump=nat, fail=["pw-metadata"], files={"overrides": '{"haruna": "Arctis_Game", "x": 0}'}),
    stp(6, dump=nat), stp(6, dump=nat, files={"overrides": '{"haruna": 0}'}), stp(6, dump=nat),
    stp(6, dump=nat, files={"overrides": '{"haruna": []}'}), stp(6, dump=nat, power="off",
                                                             files={"overrides": '{"haruna": "Arctis_Game"}'}),
]})
# Capture routing.
HAND.append({"name": "capture", "steps": [
    stp(0, sources=[{"index": i, "name": n} for i, n in SOURCES],
        outputs=[{"index": 300, "source": 203, "props": {"application.name": "Steam", "application.process.binary": "steam"}},
                 {"index": 301, "source": 202, "props": {"application.name": "cava"}},
                 {"index": 302, "source": 204, "props": {"application.name": "Discord"}},
                 {"index": 303, "source": 205, "props": {"application.name": "obs"}}],
        files={"overrides": '{"cava": "Arctis_Media", "obs": "Arctis_Chat"}'}),
]})

# Main loop scenarios.
LOOPS = [
    {"name": "loop_basic", "init": {"state": stp(0, inputs=[inp(50, 3, **FF)])["state"]},
     "steps": [{"listen": "event"}, {"listen": "timeout", "dt": 5.0}, {"listen": "disconnect"},
               {"listen": "event", "state": stp(0, fail=["pactl --format=json list sinks"])["state"]},
               {"listen": "event", "state": stp(0, inputs=[inp(50, 1, **FF)])["state"]},
               {"listen": "timeout", "dt": 5.0}]},
]


def main():
    rng = random.Random(20261207)
    out = {"home": TMP, "ticks": [], "loops": []}
    for sc in HAND:
        out["ticks"].append({"name": sc["name"], "steps": sc["steps"], "trace": run_ticks(sc)})
    for n in range(260):
        steps, trace = materialise(rng, gen_scenario(rng))
        out["ticks"].append({"name": f"random{n}", "steps": steps, "trace": trace})
    for sc in LOOPS:
        out["loops"].append({"name": sc["name"], "init": sc["init"], "steps": sc["steps"], "trace": run_loop(sc)})
    for n in range(20):
        st = gen_state(rng)
        steps = []
        for _ in range(rng.randint(2, 10)):
            s = {"listen": rng.choices(["event", "timeout", "disconnect"], [5, 4, 1])[0],
                 "dt": rng.choice([0.0, 1.0, 5.0])}
            if rng.random() < 0.4:
                st = mutate(rng, st)
                s["state"] = st
            steps.append(s)
        sc = {"name": f"loop_random{n}", "init": {"state": gen_state(rng), "files": gen_files(rng),
                                                   "environ": ENVIRON}, "steps": steps}
        out["loops"].append({**sc, "trace": run_loop(sc)})
    from arctis_sound_manager.power_status import extract_power_status
    out["power"] = []
    for body in ['{}', 'null', '[]', '{bad', '{"a": {"headset_power_status": {"value": "offline"}}}',
                 '{"a": 1, "b": {"headset_power_status": {"value": " ON "}}}',
                 '{"a": {"headset_power_status": {"value": "cable_charging"}}, "b": {"headset_power_status": {"value": "off"}}}',
                 '{"a": {"headset_power_status": "off"}, "b": {"headset_power_status": {"value": "off"}}}',
                 '{"a": {"headset_power_status": {"value": "standby"}}}', '{"a": {"headset_power_status": {"value": 1}}}',
                 '{"a": {"headset_power_status": {}}}', '{"x": {"y": {"value": "on"}}}', '"on"']:
        try:
            res = extract_power_status(json.loads(body) or {}).value
        except Exception:  # noqa: BLE001
            res = "error"
        out["power"].append({"body": body, "power": res})
    dest = Path(sys.argv[1]) if len(sys.argv) > 1 else HERE / "parity.json.gz"
    dest.write_bytes(gzip.compress(
        json.dumps(out, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode(), mtime=0))
    shutil.rmtree(TMP, ignore_errors=True)
    print(f"wrote {dest}: {len(out['ticks'])} tick scenarios "
          f"({sum(1 for t in out['ticks'] for e in t['trace'] if e['ev'] == 'tick_end')} ticks), "
          f"{len(out['loops'])} loop scenarios")


main()
