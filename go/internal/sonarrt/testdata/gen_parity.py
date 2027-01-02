"""Writes parity.json.gz: what the runtime half of sonar_to_pipewire.py (safe
mode, filter-chain restarts, the ensure_*_links passes, Auto Spatial, the
Output fallback, live HeSuVi apply, the stream mix, LADSPA plugin staging)
and sonar_pw_diff.py return, the exact commands they run and the files they
leave, for parity_test.go to replay against the Go port.

Run from the repo root:  python3 go/internal/sonarrt/testdata/gen_parity.py

Nothing reaches the real system: HOME is a throwaway directory (set before
import so every module-level Path.home() constant points into it),
subprocess.run is a scripted fake (pw-dump answers a synthetic graph),
pulsectl.Pulse is a fake, service_control's restart/start/is_active/
nrestarts/detect_init are fakes that only log, and time.monotonic/sleep run
on a fake clock.
"""
import contextlib
import datetime as _dtmod
import gzip
import importlib.metadata as _im
import json
import logging
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

HOME = tempfile.mkdtemp(prefix="asm-sonarrt-home-")
SYS = tempfile.mkdtemp(prefix="asm-sonarrt-sys-")
os.environ["HOME"] = HOME
os.environ["XDG_CONFIG_HOME"] = HOME + "/.config"
CONTAINER_VARS = ("FLATPAK_ID", "SNAP", "container", "DISTROBOX_ENTER_PATH", "CONTAINER_ID", "LADSPA_PATH")
for _v in CONTAINER_VARS + ("PIPEWIRE_CONFIG_NAME",):
    os.environ.pop(_v, None)

sys.path.insert(0, "src")
logging.disable(logging.CRITICAL)

import pulsectl  # noqa: E402
from arctis_sound_manager import (container, device_state, external_output, hrir_catalog,  # noqa: E402
                                  pw_utils, settings, stream_mix)
from arctis_sound_manager import service_control as sc  # noqa: E402
from arctis_sound_manager import sonar_pw_settings as sps  # noqa: E402
from arctis_sound_manager import sonar_to_pipewire as s2p  # noqa: E402
from arctis_sound_manager import system_deps_checker as sdc  # noqa: E402
from arctis_sound_manager.eq_types import EqBand  # noqa: E402

assert str(s2p._CONF_DIR).startswith(HOME)
assert not Path("/.dockerenv").exists(), "the Go side assumes no /.dockerenv"

R = random.Random(20261207)
HERE = Path(__file__).resolve().parent

AM = ".config/arctis_manager/"
FC = ".config/pipewire/filter-chain.conf.d/"
FCD = ".config/pipewire/filter-chain.conf.d.disabled/"

DUAL = {"out_game": "alsa_output.usb-SteelSeries_Arctis_7-00.pro-output-1",
        "out_chat": "alsa_output.usb-SteelSeries_Arctis_7-00.pro-output-0",
        "in": "alsa_input.usb-SteelSeries_Arctis_7-00.pro-input-0",
        "name": "SteelSeries Arctis 7", "label": ""}
SINGLE = {"out_game": "alsa_output.usb-SteelSeries_Arctis_Nova_7-00.analog-stereo",
          "out_chat": "alsa_output.usb-SteelSeries_Arctis_Nova_7-00.analog-stereo",
          "in": "alsa_input.usb-SteelSeries_Arctis_Nova_7-00.mono-fallback",
          "name": "Arctis Nova 7", "label": "Nova"}
HDMI2 = "alsa_output.pci-0000_01_00.1.hdmi-stereo"
HDMI8 = "alsa_output.pci-0000_01_00.1.hdmi-surround71"
DOCK = "alsa_output.usb-Dock-00.analog-surround-51"
BUDS = "bluez_output.AA_BB_CC.1"
EXTERNALS = {HDMI2: (["FL", "FR"], "LG TV"), HDMI8: (["FL", "FR", "FC", "LFE", "RL", "RR", "SL", "SR"], "LG TV"),
             DOCK: (["FL", "FR", "FC", "LFE", "RL", "RR"], "Dock"), BUDS: (["FL", "FR"], "")}
CH8 = ["FL", "FR", "FC", "LFE", "RL", "RR", "SL", "SR"]
PATTERNS = ["sc4m_1916.so", "gate_1410.so", "librnnoise_ladspa.so", "plate_1423.so",
            "fast_lookahead_limiter_1913.so", "librnnoise*.so", "libdeep_filter_ladspa*.so"]

# ── normalisation ───────────────────────────────────────────────────────────


def H(s):
    if isinstance(s, str):
        return s.replace(HOME, "@HOME@").replace(SYS, "@SYS@")
    return s


def norm(v):
    if isinstance(v, bool) or v is None or isinstance(v, int):
        return v
    if isinstance(v, float):
        return "f:" + repr(v)
    if isinstance(v, str):
        return H(v)
    if isinstance(v, (set, frozenset)):
        return sorted(norm(x) for x in v)
    if isinstance(v, (list, tuple)):
        return [norm(x) for x in v]
    if isinstance(v, dict):
        return {str(k): norm(x) for k, x in v.items()}
    if isinstance(v, Path):
        return H(str(v))
    raise TypeError(type(v))


def enc(v):
    return json.dumps(norm(v), sort_keys=True)


def ordered(d):
    """A dict (of dicts) as an ordered list, for results whose order matters."""
    if d is None:
        return None
    return [[k, ordered(v) if isinstance(v, dict) else v] for k, v in d.items()]


# ── the fake world ──────────────────────────────────────────────────────────

class World:
    def __init__(self, env, dumps):
        self.env = env
        self.dumps = dumps
        self.dump = env.get("dump")
        self.log = []
        self.responses = [dict(r) for r in env.get("responses", [])]
        self.active = list(env.get("active", []))
        self.mono = env.get("clock", 1000.0)

    def dump_text(self):
        return self.dumps[self.dump] if self.dump else "[]"

    def run(self, argv, **kw):
        argv = [os.path.basename(str(argv[0])), *[H(str(a)) for a in argv[1:]]]
        entry = {"argv": argv}
        if kw.get("input") is not None:
            entry["stdin"] = len(kw["input"])
        self.log.append(entry)
        if argv[0] in self.env.get("missing", []):
            raise FileNotFoundError(argv[0])
        rc, out, err, boom = 0, "", "", False
        for r in self.responses:
            p = r["prefix"]
            if argv[:len(p)] == p and r.get("times", -1) != 0:
                if r.get("times", -1) > 0:
                    r["times"] -= 1
                rc, out, err, boom = r.get("rc", 0), r.get("stdout", ""), r.get("stderr", ""), r.get("error", False)
                break
        else:
            if argv == ["pw-dump"]:
                out = self.dump_text()
        if boom:
            raise subprocess.TimeoutExpired(argv, kw.get("timeout"))
        if kw.get("check") and rc != 0:
            raise subprocess.CalledProcessError(rc, argv, out, err)
        if not kw.get("text"):
            out, err = out.encode(), err.encode()
        return subprocess.CompletedProcess(argv, rc, out, err)

    def which(self, name, *a, **k):
        return None if name in self.env.get("missing", []) else "/usr/bin/" + name

    # service_control
    def sc_restart(self, *services, timeout=None, capture=False, force=False):
        self.log.append({"argv": ["sc", "restart", *services, f"timeout={timeout}"]})
        return True

    def sc_start(self, *services, timeout=None, capture=False):
        self.log.append({"argv": ["sc", "start", *services]})
        return True

    def sc_is_active(self, service):
        self.log.append({"argv": ["sc", "is_active", service]})
        return self.active.pop(0) if self.active else self.env.get("active_default", True)

    def sc_nrestarts(self, service):
        self.log.append({"argv": ["sc", "nrestarts", service]})
        return self.env.get("nrestarts")

    def sc_detect_init(self):
        self.log.append({"argv": ["sc", "detect_init"]})
        return self.env.get("init", "systemd")


def to_sinks(lst):
    return [SimpleNamespace(index=j["index"], name=j["name"], description=j.get("description", ""),
                            proplist=dict(j.get("properties") or {}),
                            channel_count=len(j["channel_map"].split(",")) if j.get("channel_map") else 0)
            for j in lst]


class FakePulse:
    world = None

    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def sink_list(self):
        w = FakePulse.world
        w.log.append({"argv": ["pactl", "--format=json", "list", "sinks"]})
        if w.env.get("pactl") is None:
            raise pulsectl.PulseOperationFailed("sinks")
        return to_sinks(json.loads(w.env["pactl"]))


class FakeDT(_dtmod.datetime):
    now_tuple = (2026, 12, 7, 10, 11, 12, 345678)

    @classmethod
    def now(cls, tz=None):
        return _dtmod.datetime(*FakeDT.now_tuple)


@contextlib.contextmanager
def world(env, dumps):
    w = World(env, dumps)
    saved = []

    def patch(obj, name, value):
        saved.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    patch(subprocess, "run", w.run)
    patch(shutil, "which", w.which)
    patch(time, "monotonic", lambda: w.mono)

    def sleep(s):
        w.mono += s
    patch(time, "sleep", sleep)
    patch(sc, "restart", w.sc_restart)
    patch(sc, "start", w.sc_start)
    patch(sc, "is_active", w.sc_is_active)
    patch(sc, "nrestarts", w.sc_nrestarts)
    patch(sc, "detect_init", w.sc_detect_init)
    FakePulse.world = w
    patch(pulsectl, "Pulse", FakePulse)
    FakeDT.now_tuple = tuple(env.get("now", FakeDT.now_tuple))
    patch(_dtmod, "datetime", FakeDT)

    def version(name):
        if env.get("asm_version"):
            return env["asm_version"]
        raise _im.PackageNotFoundError(name)
    patch(_im, "version", version)

    if not env.get("real_container"):
        patch(container, "running_in_container", lambda: False)
        patch(container, "host_exec", lambda: [])
    old_env = {k: os.environ.get(k) for k in CONTAINER_VARS}
    for k in CONTAINER_VARS:
        os.environ.pop(k, None)
    for k, v in env.get("osenv", {}).items():
        os.environ[k] = H2(v)

    dev = env.get("device")
    if dev:
        device_state.set_current_device(dev["out_game"], dev["out_chat"], dev["in"], "hesuvi",
                                        dev["name"], dev["label"])
    else:
        device_state.clear()
    patch(settings.GeneralSettings, "read_from_file", staticmethod(lambda: SimpleNamespace(
        aux_enabled=env.get("aux", False), streamer_mode=env.get("streamer", False),
        hrir_id=env.get("hrir_id") or None, micro_input_source=env.get("micro", ""))))
    patch(s2p, "_read_external_output_setting", lambda: env.get("ext", ""))
    patch(sps, "_read_external_output_setting", lambda: env.get("ext", ""))
    if not env.get("real_plugins"):
        lad = env.get("ladspa", {})
        patch(s2p, "_ladspa_plugin_ref", lambda pattern, resolved=None: H2(lad.get(pattern)))
        patch(s2p, "_deepfilter_plugin_ref", lambda: H2(env.get("dfn")))
    bundle = env.get("bundle", [])
    patch(hrir_catalog, "package_hrir_path",
          lambda hid: Path(HOME) / "bundle" / f"{hid}.wav" if hid in bundle else None)
    if "system_dirs" in env:
        patch(sdc, "_LADSPA_DIRS", tuple(H2(d) for d in env["system_dirs"]))
    sdc._host_ladspa_cache = None

    s2p._filter_chain_safe_mode = env.get("safe", False)
    s2p._auto_spatial_state.clear()
    s2p._output_fallback_active = None
    s2p._output_absent_since = None
    pw_utils._ABS_EXE_CACHE.clear()
    pw_utils._host_link_works = False
    pw_utils._host_link_logged.clear()
    pw_utils._perm_repair_attempted.clear()
    pw_utils._perm_repair_attempted_props.clear()
    pw_utils._POSITIONAL_FALLBACK_SEEN.clear()
    external_output._reset_state.clear()
    try:
        yield w
    finally:
        for obj, name, value in reversed(saved):
            setattr(obj, name, value)
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def H2(s):
    """@HOME@/@SYS@ tokens back to real paths."""
    if isinstance(s, str):
        return s.replace("@HOME@", HOME).replace("@SYS@", SYS)
    return s


# ── files ───────────────────────────────────────────────────────────────────

def snapshot():
    out = {}
    for base, tok in ((HOME, "@HOME@"), (SYS, "@SYS@")):
        for root, dirs, files in os.walk(base):
            rel = os.path.relpath(root, base)
            if rel != ".":
                out[f"{tok}/{rel}/"] = None
            for f in files:
                p = Path(root) / f
                key = f"{tok}/{p.relative_to(base)}"
                try:
                    out[key] = H(p.read_bytes().decode("utf-8", "surrogateescape"))
                except OSError:
                    out[key] = "<unreadable>"
    return out


def wipe():
    for base in (HOME, SYS):
        for p in Path(base).iterdir():
            shutil.rmtree(p) if p.is_dir() and not p.is_symlink() else p.unlink()


def write(rel, text):
    p = Path(H2(rel)) if rel.startswith("@") else Path(HOME) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(H2(text))


# ── synthetic graphs ────────────────────────────────────────────────────────

class G:
    def __init__(self, start=100):
        self.objs = []
        self.next = start
        self.ids = {}

    def _id(self):
        self.next += R.randint(1, 3)
        return self.next

    def node(self, name, mc="Audio/Sink", nick=None, params=None, extra=None):
        nid = self._id()
        props = {"node.name": name, "media.class": mc, "object.id": nid}
        if nick:
            props["node.nick"] = nick
        props.update(extra or {})
        info = {"state": "running", "props": props}
        if params is not None:
            info["params"] = params
        self.objs.append({"id": nid, "type": "PipeWire:Interface:Node", "info": info})
        self.ids.setdefault(name, nid)
        return nid

    def ports(self, node, direction, chans):
        out = {}
        for ch in chans:
            pid = self._id()
            props = {"node.id": node, "port.direction": direction, "port.name": f"{direction}_{ch}",
                     "audio.channel": ch}
            self.objs.append({"id": pid, "type": "PipeWire:Interface:Port", "info": {"props": props}})
            out[ch] = pid
        return out

    def link(self, on, op, inn, ip):
        lid = self._id()
        self.objs.append({"id": lid, "type": "PipeWire:Interface:Link", "info": {
            "output-node-id": on, "output-port-id": op, "input-node-id": inn, "input-port-id": ip,
            "state": "active", "props": {"link.output.node": on, "link.output.port": op,
                                         "link.input.node": inn, "link.input.port": ip}}})

    def text(self, drop=()):
        objs = [o for o in self.objs if not (o["type"].endswith("Node") and
                                             o["info"]["props"]["node.name"] in drop)]
        return json.dumps(objs, indent=R.choice([None, 2]))


def build_graph(dev, aux):
    g = G(start=R.randint(30, 300))
    nodes = {}   # name -> (id, in ports, out ports)

    def add(name, mc, ins, outs, p=0.85, nick=None, params=None):
        if R.random() >= p:
            return
        nid = g.node(name, mc, nick=nick, params=params)
        nodes[name] = (nid, g.ports(nid, "in", ins) if ins else {}, g.ports(nid, "out", outs) if outs else {})
        if R.random() < 0.03:  # CHA-1 duplicate
            g.node(name, mc)

    if dev:
        for o in sorted({dev["out_game"], dev["out_chat"]}):
            add(o, "Audio/Sink", R.choice([["FL", "FR"], ["FL", "FR"], ["AUX0", "AUX1"]]), ["FL", "FR"], p=0.9)
        add(dev["in"], "Audio/Source", None, R.choice([["MONO"], ["FL", "FR"]]), p=0.85)
    for name, (chans, nick) in EXTERNALS.items():
        params = None
        if R.random() < 0.2:
            params = {"PortConfig": [{"direction": "Input", "mode": "passthrough"}]}
        add(name, "Audio/Sink", chans, chans, p=0.55, nick=nick, params=params)
    chans = ["game", "chat", "media", "output"] + (["aux"] if aux or R.random() < 0.3 else [])
    for ch in chans:
        add(f"effect_output.sonar-{ch}-eq", "Stream/Output/Audio", None,
            ["FL", "FR"] if ch == "chat" else CH8, p=0.85)
    for suf, ch in (("", "game"), ("-media", "media"), ("-aux", "aux")):
        add(f"effect_input.virtual-surround-7.1-hesuvi{suf}", "Audio/Sink/Internal", CH8, None, p=0.7)
        add(f"effect_output.virtual-surround-7.1-hesuvi{suf}", "Stream/Output/Audio", None, ["FL", "FR"], p=0.7)
        add(f"effect_input.sonar-{ch}-downmix", "Audio/Sink/Internal", CH8, None, p=0.5)
        add(f"effect_output.sonar-{ch}-downmix", "Stream/Output/Audio", None, ["FL", "FR"], p=0.5)
        add(f"effect_input.sonar-{ch}-surround-levels", "Audio/Sink/Internal", CH8, None, p=0.4)
        add(f"effect_output.sonar-{ch}-surround-levels", "Stream/Output/Audio", None, CH8, p=0.4)
    for ch in ("Game", "Chat", "Media", "Aux"):
        c = ["FL", "FR"] if ch == "Chat" else R.choice([CH8, ["FL", "FR"]])
        add(f"Arctis_{ch}", "Audio/Sink", c, c, p=0.85)
    add("effect_input.sonar-micro-eq", "Stream/Input/Audio", ["MONO"], None, p=0.85)
    add("effect_output.sonar-micro-eq", "Audio/Source", None, R.choice([["MONO"], ["FL"]]), p=0.8)
    if R.random() < 0.6:
        aux_ports = [f"AUX{i}" for i in range(27) if R.random() < 0.9]
        add("effect_input.sonar-stream-mix", "Audio/Sink", aux_ports, None, p=1.0)

    # Applications on the channel sinks (Auto Spatial reads their format).
    for ch in ("Game", "Media", "Aux"):
        s = nodes.get(f"Arctis_{ch}")
        if s and R.random() < 0.6:
            n = R.choice([2, 6, 8])
            app = g.node(f"app-{ch}", "Stream/Output/Audio", params={"Format": [{"channels": n}]})
            op = g.ports(app, "out", ["FL"])
            g.link(app, op["FL"], s[0], next(iter(s[1].values())))
    # A bitstream / ASM stream into externals in passthrough mode.
    for name in EXTERNALS:
        s = nodes.get(name)
        if s and R.random() < 0.4:
            src = R.choice(["mpv", "effect_output.sonar-output-eq-x", "asm-clip-game"])
            app = g.node(src, "Stream/Output/Audio")
            op = g.ports(app, "out", ["FL"])
            g.link(app, op["FL"], s[0], next(iter(s[1].values())))

    # Random existing links between ASM outputs and plausible targets.
    outs = [n for n in nodes if nodes[n][2] and not n.startswith("alsa_")]
    ins = [n for n in nodes if nodes[n][1]]
    for o in outs:
        for _ in range(R.randint(0, 2)):
            if not ins:
                break
            t = R.choice(ins)
            oid, _, op = nodes[o]
            tid, ip, _ = nodes[t]
            for ch, p in op.items():
                if R.random() < 0.6:
                    q = ip.get(ch) or R.choice(list(ip.values()))
                    g.link(oid, p, tid, q)
    R.shuffle(g.objs)
    return g, nodes


def pactl_json(nodes):
    out = []
    idx = 40
    for name, (nid, ins, _) in nodes.items():
        if not ins or not (name.startswith(("alsa_output", "bluez_output", "Arctis_", "effect_input.sonar-output"))):
            continue
        idx += 1
        props = {}
        if name in EXTERNALS and EXTERNALS[name][1]:
            props["node.nick"] = EXTERNALS[name][1]
        if "SteelSeries" in name:
            props["device.vendor.id"] = "0x1038"
        cmap = ",".join({"FL": "front-left", "FR": "front-right"}.get(c, c.lower()) for c in ins)
        out.append({"index": idx, "name": name, "description": name, "properties": props, "channel_map": cmap})
    R.shuffle(out)
    return json.dumps(out)


def resp(prefix, rc=0, stdout="", stderr="", times=-1, error=False):
    return {"prefix": prefix, "rc": rc, "stdout": stdout, "stderr": stderr, "times": times, "error": error}


PERM_OK = "  default: rwxml\n  42: rwxml\n"


def link_responses():
    r = []
    c = R.random()
    if c < 0.5:
        return r
    if c < 0.62:
        r.append(resp(["pw-link"], rc=1, stderr="failed to link ports: File exists\n", times=R.choice([1, -1])))
    elif c < 0.8:
        r.append(resp(["pw-link"], rc=1, stderr="failed to link ports: Operation not permitted\n",
                      times=R.choice([1, 2, -1])))
        r.append(resp(["pw-cli", "--", "permissions"], rc=0, stderr=R.choice(["", "Error: denied\n"]),
                      times=R.choice([1, -1])))
        r.append(resp(["pw-cli", "--", "get-permissions"], stdout=R.choice([PERM_OK, ""])))
    elif c < 0.93:
        r.append(resp(["pw-link"], rc=R.choice([0, 1]), stderr="failed: No such file or directory\n",
                      times=R.choice([1, -1])))
    else:
        r.append(resp(["pw-link"], error=True, times=1))
    return r


def setparam_responses():
    c = R.random()
    if c < 0.6:
        return []
    if c < 0.75:
        return [resp(["pw-cli", "set-param"], rc=1, stderr="Error: invalid param\n", times=R.choice([1, -1]))]
    if c < 0.9:
        return [resp(["pw-cli", "set-param"], rc=0, stderr="Operation not permitted\n", times=R.choice([1, 2])),
                resp(["pw-cli", "--", "permissions"], rc=0, times=-1),
                resp(["pw-cli", "--", "get-permissions"], stdout=R.choice([PERM_OK, ""]))]
    return [resp(["pw-cli", "set-param"], error=True, times=1)]


def version_response():
    c = R.random()
    if c < 0.25:
        return []
    if c < 0.85:
        v = R.choice(["1.4.2", "1.6.7", "1.2.7"])
        return [resp(["pw-cli", "--version"], stdout=f"pw-cli\nCompiled with libpipewire {v}\nLinked with libpipewire {v}\n")]
    if c < 0.93:
        return [resp(["pw-cli", "--version"], rc=1, stdout="garbage\n")]
    return [resp(["pw-cli", "--version"], error=True)]


# ── fixtures ────────────────────────────────────────────────────────────────

def rand_spatial_json():
    d = {}
    for key, vals in (("enabled", [True, True, False, 0, 1]), ("auto", [True, False, False]),
                      ("mode", ["speakers", "headphones", None]), ("immersion", [0, 50, 73, 100]),
                      ("distance", [0, 0, 12, 50])):
        if R.random() < 0.7:
            d[key] = R.choice(vals)
    if R.random() < 0.4:
        d["channel_gains"] = {ch: R.choice([0.0, 3.0, -6.5, 1.5]) for ch in R.sample(CH8, R.randint(1, 4))}
    if R.random() < 0.04:
        return "[1]"
    return json.dumps(d)


def rand_env(kind):
    dev = R.choice([DUAL, DUAL, SINGLE, None if kind != "apply" else DUAL])
    return {
        "device": dev, "aux": R.random() < 0.35, "streamer": R.random() < 0.3,
        "ext": R.choice(["", "", "LG TV", HDMI2, "Missing TV", BUDS]),
        "hrir_id": R.choice(["", "atmos", "dolby"]),
        "micro": R.choice(["", "", "__auto__", "__manual__", "alsa_input.usb-HyperX-00.analog-stereo",
                           (dev or SINGLE)["in"]]),
        "ladspa": {p: v for p, v in (("sc4m_1916.so", "/usr/lib/ladspa/sc4m_1916.so"),
                                     ("plate_1423.so", R.choice(["/usr/lib64/ladspa/plate_1423.so", "plate_1423"])),
                                     ("fast_lookahead_limiter_1913.so", "@HOME@/.ladspa/fast_lookahead_limiter_1913.so"))
                   if R.random() < 0.7},
        "dfn": R.choice([None, "/usr/lib/ladspa/libdeep_filter_ladspa.so"]),
        "bundle": R.sample(["atmos", "dolby", "sonar"], R.randint(0, 3)),
        "safe": R.random() < 0.1,
        "active": [R.random() < 0.7 for _ in range(R.randint(0, 6))],
        "active_default": R.random() < 0.8,
        "nrestarts": R.choice([None, 0, 1, 3, 7]),
        "init": R.choice(["systemd", "systemd", "dinit"]),
        "asm_version": R.choice(["", "1.7.15", "1.8.0"]),
        "clock": R.choice([1000.0, 52.5, 123456.25]),
        "now": R.choice([(2026, 12, 7, 10, 11, 12, 345678), (2025, 1, 2, 3, 4, 5, 0)]),
    }


def link_fixtures(env):
    for ch in ("game", "media", "aux"):
        if R.random() < 0.7:
            write(AM + ("sonar_spatial_audio.json" if ch == "game" else f"sonar_spatial_audio_{ch}.json"),
                  rand_spatial_json())
    if R.random() < 0.5:
        choices = [HDMI2, HDMI8, DOCK, BUDS, "bluez_output.gone.1", "alsa_output.pci-0000_01_00.1.hdmi-surround51",
                   "", None] + ([env["device"]["out_game"]] if env["device"] else [])
        write(AM + "channel_output_devices.json",
              json.dumps({ch: R.choice(choices) for ch in R.sample(["game", "media", "aux", "chat"], R.randint(1, 4))}))
    if R.random() < 0.3:
        write(AM + "sonar_output_passthrough.json", json.dumps({"enabled": R.random() < 0.6}))
    c = R.random()
    if c < 0.4:
        write(FC + "sonar-output-eq.conf", f'# x\n    node.target = "{R.choice([HDMI2, HDMI8, BUDS, "gone.sink", ""])}"\n')
    elif c < 0.5:
        write(FC + "sonar-output-eq.conf", "garbage without target\n")
    if R.random() < 0.6:
        write(AM + ".sonar_output_setting_snapshot", R.choice([env["ext"], env["ext"], "LG TV\n", "other"]))
    if R.random() < 0.5:
        write(".local/share/pipewire/hrir_hesuvi/hrir.wav", "RIFF")
    if R.random() < 0.3:
        write(AM + "stream_mix.json", json.dumps({ch: {"volume": R.choice([0, 30, 100, 77]), "muted": R.random() < 0.2}
                                                  for ch in R.sample(list(stream_mix.STREAM_CHANNELS), 3)}))
    for hid in env["bundle"]:
        write(f"bundle/{hid}.wav", f"RIFF-{hid}")


# ── calls ───────────────────────────────────────────────────────────────────

def call(w, fn, a):
    def data():
        name = a.get("data")
        return json.loads(w.dumps[name]) if name else None

    if fn == "advance":
        w.mono += a["s"]
        return None
    if fn == "set_dump":
        w.dump = a["dump"]
        return None
    if fn == "write":
        write(a["path"], a["text"])
        return None
    if fn == "reset_safe":
        return s2p.reset_filter_chain_safe_mode()
    if fn == "armed":
        return s2p.is_filter_chain_safe_mode_armed()
    if fn == "restore_disabled":
        return s2p._restore_disabled_configs()
    if fn == "clear_restore":
        return s2p.clear_safe_mode_and_restore()
    if fn == "maybe_recover":
        return s2p.maybe_recover_from_safe_mode()
    if fn == "enter_safe":
        return s2p._enter_filter_chain_safe_mode()
    if fn == "poll_stable":
        return s2p._poll_filter_chain_stable()
    if fn == "restart_fc":
        return s2p._restart_filter_chain()
    if fn == "healthy":
        return s2p.ensure_filter_chain_healthy()
    if fn == "env_versions":
        return s2p._current_env_versions()
    if fn == "dinit_settled":
        return s2p._dinit_crash_loop_settled("filter-chain", a["window"], a["interval"])
    if fn == "hrir_choice":
        return s2p.apply_hrir_choice(a["id"] or None)
    if fn == "spatial_change":
        return s2p.apply_spatial_audio_change()
    if fn == "regen_hesuvi":
        return s2p.regenerate_hesuvi_if_changed(live_apply=a["live"])
    if fn == "live_apply":
        return s2p._live_apply_hesuvi(a["channel"], a["old"], a["new"])
    if fn == "auto_engaged":
        return s2p._auto_spatial_engaged(a["channel"], a["surround"])
    if fn == "spatial_links":
        ch = tuple(a["channels"]) if a["channels"] is not None else None
        sk = set(a["skip"]) if a["skip"] is not None else None
        return s2p.ensure_spatial_eq_links(ch, data(), sk)
    if fn == "eq_target":
        return list(s2p._spatial_eq_target(a["channel"], a["spatial"], a["dest"], data()))
    if fn == "node_in_graph":
        return s2p._node_in_graph(data(), a["name"])
    if fn == "configured_ext":
        return s2p._get_configured_external_output()
    if fn == "note_fallback":
        return s2p._note_output_fallback(a["absent"] or None)
    if fn == "physical_links":
        sk = set(a["skip"]) if a["skip"] is not None else None
        return s2p.ensure_physical_output_links(data(), sk)
    if fn == "release_links":
        return s2p.release_physical_output_links(data())
    if fn == "micro_source":
        return s2p.resolve_micro_input_source()
    if fn == "micro_link":
        return s2p.ensure_micro_capture_link(data())
    if fn == "stream_links":
        return s2p.ensure_stream_mix_links(data())
    if fn == "apply_stream_mix":
        return stream_mix.apply_stream_mix(a["state"])
    if fn == "channel_destination":
        return s2p.channel_destination(a["channel"], data())
    if fn == "resolve_external":
        return list(s2p._resolve_external_output(a["override"] or None))
    # plugins (real resolver)
    if fn == "ladspa_ref":
        return s2p._ladspa_plugin_ref(a["pattern"], H2(a.get("resolved")))
    if fn == "dfn_ref":
        return s2p._deepfilter_plugin_ref()
    if fn == "find_ladspa":
        return sdc._find_ladspa_plugin(a["pattern"])
    if fn == "find_best_dfn":
        return sdc._find_best_deepfilter_ladspa()
    if fn == "container_env":
        from arctis_sound_manager.bug_reporter import _detect_container_env
        return _detect_container_env()
    if fn == "reset_host_cache":
        return sdc._reset_host_ladspa_cache()
    raise ValueError(fn)


def run_call(w, fn, a):
    try:
        return enc(call(w, fn, a))
    except Exception as e:  # noqa: BLE001
        return "exc:" + ("OSError" if isinstance(e, OSError) else type(e).__name__)


def state():
    return enc({
        "safe": bool(s2p._filter_chain_safe_mode),
        "auto": {ch: [st["on"], st["since"]] for ch, st in s2p._auto_spatial_state.items()},
        "fallback": s2p._output_fallback_active,
        "absent": s2p._output_absent_since,
    })


CASES = []
DUMPS = {}


def add_case(kind, env, dumps, fixtures, calls):
    """fixtures(w) writes the starting files inside the world (it may run
    Python generators that read the graph)."""
    wipe()
    for k, v in dumps.items():
        DUMPS[k] = v
    with world(env, DUMPS) as w:
        fixtures(w)
        w.log.clear()
        w.mono = env.get("clock", 1000.0)
        before = snapshot()
        results = [run_call(w, fn, a) for fn, a in calls]
        after = snapshot()
        CASES.append({
            "kind": kind, "env": env, "calls": [{"fn": f, "args": a} for f, a in calls],
            "results": results, "log": w.log, "state": state(), "mono": enc(w.mono),
            "before": before,
            "after": {k: v for k, v in after.items() if before.get(k, 0) != v},
            "removed": sorted(k for k in before if k not in after),
        })


# ── case generators ─────────────────────────────────────────────────────────

SAFE_FNS = ["reset_safe", "armed", "restore_disabled", "clear_restore", "maybe_recover", "enter_safe",
            "poll_stable", "restart_fc", "healthy", "healthy", "env_versions", "dinit_settled"]


def gen_safe(n):
    names = sorted(s2p._ASM_CONF_NAMES)
    for i in range(n):
        env = rand_env("safe")
        env["safe"] = R.random() < 0.45
        env["responses"] = version_response()

        def fx(w, env=env):
            for nm in names:
                if R.random() < 0.35:
                    write(FC + nm, f"# {nm}\n")
                if R.random() < 0.25:
                    write(FCD + nm, f"# disabled {nm}\n")
            if R.random() < 0.3:
                write(FC + "mine.conf", "# user\n")
            if R.random() < 0.05:
                write(FCD + "other.conf", "# not ours\n")
            if R.random() < 0.03:
                shutil.rmtree(Path(HOME) / FCD, ignore_errors=True)
                write(".config/pipewire/filter-chain.conf.d.disabled", "a file\n")
            c = R.random()
            if c < 0.3:
                write(AM + "filter_chain_safe_mode.json", json.dumps({
                    "timestamp": "x", "asm_version": R.choice(["1.7.15", "1.8.0", "unknown"]),
                    "pipewire_version": R.choice(["1.4.2", "1.6.7", "unknown"])}))
            elif c < 0.38:
                write(AM + "filter_chain_safe_mode.json", R.choice(["{}", "[1]", "null", "garbage", '"s"']))
        calls = []
        for _ in range(R.randint(1, 3)):
            fn = R.choice(SAFE_FNS)
            a = {}
            if fn == "dinit_settled":
                a = {"window": R.choice([12.0, 3.0, 2.5, 0.4]), "interval": R.choice([1.0, 2.0, 0.5])}
            calls.append((fn, a))
        add_case("safe", env, {}, fx, calls)


LINK_FNS = ["spatial_links", "spatial_links", "spatial_links", "eq_target", "node_in_graph", "configured_ext",
            "note_fallback", "physical_links", "physical_links", "physical_links", "release_links", "micro_source",
            "micro_link", "micro_link", "stream_links", "stream_links", "apply_stream_mix", "channel_destination",
            "resolve_external", "auto_engaged", "advance", "advance", "set_dump"]


def rand_link_call(env, names, main, alt):
    fn = R.choice(LINK_FNS)
    data = R.choice([None, main])
    chans = ["game", "media", "aux", "chat", "output"]
    if fn == "spatial_links":
        return fn, {"channels": R.choice([None, None, ["game"], ["media", "game"], ["aux", "chat", "game"], []]),
                    "data": data, "skip": R.choice([None, None, [], R.sample(names, min(2, len(names)))])}
    if fn == "eq_target":
        return fn, {"channel": R.choice(chans[:3]), "spatial": R.random() < 0.5,
                    "dest": R.choice(names + [""]), "data": data}
    if fn == "node_in_graph":
        return fn, {"name": R.choice(names + ["nope"]), "data": data}
    if fn == "note_fallback":
        return fn, {"absent": R.choice(["", HDMI2, "x"])}
    if fn == "physical_links":
        return fn, {"data": data, "skip": R.choice([None, None, [], R.sample(names, min(2, len(names)))])}
    if fn in ("release_links", "micro_link", "stream_links"):
        return fn, {"data": data}
    if fn == "apply_stream_mix":
        st = None
        if R.random() < 0.5:
            st = {ch: {"volume": R.choice([0, 50, 100]), "muted": R.random() < 0.3}
                  for ch in R.sample(list(stream_mix.STREAM_CHANNELS), 5)}
        return fn, {"state": st}
    if fn == "channel_destination":
        return fn, {"channel": R.choice(chans[:4]), "data": data}
    if fn == "resolve_external":
        return fn, {"override": R.choice(["", "", "LG TV", HDMI8, "nope"])}
    if fn == "auto_engaged":
        return fn, {"channel": R.choice(chans[:3]), "surround": R.random() < 0.6}
    if fn == "advance":
        return fn, {"s": R.choice([1.0, 5.0, 9.5, 10.0, 12.0])}
    if fn == "set_dump":
        return fn, {"dump": R.choice([main, alt])}
    return fn, {}


def gen_links(n):
    for i in range(n):
        env = rand_env("link")
        g, nodes = build_graph(env["device"], env["aux"])
        main, alt = f"l{i}", f"l{i}b"
        drop = set(R.sample(sorted(nodes), min(len(nodes), R.randint(1, 4))))
        if R.random() < 0.5:
            drop |= set(EXTERNALS)
        dumps = {main: g.text(), alt: g.text(drop)}
        env["dump"] = main
        env["pactl"] = pactl_json(nodes) if R.random() < 0.9 else None
        env["responses"] = link_responses() + setparam_responses()
        names = sorted(nodes)
        calls = [rand_link_call(env, names, main, alt) for _ in range(R.randint(1, 6))]
        add_case("link", env, dumps, lambda w, env=env: link_fixtures(env), calls)


def gen_live():
    """The live capture (go/internal/pw/testdata): the real ASM graph."""
    text = gzip.decompress((HERE.parent.parent / "pw" / "testdata" / "live_pwdump.json.gz").read_bytes()).decode()
    pactl = json.loads(gzip.decompress((HERE.parent.parent / "pw" / "testdata" / "live_pactl.json.gz").read_bytes()))
    for i in range(40):
        env = rand_env("link")
        env["device"] = SINGLE
        env["dump"] = "live"
        env["pactl"] = json.dumps(pactl["sinks"])
        env["responses"] = link_responses() + setparam_responses()
        names = ["alsa_output.usb-SteelSeries_Arctis_Nova_7-00.analog-stereo", "effect_input.sonar-game-eq",
                 "effect_input.virtual-surround-7.1-hesuvi", "Arctis_Game"]
        calls = [rand_link_call(env, names, "live", "live") for _ in range(R.randint(1, 5))]
        add_case("live", env, {"live": text}, lambda w, env=env: link_fixtures(env), calls)


def gen_apply(n):
    for i in range(n):
        env = rand_env("apply")
        g, nodes = build_graph(env["device"], env["aux"])
        main = f"a{i}"
        env["dump"] = main
        env["pactl"] = pactl_json(nodes)
        env["responses"] = setparam_responses() + link_responses()

        def fx(w, env=env):
            link_fixtures(env)
            # HeSuVi confs as the Python wrote them for an earlier slider state.
            for ch in s2p.spatial_channels():
                if R.random() < 0.8:
                    s2p.generate_hesuvi_conf(R.choice([0, 50, 73, 100]), R.choice([0, 0, 12, 50]),
                                             channel=ch)
            # The slider moved since: rewrite (some of) the spatial JSON.
            for ch in ("game", "media", "aux"):
                if R.random() < 0.6:
                    write(AM + ("sonar_spatial_audio.json" if ch == "game" else f"sonar_spatial_audio_{ch}.json"),
                          rand_spatial_json())
        calls = []
        for _ in range(R.randint(1, 3)):
            fn = R.choice(["spatial_change", "spatial_change", "regen_hesuvi", "hrir_choice", "physical_links",
                           "spatial_links", "advance"])
            a = {}
            if fn == "regen_hesuvi":
                a = {"live": R.random() < 0.7}
            elif fn == "hrir_choice":
                a = {"id": R.choice(["", "atmos", "dolby", "bogus"])}
            elif fn == "physical_links":
                a = {"data": None, "skip": None}
            elif fn == "spatial_links":
                a = {"channels": None, "data": None, "skip": None}
            elif fn == "advance":
                a = {"s": 11.0}
            calls.append((fn, a))
        add_case("apply", env, {main: g.text()}, fx, calls)


def hesuvi_text(ch, im, di, sp):
    write(AM + ("sonar_spatial_audio.json" if ch == "game" else f"sonar_spatial_audio_{ch}.json"), json.dumps(sp))
    return s2p.generate_hesuvi_conf(im, di, output_path=Path(HOME) / "tmp" / "h.conf", channel=ch)


def rand_sp():
    sp = {"enabled": R.random() < 0.8, "mode": R.choice(["speakers", "headphones"])}
    if R.random() < 0.7:
        sp["channel_gains"] = {c: R.choice([0.0, 0.0, 3.0, -6.0, 1.5, -12.0]) for c in CH8}
    return sp


def mutate(t):
    lines = t.split("\n")
    if not lines:
        return t
    i = R.randrange(len(lines))
    op = R.random()
    if op < 0.2:
        del lines[i]
    elif op < 0.4:
        lines[i] = lines[i].replace("Gain = ", "Gain = -", 1).replace("= 0.", "= -.", 1)
    elif op < 0.55:
        lines[i] = lines[i].replace("Gain = ", "Gain = 1.2.", 1)
    elif op < 0.7:
        lines[i] = lines[i] + " "
    elif op < 0.8:
        lines[i] = lines[i].replace("name = ", "name = x", 1)
    elif op < 0.9:
        lines[i] = "  # comment " + str(R.randint(0, 9))
    else:
        lines[i] = lines[i].replace('" = ', '" = 7', 1)
    return "\n".join(lines)


def gen_diff_cases(n):
    """Pure diff_filter_conf / diff_hesuvi_controls over generated confs."""
    env = rand_env("apply")
    env["device"] = DUAL
    env["ladspa"] = {"sc4m_1916.so": "/usr/lib/ladspa/sc4m_1916.so", "plate_1423.so": "/usr/lib64/ladspa/plate_1423.so",
                     "gate_1410.so": "/usr/lib/ladspa/gate_1410.so",
                     "librnnoise_ladspa.so": "/usr/lib/ladspa/librnnoise_ladspa.so",
                     "fast_lookahead_limiter_1913.so": "/usr/lib/ladspa/fast_lookahead_limiter_1913.so"}
    env["dfn"] = "/usr/lib/ladspa/libdeep_filter_ladspa.so"
    wipe()
    out = []
    with world(env, {}):
        for i in range(n):
            k = R.random()
            if k < 0.45:
                ch = R.choice(["game", "chat", "media", "output"])
                nb = R.choice([0, 1, 3, 10])
                types = [R.choice(["peakingEQ", "lowShelving", "highShelving", "lowPass"]) for _ in range(nb)]

                def bands():
                    return [EqBand(freq=float(R.choice([31, 62, 125, 1000, 8000])), gain=R.choice([0.0, 3.0, -2.5, 6.0]),
                                   q=R.choice([0.707, 1.0, 2.5]), type=t, enabled=True) for t in types]
                p = Path(HOME) / "tmp" / "e.conf"
                p.parent.mkdir(parents=True, exist_ok=True)
                smart_on = R.random() < 0.5
                sv = lambda: {"enabled": smart_on, "level": R.choice([0.0, 50.0, 100.0]),  # noqa: E731
                              "loudness": R.choice(["balanced", "quiet"])}
                bo = R.choice([0.0, 3.0])
                a = s2p.generate_sonar_eq_conf(ch, bands(), R.choice([0.0, 2.0]), 0.0, 0.0, output_path=p,
                                               boost_db=bo, smart_volume=sv())
                b = s2p.generate_sonar_eq_conf(ch, bands(), R.choice([0.0, 2.0]), 0.0, 0.0, output_path=p,
                                               boost_db=R.choice([bo, bo, 0.0, 6.0]), smart_volume=sv())
                if R.random() < 0.35:
                    b = mutate(b)
                for lad in (False, True):
                    try:
                        res = enc(ordered(s2p.diff_filter_conf(a, b, ladspa=lad)))
                    except Exception as e:  # noqa: BLE001
                        res = "exc:" + type(e).__name__
                    out.append({"fn": "diff_filter_conf", "old": H(a), "new": H(b), "ladspa": lad, "result": res})
            elif k < 0.6:
                p = Path(HOME) / "tmp" / "m.conf"
                p.parent.mkdir(parents=True, exist_ok=True)

                def nr():
                    return {"noiseCanceling": {"enabled": True, "value": R.choice([0.5, 0.9]), "engine": "rnnoise"},
                            "bgReduction": {"enabled": True, "value": R.choice([0.2, 0.5])},
                            "impactReduction": {"enabled": False, "value": 0.0},
                            "noiseGate": {"enabled": True, "value": R.choice([-40.0, -50.0]), "auto": False},
                            "compressor": {"enabled": True, "value": R.choice([0.3, 0.6])}}
                n1 = nr()
                a = s2p.generate_sonar_micro_conf([], 0.0, 0.0, 0.0, output_path=p, boost_db=R.choice([0.0, 4.0]),
                                                  noise_canceling=n1["noiseCanceling"], noise_reduction=n1)
                n2 = nr()
                b = s2p.generate_sonar_micro_conf([], 0.0, 0.0, 0.0, output_path=p, boost_db=R.choice([0.0, 4.0]),
                                                  noise_canceling=n2["noiseCanceling"], noise_reduction=n2)
                if R.random() < 0.3:
                    b = mutate(b)
                for lad in (False, True):
                    try:
                        res = enc(ordered(s2p.diff_filter_conf(a, b, ladspa=lad)))
                    except Exception as e:  # noqa: BLE001
                        res = "exc:" + type(e).__name__
                    out.append({"fn": "diff_filter_conf", "old": H(a), "new": H(b), "ladspa": lad, "result": res})
            else:
                ch = R.choice(["game", "media", "aux"])
                sp = rand_sp()
                di = R.choice([0, 12, 50])
                a = hesuvi_text(ch, R.choice([0, 50, 100]), di, sp)
                if R.random() < 0.7:
                    sp2 = dict(sp)
                    if R.random() < 0.6:
                        sp2["channel_gains"] = {c: R.choice([0.0, 2.0, -3.0]) for c in CH8}
                    di2 = di if R.random() < 0.7 else R.choice([0, 12, 50])
                else:
                    sp2, di2 = rand_sp(), R.choice([0, 12, 50])
                b = hesuvi_text(ch, R.choice([0, 50, 73, 100]), di2, sp2)
                if R.random() < 0.3:
                    b = mutate(b)
                try:
                    res = enc(ordered(s2p.diff_hesuvi_controls(a, b)))
                except Exception as e:  # noqa: BLE001
                    res = "exc:" + type(e).__name__
                out.append({"fn": "diff_hesuvi_controls", "old": H(a), "new": H(b), "result": res})
                HESUVI_PAIRS.append((H(a), H(b)))
    return out


def gen_plugins(n):
    for i in range(n):
        env = {"real_plugins": True, "real_container": True, "device": None,
               "system_dirs": ["@SYS@/sys1", "@SYS@/sys2", "@SYS@/missing"], "responses": []}
        osenv = R.choice([{}, {}, {"FLATPAK_ID": "org.asm"}, {"SNAP": "/snap/asm"}, {"container": "distrobox"},
                          {"CONTAINER_ID": "box"}, {"DISTROBOX_ENTER_PATH": "/usr/bin/distrobox-enter"},
                          {"container": "podman"}, {"CONTAINER_ID": "", "container": "distrobox"}])
        lp = R.choice(["", "", "@SYS@/lp1", "@SYS@/lp1/:@HOME@/custom:", "@SYS@/sys2", "@SYS@//lp1"])
        if lp:
            osenv = dict(osenv, LADSPA_PATH=lp)
        env["osenv"] = osenv
        if R.random() < 0.2:
            env["missing"] = ["distrobox-host-exec"]
        c = R.random()
        if c < 0.5:
            listing = [f"/hostfs/usr/lib64/ladspa/{n}" for n in R.sample(["plate_1423.so", "sc4m_1916.so", "librnnoise_ladspa.so",
                                                                   "libdeep_filter_ladspa-0.5.6.so"], R.randint(0, 3))]
            if R.random() < 0.4:
                listing.append("@SYS@/sys1/" + R.choice(["plate_1423.so", "gate_1410.so"]))
            env["responses"].append(resp(["distrobox-host-exec", "sh", "-c"],
                                         stdout="\n".join(listing) + R.choice(["\n", "", "\n\n  \n"])))
        elif c < 0.6:
            env["responses"].append(resp(["distrobox-host-exec", "sh", "-c"], rc=1))
        elif c < 0.65:
            env["responses"].append(resp(["distrobox-host-exec", "sh", "-c"], error=True))

        def fx(w):
            dirs = ["@SYS@/sys1", "@SYS@/sys2", "@SYS@/lp1", "@HOME@/custom", "@HOME@/.ladspa"]
            files = ["plate_1423.so", "sc4m_1916.so", "gate_1410.so", "librnnoise_ladspa.so",
                     "librnnoise_ladspa-0.4.so", "fast_lookahead_limiter_1913.so", "libdeep_filter_ladspa.so",
                     "libdeep_filter_ladspa-0.5.6-x86_64.so", "libdeep_filter_ladspa-0.10.1.so", "README"]
            for d in dirs:
                if R.random() < 0.15:
                    continue
                (Path(H2(d))).mkdir(parents=True, exist_ok=True)
                used = set()
                for f in R.sample(files, R.randint(0, 4)):
                    fam = next((p for p in ("librnnoise", "libdeep_filter") if f.startswith(p)), f)
                    if fam in used:
                        continue  # one match per pattern per dir: readdir order is not portable
                    used.add(fam)
                    if R.random() < 0.08:
                        (Path(H2(d)) / f).mkdir()
                    else:
                        write(f"{d}/{f}", "ELF" + "x" * R.randint(0, 40))
            if R.random() < 0.1:
                shutil.rmtree(Path(HOME) / ".ladspa", ignore_errors=True)
                write(".ladspa", "not a dir\n")
        calls = []
        for _ in range(R.randint(1, 5)):
            fn = R.choice(["ladspa_ref", "ladspa_ref", "ladspa_ref", "dfn_ref", "find_ladspa", "find_best_dfn",
                           "container_env", "reset_host_cache"])
            a = {}
            if fn in ("ladspa_ref", "find_ladspa"):
                a = {"pattern": R.choice(PATTERNS)}
                if fn == "ladspa_ref" and R.random() < 0.2:
                    a["resolved"] = R.choice(["@SYS@/sys1/plate_1423.so", "/nonexistent/plate_1423.so",
                                              "@HOME@/x/plate_1423.so"])
            calls.append((fn, a))
        add_case("plugins", env, {}, fx, calls)


def gen_focused(n):
    """Sequences the random mix reaches too rarely: the Auto Spatial dwell,
    the Output fallback grace window, dinit crash-loop settling, live apply."""
    for i in range(n):
        env = rand_env("link")
        env["device"] = R.choice([DUAL, SINGLE])
        kind = i % 4
        if kind == 0:  # Auto Spatial dwell
            g, nodes = build_graph(env["device"], env["aux"])
            main = f"f{i}"
            env["dump"] = main
            env["pactl"] = pactl_json(nodes)
            calls = []
            for _ in range(R.randint(3, 8)):
                c = R.random()
                if c < 0.4:
                    calls.append(("auto_engaged", {"channel": R.choice(["game", "media"]), "surround": R.random() < 0.75}))
                elif c < 0.7:
                    calls.append(("advance", {"s": R.choice([4.0, 5.0, 6.0, 10.0])}))
                else:
                    calls.append(("spatial_links", {"channels": None, "data": R.choice([None, main]), "skip": None}))

            def fx(w, env=env):
                link_fixtures(env)
                for ch in ("game", "media", "aux"):
                    write(AM + ("sonar_spatial_audio.json" if ch == "game" else f"sonar_spatial_audio_{ch}.json"),
                          json.dumps({"enabled": True, "auto": True, "mode": R.choice(["headphones", "headphones", "speakers"])}))
            add_case("auto", env, {main: g.text()}, fx, calls)
        elif kind == 1:  # Output fallback grace window
            g, nodes = build_graph(env["device"], env["aux"])
            main, alt = f"f{i}", f"f{i}b"
            ext = R.choice([HDMI2, HDMI8, BUDS])
            env["ext"] = R.choice(["LG TV", ext])
            env["dump"] = main
            env["pactl"] = pactl_json(nodes)
            dumps = {main: g.text(drop=set(EXTERNALS)), alt: g.text()}
            calls = []
            for _ in range(R.randint(3, 8)):
                c = R.random()
                if c < 0.5:
                    calls.append(("physical_links", {"data": R.choice([None, main, main, alt]),
                                                     "skip": R.choice([None, None, [env["device"]["out_game"]]])}))
                elif c < 0.85:
                    calls.append(("advance", {"s": R.choice([4.0, 5.0, 6.0, 10.0])}))
                else:
                    calls.append(("set_dump", {"dump": R.choice([main, alt])}))

            def fx(w, env=env, ext=ext):
                link_fixtures(env)
                write(FC + "sonar-output-eq.conf", f'    node.target = "{ext}"\n')
                write(AM + ".sonar_output_setting_snapshot", env["ext"])
            add_case("fallback", env, dumps, fx, calls)
        elif kind == 2:  # dinit / NRestarts health checks
            env["init"] = R.choice(["dinit", "dinit", "systemd"])
            env["nrestarts"] = R.choice([None, None, 2, 3])
            env["active"] = [True] + [R.random() < 0.5 for _ in range(14)]
            env["safe"] = False
            env["responses"] = version_response()

            def fx(w):
                write(FC + R.choice(sorted(s2p._ASM_CONF_NAMES)), "# x\n")
            add_case("health", env, {}, fx, [("healthy", {})] + [("healthy", {})] * R.randint(0, 1))
        else:  # live apply of a HeSuVi value change
            g, nodes = build_graph(env["device"], env["aux"])
            main = f"f{i}"
            env["dump"] = main
            env["responses"] = setparam_responses()
            calls = []
            for _ in range(R.randint(1, 3)):
                old, new = R.choice(HESUVI_PAIRS)
                calls.append(("live_apply", {"channel": R.choice(["game", "media", "aux"]), "old": old, "new": new}))
            add_case("live_apply", env, {main: g.text()}, lambda w, env=env: link_fixtures(env), calls)


HESUVI_PAIRS = []


def gen_pure_helpers():
    """fnmatch / pathlib / PurePath.stem as the plugin search uses them."""
    import fnmatch
    out = []
    names = ["plate_1423.so", "librnnoise_ladspa.so", "librnnoise_ladspa-0.4.so", "libdeep_filter_ladspa.so",
             "libdeep_filter_ladspa-0.5.6-x86_64.so", "a.so", ".so", "x[1].so", "x!.so", "README", "LIBRNNOISE.so",
             "b]c.so", "a\\b.so", "tab\t.so", "ünï.so"]
    pats = ["*.so", "librnnoise*.so", "libdeep_filter_ladspa*.so", "plate_1423.so", "?.so", "[ab].so", "[!a].so",
            "x[1].so", "x[[]1].so", "[]]*", "[!]]*", "b]c.so", "a\\b.so", "[a-c]*", "*[", "[", "[!", "*.[s]o",
            "librnnoise*", "*"]
    for n in names:
        for pt in pats:
            out.append({"fn": "fnmatch", "a": n, "b": pt, "r": fnmatch.fnmatch(n, pt)})
    for pth in ["/a/b", "/a/b/", "//a/b", "///a//b/./c", "a/./b", "./a", ".", "", "/", "/a/../b", "a//"]:
        out.append({"fn": "pathlib", "a": pth, "b": "", "r": str(Path(pth))})
    for nm in ["plate_1423.so", ".so", "a.", "a.b.c", "noext", "..so", "x.tar.gz"]:
        out.append({"fn": "stem", "a": nm, "b": "", "r": Path(nm).stem})
    return out


def gen_package_hrir():
    out = []
    for hid in ["atmos", "dolby", "none", "sonic+", "../../../../etc/passwd", "", "bogus", "dh++"]:
        p = hrir_catalog.package_hrir_path(hid)
        rel = None if p is None else os.path.relpath(p, hrir_catalog._HRIR_DIR.resolve())
        out.append({"id": hid, "rel": rel})
    return out


def main():
    real_pkg = hrir_catalog.package_hrir_path
    pkg = gen_package_hrir()
    diffs = gen_diff_cases(int(os.environ.get("PARITY_DIFFS", "500")))
    gen_safe(int(os.environ.get("PARITY_SAFE", "300")))
    gen_focused(int(os.environ.get("PARITY_FOCUSED", "240")))
    gen_links(int(os.environ.get("PARITY_LINKS", "700")))
    gen_live()
    gen_apply(int(os.environ.get("PARITY_APPLY", "200")))
    gen_plugins(int(os.environ.get("PARITY_PLUGINS", "250")))
    assert hrir_catalog.package_hrir_path is real_pkg
    out = {"dumps": DUMPS, "cases": CASES, "diffs": diffs, "package_hrir": pkg, "pure": gen_pure_helpers()}
    (HERE / "parity.json.gz").write_bytes(gzip.compress(json.dumps(out).encode(), mtime=0))
    kinds = {}
    for c in CASES:
        for cl in c["calls"]:
            kinds[cl["fn"]] = kinds.get(cl["fn"], 0) + 1
    print(f"{len(CASES)} cases, {sum(len(c['calls']) for c in CASES)} calls, "
          f"{sum(len(c['log']) for c in CASES)} logged commands, {len(diffs)} diff cases")
    for k in sorted(kinds):
        print(f"  {k}: {kinds[k]}")


if __name__ == "__main__":
    try:
        main()
    finally:
        shutil.rmtree(HOME, ignore_errors=True)
        shutil.rmtree(SYS, ignore_errors=True)
