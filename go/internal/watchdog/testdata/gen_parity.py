"""Writes parity.json.gz for go/internal/watchdog.

Drives the real Python mixins (core_watchdog.WatchdogMixin._loopback_watchdog
and every core_redirect.RedirectMixin method) on a fake CoreEngine. Every
collaborator — loopback manager, device_state, pw_utils, sonar_to_pipewire,
stream_mix, external_output, service_control, bt_reconnect, the audio-action
queue, threading.Timer, time.monotonic, asyncio.sleep — is replaced by a fake
that records the call and answers from a scripted per-tick (or per-op) queue,
falling back to DEFAULTS (mirrored in parity_test.go). The real idle_detect
is used on both sides. Nothing touches PipeWire, systemd or the user's config
(HOME is a temp dir).

Run from the repo root:  python3 go/internal/watchdog/testdata/gen_parity.py
"""
import asyncio
import copy
import gzip
import json
import logging
import os
import random
import sys
import tempfile
import threading
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[4]
HERE = Path(__file__).resolve().parent
_tmp = tempfile.mkdtemp(prefix="asm-watchdog-parity-")
os.environ["HOME"] = _tmp
os.environ["XDG_CONFIG_HOME"] = os.path.join(_tmp, ".config")
os.environ["XDG_RUNTIME_DIR"] = os.path.join(_tmp, "run")
os.chdir(ROOT)
sys.path.insert(0, "src")

from arctis_sound_manager import (bt_reconnect, core_redirect, core_watchdog,  # noqa: E402
                                  external_output, idle_detect, pw_utils,
                                  service_control, stream_mix)
from arctis_sound_manager import sonar_to_pipewire as stp  # noqa: E402

logging.disable(logging.CRITICAL)
rng = random.Random(20261207)

DEFAULTS = {
    "bt_tick": None, "socket_sig": "sigA", "restart_dead": [], "is_running": True,
    "process_volume_restore": None, "pw_dump_or_none": "quiet", "audio_health_tick": None,
    "ensure_loopback_link": [True, None], "pw_node_exists": True,
    "ensure_sonar_eq_configs": False, "restart_filter_chain": None,
    "ensure_filter_chain_healthy": None, "recreate": None, "recreate_all": None,
    "mark_link_permission_fallback": True, "restart_service": None,
    "spatial_channels": ["game", "media"], "ensure_spatial_eq_links": {},
    "ensure_physical_output_links": {}, "ensure_max_channels_pass": None,
    "apply_output_balance": None, "discover_physical_nodes": ["", "", ""],
    "ensure_micro_capture_link": True, "read_streamer_mode": False,
    "ensure_stream_mix_links": True, "apply_stream_mix": True,
    "reapply_routing_overrides": None, "release_physical_output_links": 0,
    "run_audio_action": "run",
}


def node(i, name, state=None, cls=None):
    props = {"node.name": name}
    if cls:
        props["media.class"] = cls
    info = {"props": props}
    if state:
        info["state"] = state
    return {"id": i, "type": "PipeWire:Interface:Node", "info": info}


def link(i, out, inn):
    return {"id": i, "type": "PipeWire:Interface:Link",
            "info": {"props": {"link.output.node": out, "link.input.node": inn}}}


def marker(label):
    return {"id": -1, "type": "PipeWire:Interface:Marker", "label": label}


BASE = [node(10, "Arctis_Game"), node(11, "Arctis_Chat"), node(12, "Arctis_Media"),
        node(13, "effect_input.sonar-game-eq")]
MIX = "effect_input.sonar-stream-mix"
DUMPS = {
    "quiet": [marker("quiet")] + BASE,
    "empty": [marker("empty")],
    "active": [marker("active")] + BASE + [
        node(20, "paplay", "running", "Stream/Output/Audio"), link(30, 20, 10)],
    "paused": [marker("paused")] + BASE + [
        node(20, "paplay", "idle", "Stream/Output/Audio"), link(30, 20, 11)],
    "mix50": [marker("mix50")] + BASE + [node(50, MIX)],
    "mix51": [marker("mix51")] + BASE + [node(51, MIX),
                                         node(21, "x", "running", "Stream/Output/Audio"),
                                         link(31, 21, 12)],
    "mixdup": [marker("mixdup")] + BASE + [node(50, MIX), node(52, MIX)],
    "mixnull": [marker("mixnull")] + BASE + [{"id": None, "type": "PipeWire:Interface:Node",
                                              "info": {"props": {"node.name": MIX}}}],
}


def label(d):
    if d is None:
        return None
    for o in d:
        if o.get("type") == "PipeWire:Interface:Marker":
            return o["label"]
    return "?"


def norm(v):
    if isinstance(v, (set, frozenset)):
        return sorted(v)
    if isinstance(v, tuple):
        return [norm(x) for x in v]
    if isinstance(v, list):
        return [norm(x) for x in v]
    return v


class World:
    def __init__(self):
        self.calls = []
        self.ret = {}
        self.world = {}
        self.now = 0.0
        self.timers = []

    def rec(self, fn, args=None):
        self.calls.append({"fn": fn, "args": norm(args) if args is not None else []})

    def pop(self, name):
        q = self.ret.get(name)
        v = q.pop(0) if q else copy.deepcopy(DEFAULTS[name])
        if isinstance(v, dict) and len(v) == 1 and "raise" in v:
            raise RuntimeError(v["raise"])
        return v


W = World()


def skipset(s):
    return sorted(s) if s is not None else None


# ── fakes ───────────────────────────────────────────────────────────────────

class FakeLM:
    def specs(self):
        W.rec("specs")
        return {s["channel"]: SimpleNamespace(**s) for s in W.world["specs"]}

    def recreate_all(self, specs):
        W.rec("recreate_all", [[s.channel for s in specs]])
        W.pop("recreate_all")

    def restart_dead(self, skip_channels=None):
        W.rec("restart_dead", [skipset(skip_channels)])
        return list(W.pop("restart_dead"))

    def is_running(self, ch):
        W.rec("is_running", [ch])
        return bool(W.pop("is_running"))

    def recreate(self, spec):
        W.rec("recreate", [spec.channel])
        W.pop("recreate")


class RecDict(dict):
    def __setitem__(self, k, v):
        W.rec("mark_volume_restore", [k])
        super().__setitem__(k, v)


class FakePA:
    def redirect_audio(self, t):
        W.rec("redirect_audio", [t])

    def get_default_device(self):
        W.rec("get_default_device")
        d = W.world.get("default")
        return None if d is None else SimpleNamespace(name=d["name"], proplist=dict(d["proplist"]))

    def sink_list_wrapper(self):
        W.rec("sink_list_wrapper")
        return [SimpleNamespace(name=s["name"], proplist=dict(s["proplist"]))
                for s in W.world.get("sinks", [])]


class Eng(core_watchdog.WatchdogMixin, core_redirect.RedirectMixin):
    _VOLUME_RESTORE_TICKS = 3

    def __init__(self):
        self.logger = logging.getLogger("parity")
        self._stopping = False
        self._device_lock = threading.Lock()
        self.loopback_manager = FakeLM()
        self._volume_restore_pending = RecDict()
        self._offline_redirect_timer = None
        self.pa_audio_manager = FakePA()

    @property
    def _device_session_id(self):
        return W.world["session_id"]

    @property
    def general_settings(self):
        return SimpleNamespace(**W.world["settings"])

    @property
    def usb_device(self):
        return SimpleNamespace(idProduct=W.world["product"]) if W.world["usb"] else None

    @property
    def device_config(self):
        if not W.world["config"]:
            return None
        return SimpleNamespace(vendor_id=W.world["vendor"], generic=W.world["generic"])

    def _queue_volume_restore(self, chs):
        W.rec("queue_volume_restore", [list(chs)])

    def _process_volume_restore(self):
        W.rec("process_volume_restore")
        W.pop("process_volume_restore")

    async def _audio_health_tick(self, ok):
        W.rec("audio_health_tick", [ok])
        W.pop("audio_health_tick")

    def apply_output_balance(self):
        W.rec("apply_output_balance")
        W.pop("apply_output_balance")

    def _discover_physical_nodes(self, vendor, product, attempts=8, delay=0.5):
        W.rec("discover_physical_nodes", [vendor, product, attempts, delay])
        return tuple(W.pop("discover_physical_nodes"))

    def is_device_online(self):
        W.rec("is_device_online")
        return W.world["online"]


def _ds_get(key, fn):
    def f():
        W.rec(fn)
        return W.world[key]
    return f


def _ds_set(physical_out_game, physical_out_chat, physical_in, spatial_engine, device_name,
            channel_label=""):
    W.rec("set_current_device", [physical_out_game, physical_out_chat, physical_in,
                                 spatial_engine, device_name, channel_label])
    W.world.update(phys_game=physical_out_game, phys_chat=physical_out_chat,
                   phys_in=physical_in, spatial=spatial_engine, devname=device_name)


core_watchdog.device_state = SimpleNamespace(
    is_device_set=_ds_get("device_set", "is_device_set"),
    get_physical_out_game=_ds_get("phys_game", "get_physical_out_game"),
    get_physical_out_chat=_ds_get("phys_chat", "get_physical_out_chat"),
    get_physical_in=_ds_get("phys_in", "get_physical_in"),
    get_spatial_engine=_ds_get("spatial", "get_spatial_engine"),
    get_device_name=_ds_get("devname", "get_device_name"),
    set_current_device=_ds_set,
)


def _mono():
    W.rec("monotonic")
    return W.now


core_watchdog.time = SimpleNamespace(monotonic=_mono)
core_redirect.time = SimpleNamespace(monotonic=_mono)


def _sig():
    W.rec("socket_sig")
    return W.pop("socket_sig")


core_watchdog.current_pipewire_socket_signature = _sig


def _read_settings():
    W.rec("read_streamer_mode")
    return SimpleNamespace(streamer_mode=W.pop("read_streamer_mode"))


core_watchdog.GeneralSettings = SimpleNamespace(read_from_file=_read_settings)


class FakeBT:
    def tick(self, saved, node_exists, now=None):
        W.rec("bt_tick", [now])
        W.pop("bt_tick")


bt_reconnect.BluetoothReconnector = FakeBT
stp._load_channel_outputs = lambda: {}


def _simple(name, *, ret=True):
    def f(*a, **k):
        W.rec(name)
        v = W.pop(name)
        return v if ret else None
    return f


def _ell(pb, target, data=None, outcome=None):
    W.rec("ensure_loopback_link", [pb, target, label(data)])
    linked, out = W.pop("ensure_loopback_link")
    if out and outcome is not None:
        outcome.update(out)
    return linked


def _dump():
    W.rec("pw_dump_or_none")
    lb = W.pop("pw_dump_or_none")
    return None if lb is None else copy.deepcopy(DUMPS[lb])


def _node_exists(name, data=None):
    W.rec("pw_node_exists", [name])
    return W.pop("pw_node_exists")


pw_utils.ensure_loopback_link = _ell
pw_utils.pw_dump_or_none = _dump
pw_utils.pw_node_exists = _node_exists
pw_utils.reapply_routing_overrides = _simple("reapply_routing_overrides")

stp.ensure_filter_chain_healthy = _simple("ensure_filter_chain_healthy")
stp.ensure_sonar_eq_configs = _simple("ensure_sonar_eq_configs")
stp._restart_filter_chain = _simple("restart_filter_chain")


def _spatial_channels():
    W.rec("spatial_channels")
    return tuple(W.pop("spatial_channels"))


def _esel(channels=None, data=None, skip_targets=None):
    W.rec("ensure_spatial_eq_links",
          [list(channels) if channels is not None else None, label(data), skipset(skip_targets)])
    return dict(W.pop("ensure_spatial_eq_links"))


def _epol(data=None, skip_targets=None):
    W.rec("ensure_physical_output_links", [label(data), skipset(skip_targets)])
    return dict(W.pop("ensure_physical_output_links"))


def _data_fn(name):
    def f(data=None):
        W.rec(name, [label(data)])
        return W.pop(name)
    return f


def _mark(ch):
    W.rec("mark_link_permission_fallback", [ch])
    return W.pop("mark_link_permission_fallback")


stp.spatial_channels = _spatial_channels
stp.ensure_spatial_eq_links = _esel
stp.ensure_physical_output_links = _epol
stp.ensure_micro_capture_link = _data_fn("ensure_micro_capture_link")
stp.ensure_stream_mix_links = _data_fn("ensure_stream_mix_links")
stp.release_physical_output_links = _data_fn("release_physical_output_links")
stp.mark_link_permission_fallback = _mark
stream_mix.apply_stream_mix = _simple("apply_stream_mix")
external_output.ensure_max_channels_pass = _data_fn("ensure_max_channels_pass")


def _sc_restart(*services, timeout=None, capture=False, force=False):
    W.rec("restart_service", [services[0], timeout])
    W.pop("restart_service")
    return True


service_control.restart = _sc_restart


class FakeQueue:
    def run(self, fn, *args, timeout=10.0, **kw):
        W.rec("run_audio_action", [timeout])
        if W.pop("run_audio_action") == "timeout":
            raise core_redirect.AudioActionTimeout("x")
        return fn(*args, **kw)


core_redirect.get_queue = lambda: FakeQueue()


class FakeTimer:
    def __init__(self, delay, fn):
        self.delay, self.fn, self.cancelled, self.fired = delay, fn, False, False
        self.daemon = False

    def start(self):
        W.rec("timer_start", [self.delay])
        W.timers.append(self)

    def cancel(self):
        W.rec("timer_cancel")
        self.cancelled = True


core_redirect.threading = SimpleNamespace(Timer=FakeTimer)


# ── watchdog driver ─────────────────────────────────────────────────────────

def run_watchdog(scn):
    W.calls, W.ret, W.timers = [], {}, []
    W.world = copy.deepcopy(scn["init"])
    W.now = 0.0
    eng = Eng()
    ticks = scn["ticks"]
    state = {"i": 0}

    async def fake_sleep(d):
        t = eng._idle_tracker
        W.rec("sleep", [d, t.state, t.disarmed, t.idle_after_s])
        i = state["i"]
        if i >= len(ticks):
            eng._stopping = True
            return
        state["i"] = i + 1
        tk = ticks[i]
        W.now = tk["now"]
        for k, v in tk.get("set", {}).items():
            if k == "settings":
                W.world["settings"].update(v)
            else:
                W.world[k] = copy.deepcopy(v)
        W.ret = copy.deepcopy(tk.get("ret", {}))

    class Loop:
        async def run_in_executor(self, ex, fn, *args):
            return fn(*args)

    core_watchdog.asyncio = SimpleNamespace(sleep=fake_sleep, get_running_loop=lambda: Loop(),
                                            CancelledError=asyncio.CancelledError)
    asyncio.run(eng._loopback_watchdog())
    return W.calls


CHANNELS = [
    {"channel": "game", "playback_name": "Arctis_Game_sink_out", "target": "effect_input.sonar-game-eq"},
    {"channel": "chat", "playback_name": "Arctis_Chat_sink_out", "target": "effect_input.sonar-chat-eq"},
    {"channel": "media", "playback_name": "Arctis_Media_sink_out", "target": "effect_input.sonar-media-eq"},
    {"channel": "aux", "playback_name": "Arctis_Aux_sink_out", "target": ""},
]
IDLE_MIN = [0, 0, 1, 1, 1, 2, None, "1", "x", 1.5, True, " 1 ", [], ""]


def maybe_raise(p, v):
    return {"raise": "boom"} if rng.random() < p else v


def gen_watchdog(n):
    specs = [c for c in CHANNELS if rng.random() < 0.8] or [CHANNELS[0]]
    chans = [s["channel"] for s in specs]
    p = {k: rng.choice([0.0, 0.05, 0.3, 0.7, 1.0]) for k in
         ("link_fail", "denied", "absent", "regen", "restart", "hop", "dump_none", "raise",
          "active", "streamer", "notrun", "phys_in")}
    p["raise"] = min(p["raise"], 0.05)
    mode = rng.random()
    if mode < 0.15:  # sustained unlinkable with absent targets → regen / heal
        p.update(link_fail=1.0, denied=0.0, absent=rng.choice([0.8, 1.0]), raise_=0.0,
                 dump_none=0.0, notrun=0.0, restart=0.0, regen=rng.choice([0.0, 0.5]))
    elif mode < 0.3:  # sustained permission refusals → media-class degrade
        p.update(link_fail=1.0, denied=1.0, dump_none=0.0, notrun=0.0, restart=0.0)
    elif mode < 0.4:  # sustained hop failures → hop escalation
        p.update(hop=1.0, dump_none=0.0, raise_=0.0)
    if p.pop("raise_", None) is not None:
        p["raise"] = 0.0
    init = {
        "device_set": True, "session_id": 1, "phys_game": "alsa_output.game",
        "phys_chat": rng.choice(["alsa_output.chat", "alsa_output.game", ""]),
        "phys_in": rng.choice(["", "alsa_input.mic"]), "spatial": "hesuvi", "devname": "Arctis",
        "usb": rng.random() < 0.9, "config": rng.random() < 0.9,
        "vendor": rng.choice([0x1038, 0x1038, None]), "product": 0x12c2, "generic": False,
        "online": True, "specs": specs,
        "settings": {"headset_idle_off_minutes": rng.choice(IDLE_MIN),
                     "output_balance_enabled": rng.choice([True, False, None, 0, 1])},
    }
    if rng.random() < 0.15:
        del init["settings"]["headset_idle_off_minutes"]
    ticks = []
    now = rng.choice([0.0, 1000.0])
    sig = "sigA"
    for _ in range(n):
        now += rng.choice([5.0] * 12 + [0.5, 7.25, 30.0, 61.0, 120.0, 400.0])
        tk = {"now": now, "set": {}, "ret": {}}
        r = tk["ret"]
        if rng.random() < 0.05:
            tk["set"]["device_set"] = rng.random() < 0.5
        if rng.random() < 0.03:
            tk["set"]["session_id"] = rng.randint(1, 4)
        if rng.random() < 0.04:
            tk["set"]["settings"] = {"headset_idle_off_minutes": rng.choice(IDLE_MIN)}
        if rng.random() < 0.05:
            tk["set"]["phys_in"] = ""
        if rng.random() < 0.04:
            sig = rng.choice(["sigA", "sigB", "sigC"])
        r["socket_sig"] = [maybe_raise(p["raise"], sig)]
        r["bt_tick"] = [maybe_raise(p["raise"], None)]
        r["recreate_all"] = [maybe_raise(0.2, None)]
        if rng.random() < p["restart"]:
            r["restart_dead"] = [[c for c in chans if rng.random() < 0.5]]
        r["is_running"] = [rng.random() >= p["notrun"] for _ in chans]
        r["process_volume_restore"] = [maybe_raise(p["raise"], None)]
        r["audio_health_tick"] = [maybe_raise(p["raise"], None)]
        dumps = []
        for _ in range(4):
            if rng.random() < p["dump_none"] * 0.3:
                dumps.append(None)
            elif rng.random() < p["streamer"]:
                dumps.append(rng.choice(["mix50", "mix50", "mix51", "mixdup", "mixnull"]))
            elif rng.random() < p["active"]:
                dumps.append("active")
            else:
                dumps.append(rng.choice(["quiet", "quiet", "paused", "empty"]))
        r["pw_dump_or_none"] = dumps
        ell = []
        for _ in chans:
            if rng.random() < p["link_fail"]:
                if rng.random() < p["denied"]:
                    ell.append([False, {"created": 0, "total": 4,
                                        "denied": rng.choice([0, 2, 4])}])
                else:
                    ell.append([False, rng.choice([None, {"created": 0, "total": 2, "denied": 0}])])
            else:
                ell.append([True, None])
            ell[-1] = maybe_raise(p["raise"], ell[-1])
        r["ensure_loopback_link"] = ell
        r["pw_node_exists"] = [maybe_raise(p["raise"], rng.random() >= p["absent"])
                               for _ in chans]
        r["ensure_sonar_eq_configs"] = [maybe_raise(p["raise"], rng.random() < p["regen"])
                                        for _ in range(3)]
        r["restart_filter_chain"] = [maybe_raise(p["raise"], None)]
        r["ensure_filter_chain_healthy"] = [maybe_raise(p["raise"], None) for _ in range(3)]
        r["recreate"] = [maybe_raise(0.1, None) for _ in chans]
        r["mark_link_permission_fallback"] = [maybe_raise(p["raise"], rng.random() < 0.6)]
        r["restart_service"] = [maybe_raise(0.2, None)]
        r["spatial_channels"] = [rng.choice([["game", "media"], ["game", "media", "aux"], []])
                                 for _ in range(2)]

        def hopdict():
            if rng.random() < 0.2:
                return {}
            return {k: rng.random() >= p["hop"] for k in rng.sample(["game", "media", "chat"], 2)}
        r["ensure_spatial_eq_links"] = [maybe_raise(p["raise"], hopdict()) for _ in range(3)]
        r["ensure_physical_output_links"] = [maybe_raise(p["raise"], hopdict()) for _ in range(3)]
        r["ensure_micro_capture_link"] = [maybe_raise(p["raise"], rng.random() >= p["hop"])
                                          for _ in range(2)]
        r["ensure_stream_mix_links"] = [maybe_raise(p["raise"], rng.random() >= p["hop"])
                                        for _ in range(2)]
        r["ensure_max_channels_pass"] = [maybe_raise(p["raise"], None)]
        r["apply_output_balance"] = [maybe_raise(p["raise"], None)]
        r["discover_physical_nodes"] = [maybe_raise(p["raise"], [
            "g", "c", "alsa_input.mic" if rng.random() < p["phys_in"] else ""])]
        r["read_streamer_mode"] = [maybe_raise(p["raise"], rng.random() < p["streamer"])]
        r["apply_stream_mix"] = [maybe_raise(p["raise"], rng.random() < 0.7)]
        r["reapply_routing_overrides"] = [maybe_raise(p["raise"], None)]
        r["release_physical_output_links"] = [maybe_raise(p["raise"], rng.randint(0, 3))]
        ticks.append(tk)
    return {"init": init, "ticks": ticks}


# ── redirect driver ─────────────────────────────────────────────────────────

SINKS = [
    {"name": "alsa_output.usb-SteelSeries", "proplist": {"device.vendor.id": "0x1038", "device.priority": "1100"}},
    {"name": "alsa_output.pci-hdmi", "proplist": {"device.vendor.id": "0x8086", "device.priority": "900"}},
    {"name": "alsa_output.pci-analog", "proplist": {"device.vendor.id": "8086", "device.priority": " 950 "}},
    {"name": "bluez_output.earbuds", "proplist": {"device.priority": "1000", "node.nick": "Buds"}},
    {"name": "Arctis_Media", "proplist": {"device.priority": "2000"}},
    {"name": "effect_input.sonar-game-eq", "proplist": {}},
    {"name": "alsa_output.weird", "proplist": {"device.vendor.id": "zz", "device.priority": "1_000"}},
    {"name": "tv_sink", "proplist": {"device.priority": "", "node.nick": "TV"}},
    {"name": "alsa_output.usb-1038", "proplist": {"device.vendor.id": " 1038 ", "device.priority": "1"}},
    {"name": "zz_tie", "proplist": {"device.priority": "900"}},
    {"name": "", "proplist": {"device.priority": "5000"}},
]
BAD_SINK = {"name": "bad_prio", "proplist": {"device.priority": "9.5"}}
DEFAULT_DEVS = [None, SINKS[0], SINKS[1], SINKS[3], SINKS[4], SINKS[7],
                {"name": "Arctis_Game", "proplist": {}},
                {"name": "alsa_output.bad", "proplist": {"device.vendor.id": "0xZZ"}},
                {"name": "alsa_output.empty", "proplist": {"device.vendor.id": ""}},
                {"name": "effect_input.virtual-surround-7.1-hesuvi", "proplist": {}},
                {"name": "x", "proplist": {"node.nick": "Speakers"}}]
OPS = ["redirect_to_media_sink", "schedule", "cancel", "fire", "redirect_audio_on_disconnect",
       "follow_disconnect_target", "fallback", "reconcile", "wake", "wake", "tracker_new",
       "tracker_none", "feed", "feed", "feed", "feed"]


def rand_redirect_world():
    sinks = [s for s in SINKS if rng.random() < 0.5]
    if rng.random() < 0.05:
        sinks.append(BAD_SINK)
    rng.shuffle(sinks)
    return {
        "online": rng.random() < 0.5, "usb": rng.random() < 0.85, "config": rng.random() < 0.85,
        "vendor": 0x1038, "product": 1, "generic": rng.random() < 0.15,
        "default": copy.deepcopy(rng.choice(DEFAULT_DEVS)), "sinks": sinks, "stopping": rng.random() < 0.1,
        "settings": {
            "redirect_audio_on_connect": rng.choice([True, False, None, 1, ""]),
            "redirect_audio_on_connect_channel": rng.choice(
                [0, 1, 2, 3, -1, -3, -4, True, False, None, 1.0, "1"]),
            "redirect_audio_on_disconnect": rng.choice([True, True, False, 1, None]),
            "redirect_audio_on_disconnect_device": rng.choice(
                [None, "", "alsa_output.pci-hdmi", "Speakers", "Buds"]),
            "headset_idle_off_minutes": rng.choice([0, 1, None, "x", 2.5]),
        },
    }


def gen_redirect(n):
    init = rand_redirect_world()
    ops = []
    t = 0.0
    for _ in range(n):
        op = {"op": rng.choice(OPS), "set": {}, "ret": {}}
        t += rng.choice([1.0, 30.0, 61.0, 700.0])
        op["now"] = t
        op["active"] = rng.random() < 0.4
        if rng.random() < 0.3:
            op["set"] = {k: v for k, v in rand_redirect_world().items()
                         if rng.random() < 0.4 and k != "settings"}
        if rng.random() < 0.2:
            op["set"]["settings"] = rand_redirect_world()["settings"]
        op["ret"]["run_audio_action"] = [rng.choice(["run", "run", "timeout"])]
        op["ret"]["ensure_spatial_eq_links"] = [maybe_raise(0.1, {"game": True})]
        op["ret"]["ensure_physical_output_links"] = [maybe_raise(0.1, {})]
        ops.append(op)
    return {"init": init, "ops": ops}


def run_redirect(scn):
    W.calls, W.ret, W.timers = [], {}, []
    W.world = copy.deepcopy(scn["init"])
    eng = Eng()
    out = []
    for op in scn["ops"]:
        W.calls = []
        W.now = op["now"]
        for k, v in op["set"].items():
            W.world[k] = copy.deepcopy(v)
        W.ret = copy.deepcopy(op["ret"])
        eng._stopping = W.world["stopping"]
        name = op["op"]
        ret = None
        try:
            if name == "redirect_to_media_sink":
                eng.redirect_to_media_sink()
            elif name == "schedule":
                eng._schedule_offline_redirect()
            elif name == "cancel":
                eng._cancel_offline_redirect()
            elif name == "fire":
                live = [x for x in W.timers if not x.cancelled and not x.fired]
                if live:
                    live[-1].fired = True
                    try:
                        live[-1].fn()
                    except Exception:  # noqa: BLE001 — escapes the timer thread
                        pass
            elif name == "redirect_audio_on_disconnect":
                eng.redirect_audio_on_disconnect()
            elif name == "follow_disconnect_target":
                eng.follow_disconnect_target()
            elif name == "fallback":
                ret = eng._fallback_disconnect_sink()
            elif name == "reconcile":
                eng.reconcile_audio_routing_for_power_state()
            elif name == "wake":
                eng._wake_from_idle_cut()
            elif name == "tracker_new":
                eng._idle_tracker = idle_detect.IdleTracker()
            elif name == "tracker_none":
                eng._idle_tracker = None
            elif name == "feed":
                tr = getattr(eng, "_idle_tracker", None)
                if tr is not None:
                    ret = tr.feed(op["now"], op["active"])
        except Exception:  # noqa: BLE001
            ret = "raise"
        tr = getattr(eng, "_idle_tracker", None)
        out.append({"ret": ret, "calls": W.calls,
                    "redirected_to": getattr(eng, "_disconnect_redirected_to", None),
                    "timer": eng._offline_redirect_timer is not None,
                    "tracker": None if tr is None else [tr.state, tr.disarmed]})
    return out


def main():
    result = {"defaults": DEFAULTS, "dumps": DUMPS, "watchdog": [], "redirect": []}
    cov = Counter()
    for i in range(400):
        scn = gen_watchdog(rng.randint(5, 70))
        calls = run_watchdog(scn)
        for c in calls:
            cov[c["fn"]] += 1
            if c["fn"] == "restart_dead" and c["args"][0] is not None:
                cov["restart_dead(skip)"] += 1
            if c["fn"] == "ensure_spatial_eq_links" and c["args"][2] is not None:
                cov["spatial(skip)"] += 1
        result["watchdog"].append({"scn": scn, "calls": calls})
    for i in range(800):
        scn = gen_redirect(rng.randint(3, 25))
        ops = run_redirect(scn)
        for o in ops:
            for c in o["calls"]:
                cov["r:" + c["fn"]] += 1
            if o["ret"] == "raise":
                cov["r:raise"] += 1
        result["redirect"].append({"scn": scn, "ops": ops})
    (HERE / "parity.json.gz").write_bytes(gzip.compress(
        json.dumps(result, separators=(",", ":")).encode(), mtime=0))
    for k, v in sorted(cov.items()):
        print(f"{k:40s} {v}")


if __name__ == "__main__":
    main()
