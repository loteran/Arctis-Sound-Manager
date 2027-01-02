"""The explorer: run actions on the bench, settle, judge G1 and G6.

Everything that changes the bench goes through ASM's public surfaces where one
exists (``asm-cli``, the daemon's D-Bus API, ``systemctl --user`` -> the bench
shim) and through the bench's own tools otherwise (apps, device unplug).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from ..observe.findings import Finding
from . import audio, g6, plan as planmod
from .g1 import Graph, Violation, check_g1, check_g7_files, resolve_device
from .model import SINK_OF, Model, read_model

BUS = "name.giacomofurlan.ArctisManager.Next"
BASE = "/name/giacomofurlan/ArctisManager/Next"
APP_PROPS = {
    # kind: (application.name, binary, media.role, extra env, expected channel)
    "game": ("Bench Game", "bench-game", "Game", {"SteamGameId": "480", "SteamAppId": "480"}, "game"),
    "browser": ("Firefox", "firefox", "Music", {}, "media"),
    "voice": ("Discord", "discord", "Communication", {}, "chat"),
    "music": ("Spotify", "spotify", "Music", {}, "media"),
}
RECHECK_DELAY = 7.0       # a persistent violation survives one watchdog period (5 s) + margin

_EQ_MODE_SNIPPET = r"""
import subprocess, sys, time
from pathlib import Path
mode = sys.argv[1]
from arctis_sound_manager import service_control as sc
from arctis_sound_manager.audio_reconfig import audio_reconfiguration
from arctis_sound_manager.sonar_to_pipewire import ensure_sonar_eq_configs
state = Path.home() / '.config' / 'arctis_manager' / '.eq_mode'
if mode == 'sonar':
    ensure_sonar_eq_configs()
state.write_text(mode)
with audio_reconfiguration():
    ok = sc.restart('filter-chain')
    time.sleep(1.5)
    subprocess.run(['busctl', '--user', 'call', %(bus)r, %(cfg)r, %(bus)r + '.Config',
                    'RecreateLoopbacksGameMedia'], timeout=60)
    time.sleep(5)
print('filter-chain restart ok' if ok else 'filter-chain restart FAILED')
""" % {"bus": BUS, "cfg": f"{BASE}/Config"}

_PRESETS_SNIPPET = r"""
import json, sys
from arctis_sound_manager.gui.sonar_page import _list_presets
print(json.dumps(sorted(_list_presets(sys.argv[1]))))
"""


def restart_argv(unit: str, init: str | None = None) -> list[str]:
    """The restart command of the init the bench impersonates (``--init``)."""
    import os
    init = init or os.environ.get("ORACLE_INIT", "systemd")
    if init == "dinit":
        return ["dinitctl", "restart", "pipewire-filter-chain" if unit == "filter-chain" else unit]
    if init == "openrc":
        return ["rc-service", unit, "restart"]
    return ["systemctl", "--user", "restart", unit]


@dataclass
class ExploreResult:
    seed: int | None
    actions: list[dict]
    log: list[dict] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def short(a: dict) -> str:
    return planmod.describe(a)


class Explorer:
    def __init__(self, bench, env: dict, activity: Callable[[], float], ignore_pids: set,
                 units_mod, *, seed: int | None, quiet_s: float = 4.0, settle_max: float = 30.0,
                 say: Callable[[str], None] = print, gui: bool = False,
                 asm_units: tuple[str, ...] = ()):
        self.b = bench
        self.env = env
        self.activity = activity
        self.ignore_pids = ignore_pids
        self.units = units_mod
        self.seed = seed
        self.quiet_s = quiet_s
        self.settle_max = settle_max
        self.say = say
        self.apps: dict[str, subprocess.Popen] = {}
        self.app_kind: dict[str, str] = {}
        self.baseline: dict[str, float] = {}
        self.vol_base: dict[str, float] = {}
        self.processing_dirty = False        # a preset was applied: EQ no longer flat
        self.asm_units = asm_units
        self.agg: dict[tuple, Finding] = {}
        self.result = ExploreResult(seed, [])
        self.py = str(bench.repo / ".venv/bin/python")
        self.config_dir = bench.home / ".config" / "arctis_manager"
        self.history: list[dict] = []
        # SetSetting generic_output_device only writes the file (the daemon moves the
        # channels at its next start): once the violation is recorded, restart the
        # daemon as a user would, so the rest of the run is not masked by it.
        self.pending_heal = False
        self.frozen: list[int] = []

    # ---- small helpers -------------------------------------------------------

    def run(self, argv: list[str], timeout: float = 60.0, env_extra: dict | None = None,
            limit: int | None = 240) -> str:
        env = dict(self.env)
        env.update(env_extra or {})
        env["ORACLE_ROLE"] = "bench"
        try:
            r = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=timeout,
                               stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            return f"TIMEOUT after {timeout:.0f}s: {' '.join(argv)[:80]}"
        out = (r.stdout + r.stderr).strip().replace("\n", " | ")
        return out[:limit] + ("" if r.returncode == 0 else f" [rc={r.returncode}]")

    def busctl(self, path: str, iface: str, method: str, *args: str, timeout: float = 60.0) -> str:
        return self.run(["busctl", "--user", "call", BUS, f"{BASE}/{path}", f"{BUS}.{iface}",
                         method, *args], timeout=timeout)

    def set_setting(self, key: str, value) -> str:
        return self.busctl("Settings", "Settings", "SetSetting", "ss", key, json.dumps(value))

    def dump(self) -> list[dict]:
        try:
            return audio.pw_dump(self.env)
        except (subprocess.TimeoutExpired, ValueError, OSError):
            return []

    def asm_cli(self, *args: str, timeout: float = 60.0) -> str:
        return self.run([str(self.b.bin / "asm-cli"), *args], timeout=timeout,
                        env_extra={"QT_QPA_PLATFORM": "offscreen"})

    # ---- actions -------------------------------------------------------------

    def execute(self, a: dict) -> str:
        p = a["params"]
        k = a["kind"]
        if k == "volume":
            return self.asm_cli("volume", p["channel"], str(p["pct"]))
        if k == "mute":
            return self.asm_cli("volume", p["channel"], "mute" if p["on"] else "unmute")
        if k == "aux":
            return self.set_setting("aux_enabled", bool(p["on"]))
        if k == "streamer":
            return self.set_setting("streamer_mode", bool(p["on"]))
        if k == "eq_mode":
            return self.run([self.py, "-c", _EQ_MODE_SNIPPET, p["mode"]], timeout=120.0)
        if k == "spatial":
            return self.do_spatial(p["channel"], p["mode"])
        if k == "preset":
            return self.do_preset(p["channel"], float(p["pick"]))
        if k == "channel_output":
            return self.do_channel_output(p["channel"], p["device"])
        if k == "generic_output":
            self.pending_heal = True
            return self.set_setting("generic_output_device", p["device"])
        if k == "app_start":
            return self.app_start(p["id"], p["app"])
        if k == "app_stop":
            return self.app_stop(p["id"])
        if k == "route":
            name = APP_PROPS[self.app_kind.get(p["id"], "browser")][0]
            return self.asm_cli("route", name, p["channel"])
        if k == "restart":
            return self.run(restart_argv(p["unit"]), timeout=40.0)
        if k == "repair":
            return self.asm_cli("repair", timeout=120.0)
        if k == "device_unplug":
            return self.device_unplug(p["device"])
        if k == "device_replug":
            return self.device_replug(p["device"])
        if k == "fault_unlink":            # --self-test only
            return self.fault_unlink(p["channel"])
        return f"unknown action kind {k!r}"

    def do_spatial(self, channel: str, mode: str) -> str:
        suffix = "" if channel == "game" else f"_{channel}"
        path = self.config_dir / f"sonar_spatial_audio{suffix}.json"
        try:
            state = json.loads(path.read_text())
        except (OSError, ValueError):
            state = {}
        state.setdefault("mode", "headphones")
        state["enabled"] = mode != "off"
        state["auto"] = mode == "auto"
        path.write_text(json.dumps(state, indent=2))
        return "spatial file written; " + self.busctl("Config", "Config", "ApplySpatialAudio")

    def do_preset(self, channel: str, pick: float) -> str:
        listing = self.run([self.py, "-c", _PRESETS_SNIPPET, channel], timeout=60.0,
                           env_extra={"QT_QPA_PLATFORM": "offscreen"}, limit=None)
        try:
            names, _ = json.JSONDecoder().raw_decode(listing[listing.index("["):])
        except ValueError:
            return f"no preset list: {listing[:120]}"
        if not names:
            return "no presets for this channel"
        name = names[min(len(names) - 1, int(pick * len(names)))]
        out = self.asm_cli("preset", channel, name, timeout=90.0)
        if "rc=" not in out:
            self.processing_dirty = True
        return f"{name!r}: {out}"

    def do_channel_output(self, channel: str, device: str) -> str:
        path = self.config_dir / "channel_output_devices.json"
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            data = {}
        if device:
            data[channel] = device
        else:
            data.pop(channel, None)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        tmp.replace(path)
        return "saved; " + self.busctl("Config", "Config", "ApplyChannelOutputs")

    def app_start(self, app_id: str, kind: str) -> str:
        name, binary, role, extra, expected = APP_PROPS[kind]
        props = {"application.name": name, "application.process.binary": binary,
                 "media.role": role, "node.name": f"bench_{app_id}"}
        prop = "{ " + " ".join(f'{k} = "{v}"' for k, v in props.items()) + " }"
        env = dict(self.env)
        env.update(extra)
        env["ORACLE_ROLE"] = "app"
        log = open(self.b.logs / f"app-{app_id}.log", "ab")
        from ..bench.scenario import playback_argv
        proc = subprocess.Popen(
            playback_argv(prop),
            stdin=open("/dev/zero", "rb"), stdout=log, stderr=subprocess.STDOUT,
            env=env, start_new_session=True)
        self.apps[app_id] = proc
        self.app_kind[app_id] = kind
        self.ignore_pids.add(proc.pid)
        return f"{kind} app {name!r} started (pid {proc.pid})"

    def app_stop(self, app_id: str) -> str:
        proc = self.apps.pop(app_id, None)
        if proc is None:
            return "not running"
        audio._kill(proc)
        self.ignore_pids.discard(proc.pid)
        return "stopped"

    def node_id(self, name: str) -> int | None:
        g = Graph(self.dump())
        ids = g.ids_named(name)
        return ids[0] if ids else None

    def device_unplug(self, device: str) -> str:
        nid = self.node_id(device)
        if nid is None:
            return f"{device} is not in the graph"
        return "destroyed: " + self.run(["pw-cli", "destroy", str(nid)], timeout=15.0)

    def device_replug(self, device: str) -> str:
        if self.node_id(device) is not None:
            return f"{device} already present"
        desc = {"bench_headset": "Bench Headset", "bench_hdmi": "Bench HDMI"}[device]
        mon = " monitor.channel-volumes=true" if device == "bench_headset" else ""
        spec = (f'{{ factory.name=support.null-audio-sink node.name={device} '
                f'node.description="{desc}" media.class=Audio/Sink audio.position=[FL FR]'
                f'{mon} object.linger=true }}')
        return "created: " + self.run(["pw-cli", "create-node", "adapter", spec], timeout=15.0)

    def fault_unlink(self, channel: str) -> str:
        """Self-test fault: freeze ASM (SIGSTOP, so nothing repairs and the loopbacks
        stay alive), then cut the channel's links."""
        import signal
        for u in ("arctis-manager", "arctis-video-router", "arctis-stream-guard",
                  "app-ArctisManager"):
            pid = self.units.pid_of(u, self.b.sdir)
            if pid:
                try:
                    os.kill(pid, signal.SIGSTOP)
                    self.frozen.append(pid)
                except OSError:
                    pass
        sink_out = SINK_OF[channel] + "_sink_out"
        g = Graph(self.dump())
        cut = 0
        for l in g.links:
            if g.nodes.get(l["out"], {}).get("name") == sink_out:
                cut += 1
                self.run(["pw-cli", "destroy", str(l["id"])], timeout=10.0)
        return f"ASM frozen; {cut} link(s) of {sink_out} destroyed"

    # ---- settling and judging ---------------------------------------------

    def settle(self, since: float, quiet: float | None = None, maxs: float | None = None) -> tuple[bool, float]:
        quiet = self.quiet_s if quiet is None else quiet
        maxs = self.settle_max if maxs is None else maxs
        t0 = time.time()
        while time.time() - t0 < maxs:
            time.sleep(0.5)
            if time.time() - max(self.activity(), since) >= quiet:
                return True, time.time() - t0
        return False, time.time() - t0

    def snapshot_apps(self, dump: list[dict]) -> dict:
        g = Graph(dump)
        out = {}
        for app_id, kind in self.app_kind.items():
            if app_id not in self.apps:
                continue
            ids = g.ids_named(f"bench_{app_id}")
            sink = None
            for l in g.links:
                if l["out"] in ids and l["in"] in g.nodes:
                    sink = g.nodes[l["in"]]["name"]
            out[app_id] = {"kind": kind, "sink": sink, "expected": SINK_OF[APP_PROPS[kind][4]]}
        return out

    def g6_pass(self, dump: list[dict], model: Model, record: dict | None) -> tuple[list[Violation], dict]:
        g = Graph(dump)
        viol: list[Violation] = []
        measures: dict = {}
        wide = model.processing_changed() or self.processing_dirty
        for ch in model.enabled_channels():
            sink = SINK_OF[ch]
            sids = g.ids_named(sink)
            dev = resolve_device(model, ch, g)
            if not sids or not dev or not any(g.nodes[i]["cls"] == "Audio/Sink"
                                              for i in g.ids_named(dev)):
                measures[ch] = {"skipped": "sink or device absent"}
                continue
            vol, muted = g6.node_volume(g.nodes[sids[0]]["params"])
            if record is not None and ch not in self.vol_base:
                self.vol_base[ch] = vol
            res = audio.play_and_record(self.env, sink, f"{dev}.monitor", self.ignore_pids)
            m = g6.analyse(res["samples"]) if res["samples"] is not None else \
                {"rms_db": -240.0, "peak_db": -240.0, "active_s": 0.0}
            m.update(volume=round(vol, 4), muted=muted, device=dev,
                     landed_on=res["landed_on"], error=res["error"])
            measures[ch] = m
            if res["landed_on"] and res["landed_on"] != sink:
                m["note"] = f"tone stream was moved to {res['landed_on']}"
                continue          # not what we meant to measure (an R-rule matter)
            if record is not None:
                self.baseline.setdefault(ch, m["rms_db"])
            viol += g6.judge_tone(
                ch, dev, m, baseline_rms=self.baseline.get(ch), vol_now=vol,
                vol_base=self.vol_base.get(ch, 1.0), muted=muted, wide=wide)
        return viol, measures

    def check(self, label: int, baseline: bool = False) -> dict:
        dump = self.dump()
        model = read_model(self.config_dir)
        g1 = check_g1(dump, model) + check_g7_files(self.b.config / "pipewire/filter-chain.conf.d")
        g6v, measures = self.g6_pass(dump, model, {} if baseline else None)
        entry = {"g1_first": [v.detail for v in g1], "g6_first": [v.detail for v in g6v],
                 "measures": measures, "apps": self.snapshot_apps(dump)}
        if g1 or g6v:
            time.sleep(RECHECK_DELAY)
            self.settle(time.time() - 1.0, quiet=2.0, maxs=12.0)
            dump = self.dump()
            model = read_model(self.config_dir)
            g1b = check_g1(dump, model) + check_g7_files(self.b.config / "pipewire/filter-chain.conf.d")
            keys1 = {(v.kind, v.key) for v in g1}
            g1 = [v for v in g1b if (v.kind, v.key) in keys1]
            if g6v:
                g6b, measures = self.g6_pass(dump, model, None)
                keys6 = {(v.kind, v.key) for v in g6v}
                g6v = [v for v in g6b if (v.kind, v.key) in keys6]
                entry["measures"] = measures
            entry["rechecked"] = True
        entry["g1"] = [f"{v.kind}:{v.key}: {v.detail}" for v in g1]
        entry["g6"] = [f"{v.kind}:{v.key}: {v.detail}" for v in g6v]
        for v in g1 + g6v:
            self.record(v, label)
        return entry

    def record(self, v: Violation, label: int) -> None:
        key = (v.rule, v.kind, v.key)
        f = self.agg.get(key)
        if f is None:
            upto = self.result.actions[: label + 1] if label >= 0 else []
            f = Finding(v.rule, "graph" if v.rule in ("G1", "G7") else v.key, v.kind, v.key, 0, 0.0, [])
            f.reproducer = {
                "seed": self.seed, "action_index": label,
                "preceding": [short(x) for x in upto[-8:]],
                "actions": upto,
                "replay": "oracle/run.sh --replay <this json> (actions up to the index above)"}
            self.agg[key] = f
        f.count += 1
        if len(f.examples) < 2:
            f.examples.append(f"after #{label}: {v.detail}")

    def asm_alive(self) -> dict:
        return {u: self.units.pid_of(u, self.b.sdir) is not None for u in self.asm_units}

    def check_alive(self, before: dict, label: int) -> None:
        now = self.asm_alive()
        for u, was in before.items():
            if was and not now.get(u):
                code = self.units.exit_code(u)
                self.record(Violation("Y3", "process died", u,
                                      f"{u} is no longer running after the action (exit {code})"),
                            label)
                before[u] = False

    # ---- main loop --------------------------------------------------------------

    def explore(self, actions: list[dict], self_test: bool = False) -> ExploreResult:
        self.result.actions = actions
        alive = self.asm_alive()
        self.say("explorer: baseline check (no action)")
        base = self.check(-1, baseline=True)
        self.result.log.append({"idx": -1, "kind": "baseline", "params": {}, **base})
        for a in actions:
            t0 = time.time()
            self.say(f"explorer: action {short(a)}")
            if self_test:
                alive = {u: False for u in alive}     # ASM is frozen on purpose
            try:
                res = self.execute(a)
            except Exception as exc:  # noqa: BLE001 - an action failing is data, not a crash
                res = f"EXCEPTION {exc!r}"
            self.history.append(a)
            settled, took = self.settle(t0)
            entry = {"idx": a["idx"], "kind": a["kind"], "params": a["params"], "ts": t0,
                     "result": res, "settled": settled, "settle_s": round(took, 1)}
            entry.update(self.check(a["idx"]))
            if self.pending_heal:
                self.pending_heal = False
                if entry["g1"] or entry["g6"]:
                    entry["healed_by"] = " ".join(restart_argv("arctis-manager")) + ": " + \
                        self.run(restart_argv("arctis-manager"), timeout=40.0)
                    self.settle(time.time(), quiet=max(self.quiet_s, 8.0), maxs=60.0)
            self.check_alive(alive, a["idx"])
            self.result.log.append(entry)
            n = len(entry["g1"]) + len(entry["g6"])
            self.say(f"explorer:   -> {res[:100]} | settled={settled} {took:.0f}s"
                     + (f" | {n} violation(s)" if n else ""))
        self.result.findings = sorted(self.agg.values(),
                                      key=lambda f: (f.rule, f.kind, f.key))
        return self.result

    def cleanup(self) -> None:
        import signal
        for pid in self.frozen:
            try:
                os.kill(pid, signal.SIGCONT)
            except OSError:
                pass
        for app_id in list(self.apps):
            self.app_stop(app_id)
