"""Write parity.json: what the Python tooling layer returns, and the exact
commands it runs, for many inputs. The Go test replays every case against
the Go port with the same fake command state and compares.

Pure functions are fed live data (live_pwdump.json.gz / live_pactl.json.gz,
captured read-only by capture_live.py) and synthetic variations. Functions
that run commands run against fakes: subprocess.run (and thus _pw_run),
shutil.which, time, the container probe and pulsectl.Pulse are all patched.
Every pulsectl call is logged as the `pactl` argv the Go port issues for it.

Run from the repo root:  python3 go/internal/pw/testdata/gen_parity.py
"""
import contextlib
import logging
import gzip
import json
import os
import pathlib
import random
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[4]
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

import pulsectl  # noqa: E402
from arctis_sound_manager import (audio_reconfig, container, external_output,  # noqa: E402
                                  pactl, pw_quirks, pw_utils, dbus_service)
from arctis_sound_manager.i18n import I18n  # noqa: E402

logging.disable(logging.CRITICAL)
rng = random.Random(20261207)

LIVE_DUMP_TEXT = gzip.decompress((HERE / "live_pwdump.json.gz").read_bytes()).decode()
LIVE_PACTL = json.loads(gzip.decompress((HERE / "live_pactl.json.gz").read_bytes()))
LIVE_DUMP = json.loads(LIVE_DUMP_TEXT)

# ── JSON normalisation of results ───────────────────────────────────────────


def norm(v):
    if isinstance(v, float) and (v != v or v in (float("inf"), float("-inf"))):
        return repr(v)
    if isinstance(v, (set, frozenset)):
        return sorted(norm(x) for x in v)
    if isinstance(v, (list, tuple)):
        return [norm(x) for x in v]
    if isinstance(v, dict):
        return {str(k): norm(x) for k, x in v.items()}
    if isinstance(v, SimpleNamespace) and hasattr(v, "name"):
        return v.name
    return v


# ── pulsectl-like objects from pactl JSON ───────────────────────────────────

class Vol:
    def __init__(self, values):
        self.values = list(values)

    @property
    def value_flat(self):
        return (sum(self.values) / float(len(self.values))) if self.values else 0

    @value_flat.setter
    def value_flat(self, v):
        self.values = [v] * len(self.values)


def _vol(j):
    return Vol([c["value"] / 65536 for c in (j.get("volume") or {}).values()])


def to_sinks(lst, cards):
    out = []
    for j in lst:
        props = j.get("properties") or {}
        card = j.get("card")
        if card is None:
            card = next((c["index"] for c in cards
                         if props.get("device.id") and
                         (c.get("properties") or {}).get("object.id") == props.get("device.id")),
                        4294967295)
        cm = j.get("channel_map") or ""
        out.append(SimpleNamespace(
            _kind="sink", index=j["index"], name=j["name"], description=j.get("description", ""),
            proplist=dict(props), channel_count=len(cm.split(",")) if cm else 0,
            volume=_vol(j), card=card))
    return out


def to_inputs(lst):
    return [SimpleNamespace(_kind="sink-input", index=j["index"], sink=j.get("sink", -1),
                            proplist=dict(j.get("properties") or {}), volume=_vol(j))
            for j in lst]


def to_cards(lst):
    out = []
    for j in lst:
        profs = [SimpleNamespace(name=k, available=int(bool(v.get("available"))))
                 for k, v in (j.get("profiles") or {}).items()]
        ports = []
        for k, v in (j.get("ports") or {}).items():
            d = "output" if ("output" in k or k.startswith("[Out]")) else "input"
            av = {"available": "yes", "not available": "no"}.get(v.get("availability"), "unknown")
            ports.append(SimpleNamespace(
                name=k, direction=pulsectl.pulsectl.EnumValue("direction", d),
                available=pulsectl.pulsectl.EnumValue("available", av),
                profile_list=[SimpleNamespace(name=p) for p in v.get("profiles", [])]))
        active = next((p for p in profs if p.name == j.get("active_profile")), None)
        out.append(SimpleNamespace(index=j["index"], name=j["name"],
                                   proplist=dict(j.get("properties") or {}),
                                   profile_list=profs, profile_active=active, port_list=ports))
    return out


# ── The fake world ──────────────────────────────────────────────────────────

class World:
    """Fake command state for one case, mirrored by the Go test's fakeRunner."""

    def __init__(self, env, tmp):
        self.env = env
        self.tmp = tmp
        self.log = []
        self.responses = [dict(r) for r in env.get("responses", [])]
        self.dump_text = dump_text(env.get("dump"))
        self.pstate = PACTL_STATES.get(env.get("pactl")) if env.get("pactl") else None
        self.pulse_fail = dict(env.get("pulse_fail", {}))
        self.mono = env.get("clock", 1000.0)
        self.wall = 1.8e9

    # subprocess.run replacement
    def run(self, argv, **kw):
        argv = [os.path.basename(argv[0]), *[str(a) for a in argv[1:]]]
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
                out = self.dump_text
        if boom:
            raise subprocess.TimeoutExpired(argv, kw.get("timeout"))
        if kw.get("check") and rc != 0:
            raise subprocess.CalledProcessError(rc, argv, out, err)
        if not kw.get("text"):
            out, err = out.encode(), err.encode()
        return subprocess.CompletedProcess(argv, rc, out, err)

    def which(self, name, *a, **k):
        return None if name in self.env.get("missing", []) else "/usr/bin/" + name

    # pulsectl
    def pactl_read(self, kind):
        argv = ["pactl", "--format=json", "list", kind] if kind != "info" else ["pactl", "--format=json", "info"]
        self.log.append({"argv": argv})
        if self.pulse_fail.get(kind, 0) > 0:
            self.pulse_fail[kind] -= 1
            raise pulsectl.PulseOperationFailed(kind)
        return self.pstate[kind]

    def pactl_write(self, argv, fail=False):
        self.log.append({"argv": argv})
        if fail:
            raise pulsectl.PulseOperationFailed(argv[1])


class FakePulse:
    world: World = None

    def __init__(self, *a, **k):
        self.w = FakePulse.world

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def disconnect(self):
        pass

    def _cards_raw(self):
        return self.w.pstate.get("cards", [])

    def sink_list(self):
        return to_sinks(self.w.pactl_read("sinks"), self.w.pstate.get("cards", []))

    def source_list(self):
        return to_sinks(self.w.pactl_read("sources"), self.w.pstate.get("cards", []))

    def sink_input_list(self):
        return to_inputs(self.w.pactl_read("sink-inputs"))

    def card_list(self):
        return to_cards(self.w.pactl_read("cards"))

    def server_info(self):
        info = self.w.pactl_read("info")
        return SimpleNamespace(default_sink_name=info.get("default_sink_name"),
                               default_source_name=info.get("default_source_name"))

    def sink_input_move(self, idx, sink):
        self.w.pactl_write(["pactl", "move-sink-input", str(idx), str(sink)],
                           idx in self.w.env.get("move_fail", []))

    def default_set(self, obj):
        self.w.pactl_write(["pactl", "set-default-sink", obj.name],
                           "default" in self.w.env.get("write_fail", []))

    def source_default_set(self, name):
        self.w.pactl_write(["pactl", "set-default-source", name],
                           "default" in self.w.env.get("write_fail", []))

    def volume_set_all_chans(self, obj, vol):
        obj.volume.value_flat = vol
        raw = [str(min(99957, int(round(v * 65536)))) for v in obj.volume.values]
        cmd = "set-sink-input-volume" if obj._kind == "sink-input" else "set-sink-volume"
        self.w.pactl_write(["pactl", cmd, str(obj.index), *raw],
                           obj.index in self.w.env.get("volume_fail", []))

    def card_profile_set(self, card, profile):
        self.w.pactl_write(["pactl", "set-card-profile", str(card.index), profile],
                           "card" in self.w.env.get("write_fail", []))


class Inline:
    def run(self, fn, *a, timeout=None, **k):
        return fn(*a, **k)


@contextlib.contextmanager
def world(env):
    with tempfile.TemporaryDirectory() as tmp:
        w = World(env, tmp)
        cfg = Path(tmp) / "cfg"
        cfg.mkdir()
        for rel, text in env.get("files", {}).items():
            p = cfg / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        saved = []

        def patch(obj, name, value):
            saved.append((obj, name, getattr(obj, name)))
            setattr(obj, name, value)

        patch(subprocess, "run", w.run)
        patch(shutil, "which", w.which)
        patch(time, "monotonic", lambda: w.mono)
        patch(time, "time", lambda: w.wall)

        def sleep(s):
            w.mono += s
            w.wall += s
        patch(time, "sleep", sleep)
        prefix = env.get("host_exec") or []
        patch(container, "running_in_container", lambda: bool(prefix))
        patch(container, "host_exec", lambda: list(prefix))
        FakePulse.world = w
        patch(pulsectl, "Pulse", FakePulse)
        patch(pactl, "get_queue", lambda: Inline())
        patch(pw_utils, "OVERRIDES_FILE", cfg / "routing_overrides.json")
        patch(external_output, "_cfg_dir", lambda: cfg)
        patch(pw_quirks, "_WP_CONF_DIR", cfg / "wp")
        patch(pw_quirks, "_restart_wireplumber", lambda: w.log.append({"argv": ["RESTART", "wireplumber"]}))
        patch(audio_reconfig, "_marker_path", lambda: cfg / "marker")
        pw_utils._ABS_EXE_CACHE.clear()
        pw_utils._host_link_works = False
        pw_utils._host_link_logged.clear()
        pw_utils._perm_repair_attempted.clear()
        pw_utils._perm_repair_attempted_props.clear()
        pw_utils._POSITIONAL_FALLBACK_SEEN.clear()
        external_output._reset_state.clear()
        external_output._profile_attempts.clear()
        external_output._last_profile_check = 0.0
        external_output._setting_cache.update(key=None, value="")
        old_env = os.environ.get("PIPEWIRE_CONFIG_NAME")
        if env.get("pwconf"):
            os.environ["PIPEWIRE_CONFIG_NAME"] = env["pwconf"]
        else:
            os.environ.pop("PIPEWIRE_CONFIG_NAME", None)
        try:
            yield w
        finally:
            for obj, name, value in reversed(saved):
                setattr(obj, name, value)
            if old_env is None:
                os.environ.pop("PIPEWIRE_CONFIG_NAME", None)
            else:
                os.environ["PIPEWIRE_CONFIG_NAME"] = old_env


def manager(w):
    m = object.__new__(pactl.PulseAudioManager)
    m.logger = pactl.logging.getLogger("PulseAudioManager")
    m.pulse = FakePulse()
    return m


# ── Python side of each call ────────────────────────────────────────────────

DUMPS: dict[str, str] = {}
PACTL_STATES: dict[str, dict] = {"live": LIVE_PACTL}


def dump_text(name):
    if name is None:
        return "[]"
    if name == "live":
        return LIVE_DUMP_TEXT
    return DUMPS[name]


def dump_data(name):
    return json.loads(dump_text(name)) if name is not None else None


def sinks_of(name, kind="sinks"):
    st = PACTL_STATES[name]
    return to_sinks(st[kind], st.get("cards", []))


def call(w, fn, a):
    data = lambda: dump_data(a["data"]) if a.get("data") is not None else None  # noqa: E731
    if fn == "advance":
        w.mono += a["s"]
        w.wall += a["s"]
        return None
    if fn == "set_dump":
        w.dump_text = dump_text(a["dump"])
        return None
    if fn == "ensure_loopback_link":
        out = {}
        ok = pw_utils.ensure_loopback_link(a["playback"], a["target"], data=data(), outcome=out)
        return [ok, out or None]
    if fn == "ensure_capture_link":
        return pw_utils.ensure_capture_link(a["source"], a["capture"], data=data())
    if fn == "retarget_output":
        return pw_utils.retarget_output(a["target"], data=data())
    if fn == "relink_loopback_playback":
        return pw_utils.relink_loopback_playback(a["playback"], a["target"], data=data())
    if fn == "move_native_stream":
        return pw_utils.move_native_stream(a["id"], a["target"], data=data())
    if fn == "loopback_link_target":
        return pw_utils.loopback_link_target(a["playback"], data=data())
    if fn == "node_input_channel_count":
        return pw_utils.node_input_channel_count(a["name"], data=data())
    if fn == "sink_has_multichannel_stream":
        return pw_utils.sink_has_multichannel_stream(a["name"], data=data())
    if fn == "pw_node_exists":
        return pw_utils.pw_node_exists(a["name"], data=data())
    if fn == "get_native_streams":
        return pw_utils.get_native_streams(data=data())
    if fn == "playing_channels":
        return pw_utils.playing_channels(data=data())
    if fn == "node_candidates":
        return pw_utils.node_candidates(dump_data(a["data"]))
    if fn == "passthrough_state":
        return external_output.passthrough_state(dump_data(a["data"]), a["name"])
    if fn == "node_ports":
        return list(pw_utils._node_ports(dump_data(a["data"]), a["id"], a["dir"]).items())
    if fn == "resolve_channel_pairs":
        return pw_utils._resolve_channel_pairs(dict(a["out"]), dict(a["in"]))
    if fn == "pw_dump_or_none":
        d = pw_utils.pw_dump_or_none()
        return None if d is None else [len(d), [o.get("id") for o in d if isinstance(o, dict)]]
    if fn == "quiesce_filter_chain":
        return pw_utils.quiesce_filter_chain()
    if fn == "unlink_last_hop_into":
        return pw_utils.unlink_last_hop_into(set(a["names"]), data=data())
    if fn == "destroy_links_from":
        return external_output.destroy_links_from(dump_data(a["data"]), a["name"])
    if fn == "reset_stuck_sinks":
        return external_output.reset_stuck_sinks(dump_data(a["data"]), a["names"])
    if fn == "set_filter_controls":
        return pw_utils.set_filter_controls(a["node"], dict(a["controls"]))
    if fn == "set_filter_gain":
        return pw_utils.set_filter_gain(a["node"], a["control"], a["value"])
    if fn == "grant_link_permissions":
        return pw_utils.grant_link_permissions(a["out"], a["in"])
    if fn == "grant_props_permissions":
        return pw_utils.grant_props_permissions(a["node"], data())
    if fn == "apply_force_quantum":
        return pw_utils.apply_force_quantum(a["q"])
    if fn == "get_xrun_counts":
        return pw_utils.get_xrun_counts(tuple(a["frags"]))
    if fn == "pw_link":
        try:
            r = pw_utils._pw_link(a["out"], a["in"], delete=a["delete"])
        except Exception:  # noqa: BLE001
            return ["exception"]
        return [r.returncode, (r.stderr or b"").decode()]
    # pulse
    if fn == "reapply_routing_overrides":
        return pw_utils.reapply_routing_overrides(a.get("timeout", 6.0))
    if fn == "snapshot_channel_streams":
        return pw_utils.snapshot_channel_streams()
    if fn == "restore_channel_streams":
        return pw_utils.restore_channel_streams(a["snapshot"], a.get("timeout", 6.0))
    if fn == "reclaim_misrouted_streams":
        return pw_utils.reclaim_misrouted_streams()
    if fn == "reconfig_snapshot":
        return audio_reconfig.snapshot_channel_streams()
    if fn == "reconfig_restore":
        return audio_reconfig.restore_channel_streams(a["placed"], a.get("timeout", 8.0))
    if fn == "redirect_audio":
        return manager(w).redirect_audio(a["sink"])
    if fn == "get_default_device":
        s = manager(w).get_default_device()
        return s.name if s is not None else None
    if fn == "get_physical_source":
        s = manager(w).get_physical_source(a["vendor"], a.get("pids"))
        return s.name if s is not None else None
    if fn == "has_source":
        return manager(w).has_source(a["name"])
    if fn == "set_default_source":
        return manager(w).set_default_source(a["name"])
    if fn == "set_sink_volume_by_node":
        return manager(w).set_sink_volume_by_node(a["name"], a["pct"])
    if fn == "set_mix":
        m = manager(w)
        m._chatmix_channels = lambda: a["channels"]
        try:
            return m.set_mix(a["media"], a["chat"])
        except Exception:  # noqa: BLE001 — set_mix lets a pulse failure through
            return "exception"
    if fn == "mix_stream_levels":
        try:
            return pactl.mix_stream_levels(FakePulse())
        except Exception:  # noqa: BLE001
            return "exception"
    if fn == "get_arctis_sinks_classified":
        g, c = manager(w).get_arctis_sinks_classified(a["vendor"], a.get("pids"))
        return [g.name if g else None, c.name if c else None]
    if fn == "get_arctis_sinks":
        return [s.name for s in manager(w).get_arctis_sinks(a["mode"], a["vendor"], a.get("pids"))]
    if fn == "passthrough_sink_name":
        try:
            return external_output.passthrough_sink_name(FakePulse().sink_list())
        except Exception:  # noqa: BLE001
            return "exception"
    if fn == "widen_card_profiles":
        try:
            return external_output.widen_card_profiles(FakePulse(), a["dests"], data())
        except Exception as exc:  # noqa: BLE001
            return ["error", type(exc).__name__]
    if fn == "ensure_max_channels":
        external_output.max_channels_enabled = lambda: a["enabled"]
        external_output._follow_sink_rename = lambda names: w.log.append({"argv": ["FOLLOW", *names]})
        return external_output.ensure_max_channels(a["dests"], data(), force=a.get("force", False))
    if fn == "sources_options":
        tr = lambda section, key: f"T[{key}]" + (" {device}" if key.endswith("generic") else "")  # noqa: E731
        saved = I18n.translate
        I18n.translate = staticmethod(tr)
        try:
            dev = SimpleNamespace(
                core_engine=SimpleNamespace(
                    generic_devices=lambda: ({"input": a["generic_input"]} if a["generic"] else None),
                    device_config=(object() if a["device"] else None),
                    pa_audio_manager=SimpleNamespace(pulse=FakePulse())))
            return dbus_service.ArctisManagerDbusSettingsService._get_pulse_audio_sources_options(dev)
        finally:
            I18n.translate = saved
    if fn == "apply_alsa_headroom_quirk":
        return pw_quirks.apply_alsa_headroom_quirk(SimpleNamespace(alsa_headroom=a["headroom"], name="dev"))
    if fn == "apply_no_suspend_quirk":
        return pw_quirks.apply_no_suspend_quirk()
    if fn == "read_conf":
        p = Path(w.tmp) / "cfg" / a["path"]
        return p.read_text() if p.exists() else None
    if fn == "reconfig_begin":
        return audio_reconfig.begin(a["d"])
    if fn == "reconfig_end":
        return audio_reconfig.end()
    if fn == "reconfig_in_progress":
        return audio_reconfig.in_progress(a.get("now"))
    if fn == "audio_reconfiguration":
        with audio_reconfig.audio_reconfiguration(a["d"], a["restore"]) as placed:
            pass
        return placed
    if fn == "save_passthrough":
        return external_output.save_output_passthrough(a["on"])
    if fn == "exempt":
        root, home = Path(w.tmp) / "root", Path(w.tmp) / "home"
        for rel, names in a["libs"].items():
            (root / rel).mkdir(parents=True, exist_ok=True)
            for n in names:
                (root / rel / n).write_text("")
        for base, confs in ((root, a["confs"]), (home, a["home_confs"])):
            for rel, text in confs.items():
                (base / rel).parent.mkdir(parents=True, exist_ok=True)
                (base / rel).write_text(text)
        conf = home / ".local" / "share" / "arctis-sound-manager" / "pipewire" / "client-asm.conf"
        if a.get("stale"):
            conf.parent.mkdir(parents=True, exist_ok=True)
            conf.write_text("stale")
        saved = (pw_utils._host_roots, pathlib.Path.home, pw_utils._ASM_CLIENT_CONF)
        pw_utils._host_roots = lambda: [str(root)]
        pathlib.Path.home = classmethod(lambda cls: home)
        pw_utils._ASM_CLIENT_CONF = conf
        if a["env"]:
            os.environ["PIPEWIRE_CONFIG_NAME"] = a["env"]
        try:
            ok = pw_utils.exempt_from_software_dsp_hiding()
        finally:
            pw_utils._host_roots, pathlib.Path.home, pw_utils._ASM_CLIENT_CONF = saved
        env = os.environ.get("PIPEWIRE_CONFIG_NAME", "").replace(w.tmp, "<TMP>")
        return [ok, env, conf.read_text() if conf.exists() else None]
    if fn == "write_conf":
        p = Path(w.tmp) / "cfg" / a["path"]
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(a["text"])
        return None
    raise KeyError(fn)


# ── Pure calls ──────────────────────────────────────────────────────────────

def pure(fn, a):
    if fn == "app_override_key":
        return pw_utils.app_override_key(a["name"], a["binary"])
    if fn == "sink_set":
        sinks = sinks_of(a["pactl"])
        unstable = pw_utils.unstable_nicks(sinks)
        return {
            "unstable": unstable,
            "identity": [pw_utils.sink_identity(s, unstable) for s in sinks],
            "label": [pw_utils.sink_label(s, unstable) for s in sinks],
            "external": [pw_utils.is_external_output_sink(s) for s in sinks],
            "external_h": [pw_utils.is_external_output_sink(s, allow_headset=True) for s in sinks],
            "candidates": pw_utils.sink_candidates(sinks),
            "opts_pulse": dbus_service.build_sink_options(sinks, "pulse_audio_devices"),
            "opts_ext": dbus_service.build_sink_options(sinks, "external_audio_devices"),
            "migrate": pw_utils.migrate_unstable_sink_ids(a["values"], sinks),
            "pick": [external_output.pick_external_sink(sinks, s) for s in a["settings"]],
            "classified": [[x.name if x else None for x in
                            pactl.PulseAudioManager.get_arctis_sinks_classified(
                                SimpleNamespace(sink_list_wrapper=lambda: sinks), v, p)]
                           for v, p in a["vp"]],
            "arctis": [[s.name for s in pactl.PulseAudioManager.get_arctis_sinks(
                SimpleNamespace(sink_list_wrapper=lambda: sinks), m, v, p)] for m, v, p in a["mvp"]],
            "micro": pactl.micro_source_options(sinks_of(a["pactl"], "sources")),
            "physical_source": [(lambda s: s.name if s else None)(
                (lambda src: next((s for s in src
                                   if _vm(s, v) and pactl._pid_matches(s.proplist.get('device.product.id', ''), p)
                                   and s.proplist.get('device.class', '') != 'monitor'), None))(
                    sinks_of(a["pactl"], "sources"))) for v, p in a["vp"]],
        }
    if fn == "profile_family":
        return pw_utils.profile_family(a["s"])
    if fn == "device_identity":
        return pw_utils.device_identity(a["s"])
    if fn == "resolve_device_name":
        return pw_utils.resolve_device_name(a["target"], [tuple(c) for c in a["cands"]])
    if fn == "is_asm_internal_stream":
        return pw_utils.is_asm_internal_stream(a["s"])
    if fn == "is_asm_sink":
        return pw_utils._is_asm_sink(a["s"])
    if fn == "profile_channels":
        return external_output.profile_channels(a["s"])
    if fn == "pick_wider_profile":
        return external_output.pick_wider_profile([tuple(p) for p in a["profiles"]], a["active"])
    if fn == "is_arctis_card":
        return external_output.is_arctis_card(SimpleNamespace(name=a["name"], proplist=a["props"]))
    if fn == "mix":
        return [pactl.mix_to_volume(a["pct"]), pactl.volume_to_mix(a["vol"])]
    if fn == "pid_matches":
        return pactl._pid_matches(a["attr"], a["pid"])
    if fn == "external_destinations":
        return _ext_dest(a)
    if fn == "stream_identity":
        return audio_reconfig._stream_identity(a["props"])
    if fn == "render_headroom":
        return pw_quirks._render_headroom_conf(a["h"])
    if fn == "render_no_suspend":
        return pw_quirks._render_no_suspend_conf()
    if fn == "parse_pw_dump_output":
        d = pw_utils._parse_pw_dump_output(a["text"])
        return None if d is None else [len(d), [o.get("id") for o in d if isinstance(o, dict)]]
    if fn == "filter_params":
        return " ".join(f'"{k}" {v}' for k, v in a["controls"])
    if fn == "channel_sort":
        return sorted(a["chans"], key=pw_utils._channel_sort_key)
    if fn == "wp_version":
        import re
        m = re.search(r"(\d+)\.(\d+)", a["s"])
        return [int(m.group(1)), int(m.group(2))] if m else None
    if fn == "wp_lib":
        import re
        m = re.search(r"libwireplumber-0\.(\d+)\.so\.0\.(\d+)\.", a["s"])
        return [0, int(m.group(1)), int(m.group(2)) % 100] if m else None
    if fn == "read_expiry":
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write(a["s"])
        try:
            return audio_reconfig._read_expiry(Path(f.name))
        finally:
            os.unlink(f.name)
    if fn == "parse_permissions":
        return {m.group(1): m.group(2) for line in a["s"].splitlines()
                if (m := pw_utils._PW_CLI_PERM_LINE.match(line))}
    if fn == "resolve_channel_pairs":
        return pw_utils._resolve_channel_pairs(dict(a["out"]), dict(a["in"]))
    if fn == "py_float_repr":
        return repr(float(a["f"]))
    raise KeyError(fn)


def _vm(s, vendor):
    try:
        return int(s.proplist.get('device.vendor.id', ''), 16) == vendor
    except ValueError:
        return False


def _ext_dest(a):
    import arctis_sound_manager.sonar_to_pipewire as stp
    saved = (stp._get_physical_out_game, stp._get_physical_out_chat,
             stp._get_configured_external_output, stp.channel_destination, stp.spatial_channels)
    try:
        stp._get_physical_out_game = lambda: a["game"]
        stp._get_physical_out_chat = lambda: a["chat"]
        stp._get_configured_external_output = lambda: a["configured"]
        stp.spatial_channels = lambda: list(range(len(a["dests"])))
        stp.channel_destination = lambda c, data=None: a["dests"][c]
        return external_output.external_destinations()
    finally:
        (stp._get_physical_out_game, stp._get_physical_out_chat,
         stp._get_configured_external_output, stp.channel_destination, stp.spatial_channels) = saved


# ── Synthetic graphs ────────────────────────────────────────────────────────

class G:
    def __init__(self, start=100):
        self.objs = []
        self.next = start

    def _id(self):
        self.next += rng.randint(1, 3)
        return self.next

    def node(self, name, mc="Audio/Sink", client=7, state="idle", extra=None, params=None):
        nid = self._id()
        props = {"node.name": name, "media.class": mc, "object.id": nid}
        if client is not None:
            props["client.id"] = client
        props.update(extra or {})
        info = {"state": state, "props": props}
        if params is not None:
            info["params"] = params
        self.objs.append({"id": nid, "type": "PipeWire:Interface:Node", "info": info})
        return nid

    def ports(self, node, direction, chans):
        out = {}
        for ch in chans:
            pid = self._id()
            props = {"node.id": node, "port.direction": direction, "port.name": f"{direction}_{ch}"}
            if ch is not None:
                props["audio.channel"] = ch
            self.objs.append({"id": pid, "type": "PipeWire:Interface:Port", "info": {"props": props}})
            out[ch] = pid
        return out

    def link(self, on, op, inn, ip, state="active"):
        lid = self._id()
        self.objs.append({"id": lid, "type": "PipeWire:Interface:Link", "info": {
            "output-node-id": on, "output-port-id": op, "input-node-id": inn, "input-port-id": ip,
            "state": state, "props": {"link.output.node": on, "link.output.port": op,
                                      "link.input.node": inn, "link.input.port": ip}}})
        return lid

    def shuffle(self):
        rng.shuffle(self.objs)
        return self

    def text(self):
        return json.dumps(self.objs, indent=rng.choice([None, 2]))


CHANSETS = [["FL", "FR"], ["FL", "FR", "FC", "LFE", "RL", "RR", "SL", "SR"],
            ["FL", "FR", "FC", "LFE", "SL", "SR"], ["FL", "FR", "FC", "LFE", "RL", "RR"],
            ["AUX0", "AUX1"], [f"AUX{i}" for i in (3, 10, 0, 2, 1, 11)], ["MONO"],
            ["FL", "FR", "UNK"], ["X1", "Y2", "FL"], ["RL", "RR", "FL", "FR"], ["FR", "FL"],
            [], ["AUXx", "AUX2", "ZZ", "LFE"]]


def link_graph(i):
    """A playback node, its target, a decoy, random existing/stray links."""
    g = G(start=rng.randint(30, 300))
    pb_name = rng.choice(["Arctis_Game_sink_out", "Arctis_Media_sink_out", "effect_output.sonar-output-eq"])
    tg_name = rng.choice(["effect_input.sonar-game-eq", "alsa_output.usb-X-00.pro-output-0",
                          "alsa_output.pci-0000_01_00.1.hdmi-stereo", "bluez_output.AA_BB.1"])
    pb = g.node(pb_name, mc="Stream/Output/Audio", client=rng.choice([5, 6, None]))
    tg = g.node(tg_name, client=rng.choice([5, 9, None]))
    other = g.node("alsa_output.other", client=9)
    if rng.random() < 0.12:
        g.node(rng.choice([pb_name, tg_name]), client=11)  # CHA-1 duplicate
    out = g.ports(pb, "out", rng.choice(CHANSETS))
    inp = g.ports(tg, "in", rng.choice(CHANSETS))
    oth = g.ports(other, "in", ["FL", "FR"])
    g.ports(tg, "out", ["FL", "FR"])  # monitor ports: wrong direction
    for ch, p in out.items():
        if ch in inp and rng.random() < 0.4:
            g.link(pb, p, tg, inp[ch])
        if rng.random() < 0.2:
            g.link(pb, p, other, oth["FL"])
    return g.shuffle()


def capture_graph(i):
    g = G(start=rng.randint(30, 300))
    src_name = "alsa_input.usb-SteelSeries-00.mono-fallback"
    src = g.node(src_name, mc=rng.choice(["Audio/Source", "Audio/Source", "Audio/Sink"]), client=None)
    cap = g.node("effect_input.sonar-micro-eq", mc="Stream/Input/Audio", client=5)
    other = g.node("alsa_input.webcam", mc="Audio/Source", client=None)
    rec = g.node("obs", mc="Stream/Input/Audio", client=12)
    so = g.ports(src, "out", rng.choice([["MONO"], ["FL", "FR"], ["AUX0"], ["FL", "FR", "FC"]]))
    ci = g.ports(cap, "in", rng.choice([["MONO"], ["FL", "FR"], ["AUX0", "AUX1"], ["FL"]]))
    oo = g.ports(other, "out", ["MONO"])
    ri = g.ports(rec, "in", ["MONO"])
    for ch, p in so.items():
        if ch in ci and rng.random() < 0.5:
            g.link(src, p, cap, ci[ch])
        g.link(src, p, rec, ri["MONO"])
    if rng.random() < 0.5 and ci:
        g.link(other, oo["MONO"], cap, list(ci.values())[0])
    if rng.random() < 0.1:
        g.node("effect_input.sonar-micro-eq", client=13)
    return g.shuffle()


def stream_graph(i):
    """Apps on channels for get_native_streams / playing_channels / passthrough."""
    g = G(start=rng.randint(30, 300))
    sinks = {}
    for name in ["Arctis_Game", "Arctis_Chat", "Arctis_Media", "Arctis_Aux",
                 "effect_input.sonar-output-eq", "alsa_output.pci-0000_01_00.1.hdmi-stereo",
                 "alsa_output.usb-SteelSeries_Arctis-00.analog-stereo", "bluez_output.AA.1"]:
        if rng.random() < 0.8:
            extra = {"device.vendor.id": "0x1038"} if "SteelSeries" in name else {}
            pc = None
            if "hdmi" in name or "bluez" in name:
                pc = {"PortConfig": [{"direction": rng.choice(["Input", "input", "Output"]),
                                      "mode": rng.choice(["passthrough", "dsp", "Passthrough"])}]}
            sinks[name] = g.node(name, extra=extra, params=pc)
    apps = [("firefox", {"application.name": "Firefox", "client.api": "pipewire-pulse"}),
            ("mpv", {"application.name": "mpv", "application.process.id": 4242}),
            ("stardew", {"application.process.binary": "StardewValley"}),
            ("noname", {}),
            ("Arctis_Game_sink_out", {}), ("effect_output.sonar-game-eq", {}),
            ("asm-clip-game", {}), ("alsa_loopback_stream.x", {}),
            ("haruna", {"application.name": "", "application.process.binary": "haruna"})]
    for nm, props in apps:
        if rng.random() < 0.75:
            fmt = {"Format": [{"channels": rng.choice([2, 2, 6, 8, 1])}]} if rng.random() < 0.7 else None
            sid = g.node(nm, mc="Stream/Output/Audio", client=20,
                         state=rng.choice(["running", "paused", "idle", "running"]),
                         extra=props, params=fmt)
            if sinks and rng.random() < 0.8:
                tgt = rng.choice(list(sinks.values()))
                g.link(sid, sid + 1000, tgt, tgt + 1000, state="active")
    return g.shuffle()


# ── Synthetic pactl states ──────────────────────────────────────────────────

def pactl_state(i):
    idx = iter(range(rng.randint(10, 60), 10_000, rng.randint(1, 4)))
    cards = []
    sinks = []
    for k, (name, nick, desc, vendor, product, ch) in enumerate([
            ("alsa_output.usb-SteelSeries_Arctis_Nova_Pro-00.pro-output-1", "Arctis Nova Pro", "Arctis Game", "0x1038", rng.choice(["0x12e0", "12e0", "0X12E0", ""]), 2),
            ("alsa_output.usb-SteelSeries_Arctis_Nova_Pro-00.pro-output-0", "Arctis Nova Pro", "Arctis Chat", "0x1038", "0x12e0", 1),
            ("alsa_output.pci-0000_01_00.1.hdmi-stereo", "HDMI", "HDMI Out", "0x10de", "", 2),
            ("alsa_output.usb-Generic-00.analog-stereo", "USB Audio", "USB Audio Analog", "0x0d8c", "", 2),
            ("alsa_output.usb-Generic-00.iec958-stereo", "USB Audio #1", "USB Audio S/PDIF", "0x0d8c", "", 2),
            ("bluez_output.AA_BB_CC.1", "", "", "", "", 2),
            ("Arctis_Game", "", "Arctis Game", "", "", 8),
            ("Arctis_Chat", "Arctis_Chat", "", "", "", 2),
            ("Arctis_Media", "", "", "", "", 2),
            ("effect_input.sonar-output-eq", "", "Output EQ", "", "", 2),
            ("alsa_output.pci-0000_00_1f.3.analog-stereo", "Built-in", "", "1038", "", 2)]):
        if rng.random() < 0.25:
            continue
        props = {"node.name": name}
        if nick and rng.random() < 0.85:
            props["node.nick"] = nick
        if desc and rng.random() < 0.7:
            props["node.description"] = desc
        if vendor:
            props["device.vendor.id"] = vendor
        if product:
            props["device.product.id"] = product
        dev = None
        if name.startswith(("alsa_", "bluez_")):
            dev = str(500 + k)
            props["device.id"] = dev
        vol = rng.choice([1.0, 0.5, 0.42, 0.0, 1.2, 0.7937005259840998])
        chs = ["front-left", "front-right", "front-center", "lfe", "rear-left", "rear-right",
               "side-left", "side-right"][:ch]
        sinks.append({"index": next(idx), "name": name, "description": rng.choice([desc, name, ""]),
                      "channel_map": ",".join(chs),
                      "volume": {c: {"value": int(vol * 65536 + rng.choice([0, 0, 1, -1]))} for c in chs},
                      "properties": props})
        if dev and rng.random() < 0.9:
            if "hdmi" in name:
                profs = {"off": True, "output:hdmi-stereo": True, "output:hdmi-surround": rng.random() < 0.7,
                         "output:hdmi-surround71": rng.random() < 0.6, "output:hdmi-stereo-extra1": True,
                         "output:hdmi-surround71-extra1": True, "pro-audio": True}
                active = rng.choice(["output:hdmi-stereo", "output:hdmi-surround", "output:hdmi-stereo-extra1", "off"])
            elif "Generic" in name:
                profs = {"output:analog-stereo+input:mono": True, "output:analog-surround-51+input:mono": True,
                         "output:analog-surround-71": rng.random() < 0.5, "output:iec958-stereo": True}
                active = rng.choice(list(profs))
            else:
                profs = {"output:analog-stereo": True, "output:analog-surround-71": True}
                active = "output:analog-stereo"
            cname = "alsa_card." + name.split(".", 1)[1].rsplit(".", 1)[0]
            if not any(c["name"] == cname for c in cards):
                cards.append({"index": next(idx), "name": cname,
                              "properties": {"object.id": dev, **({"device.vendor.id": vendor} if vendor else {})},
                              "profiles": {p: {"available": av} for p, av in profs.items()},
                              "active_profile": active, "ports": {}})
            else:
                props["device.id"] = next(c["properties"]["object.id"] for c in cards if c["name"] == cname)
    names = [s["name"] for s in sinks]
    inputs = []
    for app, binary, media in [("Firefox", "firefox", "Video"), ("Chromium", "vesktop", "WebRTC"),
                               ("Chromium", "pear-desktop", "music"), ("WEBRTC VoiceEngine", "discord", "voice"),
                               ("", "pw-loopback", "loop"), ("Game", "game.exe", "Sonar game"),
                               ("mpv", "", "x"), ("", "", ""), ("EQ", "pipewire", "EQ output"),
                               ("Spotify", "spotify", "Spotify"), ("Steam", "steam", "Virtual Surround mix")]:
        if rng.random() < 0.2 or not sinks:
            continue
        props = {}
        if app:
            props["application.name"] = app
        if binary:
            props["application.process.binary"] = binary
        props["media.name"] = media
        props["node.name"] = app or binary or "stream"
        on = rng.choice(sinks)
        vol = rng.choice([1.0, 0.5, 0.2, 0.0])
        inputs.append({"index": next(idx), "sink": on["index"] if rng.random() < 0.95 else 99999,
                       "volume": {"front-left": {"value": int(vol * 65536)},
                                  "front-right": {"value": int(vol * 65536)}},
                       "properties": props})
    for ch in ("Game", "Chat", "Media", "Aux"):
        for _ in range(rng.choice([0, 1, 1, 2])):
            v1 = rng.choice([65536, 52000, 41000, 30000, 0, 65535])
            v2 = rng.choice([v1, v1, 40000])
            inputs.append({"index": next(idx), "sink": rng.choice(sinks)["index"] if sinks else 0,
                           "volume": {"front-left": {"value": v1}, "front-right": {"value": v2}},
                           "properties": {"node.name": f"Arctis_{ch}_sink_out",
                                          "application.process.binary": "pw-loopback"}})
    rng.shuffle(inputs)
    sources = []
    for name, mc, dc, desc, vendor in [
            ("alsa_input.usb-SteelSeries_Arctis-00.mono-fallback", "Audio/Source", "sound", "Arctis Mic", "0x1038"),
            ("alsa_output.usb-SteelSeries_Arctis-00.analog-stereo.monitor", "Audio/Sink", "monitor", "Monitor", "0x1038"),
            ("effect_output.sonar-micro-eq", "Audio/Source", None, "Micro EQ", ""),
            ("bluez_input.AA:BB:CC", "Audio/Source", "sound", "", ""),
            ("virt", "Audio/Source/Virtual", None, "Virtual", ""),
            ("alsa_input.webcam", "Audio/Source", "sound", "Webcam", "0x046d"),
            ("alsa_input.webcam", "Audio/Source", "sound", "Webcam dup", "0x046d"),
            ("", "Audio/Source", "sound", "nameless", "")]:
        if rng.random() < 0.2:
            continue
        props = {"media.class": mc}
        if name:
            props["node.name"] = name
        if dc:
            props["device.class"] = dc
        if desc and rng.random() < 0.7:
            props["node.description"] = desc
        if vendor:
            props["device.vendor.id"] = vendor
            props["device.product.id"] = "0x12e0"
        sources.append({"index": next(idx), "name": name or "x", "description": rng.choice([desc, "BT Headset", ""]),
                        "channel_map": "mono", "volume": {"mono": {"value": 65536}}, "properties": props})
    default = rng.choice(names + ["", None, "alsa_output.gone"]) if names else None
    return {"sinks": sinks, "sink-inputs": inputs, "sources": sources, "cards": cards,
            "info": {"default_sink_name": default, "default_source_name": None}}


# ── Case building ───────────────────────────────────────────────────────────

CASES = []


def add_cmd(env, calls):
    env = dict(env)
    with world(env) as w:
        results = []
        for fn, a in calls:
            results.append(norm(call(w, fn, a)))
        CASES.append({"kind": "cmd", "env": env, "calls": [{"fn": f, "args": a} for f, a in calls],
                      "results": results, "log": w.log})


def add_pure(fn, a):
    CASES.append({"kind": "pure", "fn": fn, "args": a, "result": norm(pure(fn, a))})


def resp(prefix, rc=0, stdout="", stderr="", times=-1, error=False):
    return {"prefix": prefix, "rc": rc, "stdout": stdout, "stderr": stderr, "times": times, "error": error}


PERM_OK = "  default: rwxml\n  42: rwxml\n"
PERM_BAD = "  default: -----\n  42: r-x--\n"


def link_responses():
    r = []
    choice = rng.random()
    if choice < 0.35:
        return r
    if choice < 0.5:
        r.append(resp(["pw-link"], rc=1, stderr="failed to link ports: File exists\n", times=rng.choice([1, -1])))
    elif choice < 0.75:
        r.append(resp(["pw-link"], rc=1, stderr="failed to link ports: Operation not permitted\n",
                      times=rng.choice([1, 2, -1])))
        r.append(resp(["pw-cli", "--", "permissions"], rc=0,
                      stderr=rng.choice(["", "no global 12\n", "unknown resource 9 op:2\n", "Error: denied\n"]),
                      times=rng.choice([1, -1])))
        r.append(resp(["pw-cli", "--", "get-permissions"], stdout=rng.choice([PERM_OK, PERM_BAD, "", "garbage"])))
    elif choice < 0.9:
        r.append(resp(["pw-link"], rc=rng.choice([0, 1]), stderr="failed to link ports: No such file or directory\n",
                      times=rng.choice([1, 2, -1])))
    else:
        r.append(resp(["pw-link"], error=True, times=1))
    if rng.random() < 0.3:
        r.append(resp(["distrobox-host-exec"], rc=rng.choice([0, 1]),
                      stderr=rng.choice(["", "No such file or directory"])))
    return r


def gen_graph_cases():
    # Live graph: the real loopback/EQ pairs, read-only lookups and dry links.
    live_nodes = [((o.get("info") or {}).get("props") or {}).get("node.name")
                  for o in LIVE_DUMP if o.get("type") == "PipeWire:Interface:Node"]
    live_nodes = sorted({n for n in live_nodes if n})
    for n in live_nodes + ["missing.node"]:
        add_cmd({"dump": "live"}, [("loopback_link_target", {"playback": n, "data": "live"}),
                                   ("node_input_channel_count", {"name": n, "data": "live"}),
                                   ("sink_has_multichannel_stream", {"name": n, "data": "live"}),
                                   ("pw_node_exists", {"name": n, "data": "live"}),
                                   ("passthrough_state", {"data": "live", "name": n})])
    for o in LIVE_DUMP:
        if o.get("type") == "PipeWire:Interface:Node":
            for d in ("in", "out"):
                add_pure_node_ports("live", o["id"], d)
    add_cmd({"dump": "live"}, [("get_native_streams", {"data": None}), ("playing_channels", {"data": None}),
                               ("node_candidates", {"data": "live"})])
    live_sinks = [n for n in live_nodes if n.startswith(("alsa_output", "bluez_output"))]
    for _ in range(3):
        add_cmd({"dump": "live", "responses": [resp(["pw-cli", "destroy"], error=True, times=rng.choice([0, 2]))]},
                [("quiesce_filter_chain", {}),
                 ("unlink_last_hop_into", {"names": live_sinks + [""], "data": None}),
                 ("destroy_links_from", {"data": "live", "name": rng.choice(live_nodes)}),
                 ("reset_stuck_sinks", {"data": "live", "names": live_sinks}),
                 ("set_filter_controls", {"node": "effect_input.sonar-game-eq",
                                          "controls": [["bq0:Gain", 6.0], ["bq0:Freq", 31.25], ["bq0:Q", 0.707]]}),
                 ("set_filter_gain", {"node": "effect_input.sonar-output-eq", "control": "boost:Gain", "value": -3.5}),
                 ("move_native_stream", {"id": 99, "target": rng.choice(live_sinks), "data": None})])
    pairs = [("Arctis_Game_sink_out", "effect_input.sonar-game-eq"),
             ("Arctis_Chat_sink_out", "effect_input.sonar-chat-eq"),
             ("Arctis_Media_sink_out", "effect_input.sonar-media-eq"),
             ("Arctis_Media_sink_out", "effect_input.sonar-output-eq"),
             ("effect_output.sonar-output-eq", "alsa_output.usb-SteelSeries_Arctis_Nova_7-00.analog-stereo"),
             ("effect_output.sonar-game-eq", "alsa_output.usb-SteelSeries_Arctis_Nova_7-00.analog-stereo")]
    sinks = [n for n in live_nodes if n.startswith(("alsa_output", "Arctis_", "effect_input"))]
    for pb, tg in pairs + [(rng.choice(live_nodes), rng.choice(sinks)) for _ in range(30)]:
        for _ in range(3):
            add_cmd({"dump": "live", "responses": link_responses(),
                     "host_exec": rng.choice([[], [], ["distrobox-host-exec"]]),
                     "pwconf": rng.choice(["", "/home/u/client-asm.conf"])},
                    [("ensure_loopback_link", {"playback": pb, "target": tg, "data": rng.choice([None, "live"])}),
                     ("retarget_output", {"target": tg, "data": "live"})])
    for src in [n for n in live_nodes if n.startswith(("alsa_input", "alsa_output"))] + ["nope"]:
        add_cmd({"dump": "live", "responses": link_responses()},
                [("ensure_capture_link", {"source": src, "capture": "effect_input.sonar-micro-eq", "data": None})])

    # Synthetic graphs.
    for i in range(400):
        g = link_graph(i)
        name = f"link{i}"
        DUMPS[name] = g.text()
        pb = next(o["info"]["props"]["node.name"] for o in g.objs
                  if o["type"].endswith("Node") and o["info"]["props"]["media.class"] == "Stream/Output/Audio")
        tg = rng.choice([o["info"]["props"]["node.name"] for o in g.objs if o["type"].endswith("Node")] + ["absent"])
        host = rng.choice([[], [], [], ["distrobox-host-exec"]])
        calls = [("ensure_loopback_link", {"playback": pb, "target": tg, "data": rng.choice([None, name])})]
        if rng.random() < 0.4:  # repeated: debounce, #181 host-link memory
            calls += [("advance", {"s": rng.choice([1, 30, 61])}),
                      ("ensure_loopback_link", {"playback": pb, "target": tg, "data": None})]
        calls += [("loopback_link_target", {"playback": pb, "data": name}),
                  ("relink_loopback_playback", {"playback": pb, "target": tg, "data": rng.choice([None, name])})]
        env = {"dump": name, "responses": link_responses(), "host_exec": host,
               "missing": rng.choice([[], [], ["pw-cli"]])}
        if rng.random() < 0.2:
            env["responses"].append(resp(["pw-metadata"], rc=rng.choice([1, 0]), times=1))
        add_cmd(env, calls)
        for o in g.objs:
            if o["type"].endswith("Node"):
                for d in ("in", "out"):
                    add_pure_node_ports(name, o["id"], d)
    for i in range(150):
        g = capture_graph(i)
        name = f"cap{i}"
        DUMPS[name] = g.text()
        add_cmd({"dump": name, "responses": link_responses()},
                [("ensure_capture_link", {"source": "alsa_input.usb-SteelSeries-00.mono-fallback",
                                          "capture": rng.choice(["effect_input.sonar-micro-eq", "obs", "gone"]),
                                          "data": rng.choice([None, name])})])
    for i in range(200):
        g = stream_graph(i)
        name = f"str{i}"
        DUMPS[name] = g.text()
        names = [o["info"]["props"]["node.name"] for o in g.objs if o["type"].endswith("Node")]
        calls = [("get_native_streams", {"data": name}), ("playing_channels", {"data": rng.choice([None, name])}),
                 ("node_candidates", {"data": name})]
        for n in names:
            calls.append(("passthrough_state", {"data": name, "name": n}))
            calls.append(("sink_has_multichannel_stream", {"name": n, "data": name}))
        calls.append(("quiesce_filter_chain", {}))
        calls.append(("unlink_last_hop_into", {"names": rng.sample(names + ["", "x"], 2), "data": rng.choice([None, name])}))
        calls.append(("destroy_links_from", {"data": name, "name": rng.choice(names)}))
        calls.append(("move_native_stream", {"id": rng.randint(1, 500), "target": rng.choice(names + ["nope"]),
                                             "data": rng.choice([None, name])}))
        sinks_ = [n for n in names if n.startswith(("alsa_output", "bluez_output"))] + [""]
        calls.append(("reset_stuck_sinks", {"data": name, "names": rng.sample(sinks_, min(2, len(sinks_)))}))
        for _ in range(rng.randint(0, 3)):
            calls.append(("advance", {"s": rng.choice([5, 16, 31, 100, 400])}))
            calls.append(("reset_stuck_sinks", {"data": name, "names": sinks_}))
        resps = []
        if rng.random() < 0.3:
            resps.append(resp(["pw-cli", "destroy"], error=True, times=rng.choice([1, 2])))
        if rng.random() < 0.3:
            resps.append(resp(["pw-cat"], error=True, times=1))
        if rng.random() < 0.3:
            resps.append(resp(["pw-metadata"], rc=1))
        add_cmd({"dump": name, "responses": resps}, calls)


NODE_PORT_CASES = 0


def add_pure_node_ports(dump, nid, d):
    global NODE_PORT_CASES
    NODE_PORT_CASES += 1
    CASES.append({"kind": "cmd", "env": {"dump": dump}, "calls": [{"fn": "node_ports", "args": {"data": dump, "id": nid, "dir": d}}],
                  "results": [norm(list(pw_utils._node_ports(dump_data(dump) if dump != "live" else LIVE_DUMP, nid, d).items()))],
                  "log": []})


def gen_dump_text_cases():
    small = json.dumps([{"id": 1, "type": "PipeWire:Interface:Core"}, {"id": 2, "info": None}])
    tomb = json.dumps([{"id": 77, "info": None}])
    texts = [small, tomb + small, small + tomb, small + "\n" + tomb + "\n", "", "garbage", "[]",
             small + "garbage", "  " + small + "  ", tomb, "[1, 2]", "{}", small[:-3], tomb + tomb,
             "[]" + small, small + "[] []" + tomb]
    for t in texts:
        add_pure("parse_pw_dump_output", {"text": t})
        DUMPS[f"text{len(DUMPS)}"] = t
        add_cmd({"dump": f"text{len(DUMPS) - 1}"}, [("pw_dump_or_none", {})])
    add_cmd({"dump": "live"}, [("pw_dump_or_none", {})])
    add_cmd({"responses": [resp(["pw-dump"], error=True)]}, [("pw_dump_or_none", {})])
    add_cmd({"responses": [resp(["pw-dump"], rc=1, stdout="")]}, [("pw_dump_or_none", {})])


def gen_filter_cases():
    names = ["effect_input.sonar-game-eq", "effect_input.stream-mix", "alsa_output.x", "missing"]
    g = G()
    for n in names[:3]:
        g.node(n, client=rng.choice([5, None]))
    g.node("effect_input.sonar-chat-eq", client=None)
    DUMPS["filt"] = g.text()
    vals = [6.0, -2.0, 0.0, -0.0, 0.1 + 0.2, 1e-5, 1e16, 123456789.125, 31.25, 0.707, -12.5, 1e-4, 9.99e15,
            2.5e-7, 100.0, 3.0000000000000004]
    for i in range(120):
        node = rng.choice(names + ["effect_input.sonar-chat-eq"])
        ctl = [(f"bq{rng.randint(0, 9)}:{rng.choice(['Gain', 'Freq', 'Q'])}", rng.choice(vals))
               for _ in range(rng.randint(0, 4))]
        ctl = list(dict(ctl).items())
        resps = []
        r = rng.random()
        if r < 0.25:
            resps.append(resp(["pw-cli", "set-param"], stderr="Error: Operation not permitted",
                              times=rng.choice([1, -1])))
            resps.append(resp(["pw-cli", "--", "permissions"], stderr=rng.choice(["", "no global 3"])))
            resps.append(resp(["pw-cli", "--", "get-permissions"], stdout=rng.choice([PERM_OK, PERM_BAD, ""])))
        elif r < 0.35:
            resps.append(resp(["pw-cli", "set-param"], rc=1, stderr="boom"))
        elif r < 0.45:
            resps.append(resp(["pw-cli", "set-param"], stderr="some error here"))
        elif r < 0.5:
            resps.append(resp(["pw-cli", "set-param"], error=True))
        calls = [("set_filter_controls", {"node": node, "controls": ctl})]
        if rng.random() < 0.4:
            calls += [("advance", {"s": rng.choice([10, 70])}),
                      ("set_filter_gain", {"node": node, "control": "boost:Gain", "value": rng.choice(vals)})]
        add_cmd({"dump": "filt", "responses": resps, "missing": rng.choice([[], ["pw-cli"]])}, calls)
        add_pure("filter_params", {"controls": ctl})
    for f in vals + [1.0, 0.5, 1e22, 1.5e-10, 12345.678, -1e-7, 2 ** 53, 0.30000000000000004]:
        add_pure("py_float_repr", {"f": f})


def gen_grant_cases():
    for i in range(80):
        g = G()
        a = g.node(rng.choice(["Arctis_Game_sink_out", "someone_else", "effect_output.sonar-game-eq"]),
                   client=rng.choice([5, "6", None]))
        b = g.node(rng.choice(["effect_input.sonar-game-eq", "alsa_output.x"]), client=rng.choice([5, 9, None]))
        ap = g.ports(a, "out", ["FL", "FR"])
        bp = g.ports(b, "in", ["FL", "FR"])
        name = f"grant{i}"
        DUMPS[name] = g.text()
        resps = [resp(["pw-cli", "--", "permissions"], rc=rng.choice([0, 0, 1]),
                      stderr=rng.choice(["", "no global 5\nunknown resource 3 op:1", "fatal"]),
                      times=rng.choice([1, -1])),
                 resp(["pw-cli", "--", "get-permissions"],
                      stdout=rng.choice([PERM_OK, PERM_BAD, "", f"  {ap['FL']}: r----\n  default: -----\n"]))]
        if rng.random() < 0.15:
            resps.insert(0, resp(["pw-cli", "--", "permissions"], error=True, times=1))
        op, ip = rng.choice([ap["FL"], 9999]), rng.choice([bp["FL"], bp["FR"]])
        calls = [("grant_link_permissions", {"out": op, "in": ip}),
                 ("grant_link_permissions", {"out": op, "in": ip}),
                 ("advance", {"s": rng.choice([30, 60, 61])}),
                 ("grant_link_permissions", {"out": op, "in": ip}),
                 ("grant_props_permissions", {"node": rng.choice(["Arctis_Game_sink_out", "effect_input.sonar-game-eq", "someone_else"]),
                                              "data": rng.choice([None, name])})]
        add_cmd({"dump": name, "responses": resps, "missing": rng.choice([[], [], ["pw-cli"]])}, calls)
    for s in [PERM_OK, PERM_BAD, "", "  12: rwxml extra\n", "\tdefault:rwx-m\n", "1: rwxmlx\n", " 7 : rwxml"]:
        add_pure("parse_permissions", {"s": s})


def gen_misc_cmd_cases():
    for q in [0, 256, 1024, 2048]:
        for r in [[], [resp(["pw-metadata"], rc=1, stderr="nope")], [resp(["pw-metadata"], error=True)]]:
            for missing in ([], ["pw-metadata"]):
                add_cmd({"responses": r, "missing": missing}, [("apply_force_quantum", {"q": q})])
    top = ("S   ID  QUANT   RATE    WAIT    BUSY   W/Q   B/Q  ERR FORMAT           NAME\n"
           "R   31   1024  48000  12.3us  40.1us  0.01  0.04    0 Dummy-Driver\n"
           "R   57   1024  48000  12.3us  40.1us  0.01  0.04   17    F32P 2 48000 effect_input.sonar-game-eq\n"
           "R   58   1024  48000  12.3us  40.1us  0.01  0.04    x    F32P 2 48000 effect_output.sonar-game-eq\n"
           "  59   1024  48000 effect_input.sonar-chat-eq\n"
           "R   60      0      0   0.0us   0.0us  ???   ???     3   S16LE 2 48000  + Arctis_Game\n"
           "R   61   1024  48000  12.3us  40.1us  0.01  0.04   +5    F32P 2 48000 effect_input.virtual-surround-7.1-hesuvi\n")
    for frags in [["sonar"], ["Arctis", "virtual-surround"], [], [""]]:
        for r in [[resp(["pw-top"], stdout=top)], [resp(["pw-top"], rc=1, stdout=top)], [resp(["pw-top"], error=True)]]:
            for missing in ([], ["pw-top"]):
                add_cmd({"responses": r, "missing": missing}, [("get_xrun_counts", {"frags": frags})])
    # Raw _pw_link: container fallback state machine.
    for i in range(60):
        r = []
        for _ in range(rng.randint(0, 3)):
            r.append(resp(rng.choice([["pw-link"], ["pw-link", "-d"], ["distrobox-host-exec"]]),
                          rc=rng.choice([0, 1]),
                          stderr=rng.choice(["", "failed: No such file or directory", "File exists", "denied"]),
                          times=rng.choice([1, 2, -1]), error=rng.random() < 0.1))
        calls = [("pw_link", {"out": rng.choice(["12", "Arctis:out_FL"]), "in": "34", "delete": rng.random() < 0.3})
                 for _ in range(rng.randint(1, 4))]
        add_cmd({"responses": r, "host_exec": rng.choice([[], ["distrobox-host-exec"]]),
                 "pwconf": rng.choice(["", "/x/client-asm.conf"])}, calls)
    # Quirks.
    for i in range(30):
        ver = rng.choice(["wireplumber\nCompiled with libwireplumber 0.5.10\n", "0.4.17", "", "v1.0", "x 0.5"])
        r = [resp(["wireplumber", "--version"], stdout=ver if rng.random() < 0.7 else "",
                  stderr="" if rng.random() < 0.7 else ver, error=rng.random() < 0.1)]
        calls = [("apply_alsa_headroom_quirk", {"headroom": rng.choice([None, 1024, 2048])}),
                 ("apply_alsa_headroom_quirk", {"headroom": rng.choice([None, 1024])}),
                 ("read_conf", {"path": "wp/91-asm-alsa-headroom.conf"}),
                 ("apply_no_suspend_quirk", {}), ("apply_no_suspend_quirk", {}),
                 ("read_conf", {"path": "wp/92-asm-no-suspend.conf"}),
                 ("apply_alsa_headroom_quirk", {"headroom": None})]
        if rng.random() < 0.3:
            calls.insert(0, ("write_conf", {"path": "wp/92-asm-no-suspend.conf", "text": "old"}))
        add_cmd({"responses": r, "missing": rng.choice([[], ["wireplumber"]])}, calls)
    # #325 software-dsp exemption.
    libsets = [{}, {"usr/lib": ["libwireplumber-0.5.so.0.514.0"]}, {"usr/lib64": ["libwireplumber-0.5.so.0.518.0"]},
               {"usr/lib/x86_64-linux-gnu": ["libwireplumber-0.4.so.0.417.0", "libwireplumber-0.5.so.0"]},
               {"usr/lib": ["libwireplumber-0.5.so.0.600.1"]}, {"usr/lib": ["libfoo.so"]}]
    confsets = [{}, {"usr/share/wireplumber/wireplumber.conf.d/50-steamos.conf": "x hide-parent y"},
                {"etc/wireplumber/a/b.conf": "nothing"}, {"etc/wireplumber/main.lua": "hide-parent"}]
    for libs in libsets:
        for confs in confsets:
            for home_confs in ({}, {".config/wireplumber/x.conf": "hide-parent"}):
                add_cmd({}, [("exempt", {"libs": libs, "confs": confs, "home_confs": home_confs,
                                         "env": rng.choice(["", "", "", "/custom.conf"]),
                                         "stale": rng.random() < 0.3})])
    for h in [0, 1, 1024, 8192]:
        add_pure("render_headroom", {"h": h})
    add_pure("render_no_suspend", {})
    for s in ["wireplumber 0.5.10", "", "0.4", "v12.34.5", "nope", "1.2"]:
        add_pure("wp_version", {"s": s})
    for s in ["libwireplumber-0.5.so.0.514.0", "libwireplumber-0.4.so.0.417.3", "libwireplumber-0.5.so.0",
              "libwireplumber-0.5.so.0.518.0", "libwireplumber-0.5.so.0.1.0"]:
        add_pure("wp_lib", {"s": s})
    # audio_reconfig window.
    for i in range(30):
        calls = []
        for _ in range(rng.randint(2, 7)):
            op = rng.choice(["reconfig_begin", "reconfig_end", "reconfig_in_progress", "advance", "write_conf"])
            if op == "reconfig_begin":
                calls.append((op, {"d": rng.choice([25.0, 5.0, 1.5, 100.0])}))
            elif op == "advance":
                calls.append((op, {"s": rng.choice([1, 2.5, 10, 30])}))
            elif op == "write_conf":
                calls.append((op, {"path": "marker", "text": rng.choice(["garbage", "", "1800000010.5\n", " 1e10 "])}))
            elif op == "reconfig_in_progress":
                calls.append((op, {"now": rng.choice([None, 1.8e9 + 5])}))
            else:
                calls.append((op, {}))
            calls.append(("read_conf", {"path": "marker"}))
        add_cmd({}, calls)
    for s in ["1.5", " 12.25\n", "", "x", "inf", "nan", "1e3", "-4", "1_000.5"]:
        add_pure("read_expiry", {"s": s})


def gen_pulse_cases():
    for i in range(60):
        PACTL_STATES[f"p{i}"] = pactl_state(i)
    states = ["live"] + [f"p{i}" for i in range(60)]
    for st in states:
        sinks = [s["name"] for s in PACTL_STATES[st]["sinks"]]
        nicks = [s["properties"].get("node.nick", "") for s in PACTL_STATES[st]["sinks"]]
        settings = ["", "nope", "alsa_output.pci-0000_01_00.1.hdmi-surround71", "USB Audio", "HDMI"] + sinks[:3] + nicks[:2]
        add_pure("sink_set", {"pactl": st,
                              "values": {"a": "USB Audio", "b": "USB Audio #1", "c": "", "d": "HDMI", "e": "Arctis Nova Pro"},
                              "settings": settings,
                              "vp": [[0x1038, None], [0x1038, 0x12e0], [0x1038, [0x12e0, 0x2202]], [0x10de, None], [0x1038, 0x9999]],
                              "mvp": [[m, 0x1038, p] for m in (1, 2, 3) for p in (None, 0x12e0)]})
    for i, st in enumerate(states):
        files = {}
        r = rng.random()
        overrides = {}
        if r < 0.85:
            pool = ["Firefox", "Chromium|vesktop", "Chromium|", "Chromium|pear-desktop", "discord", "game.exe",
                    "WEBRTC VoiceEngine|discord", "Spotify", "steam", "nobody"]
            targets = ["Arctis_Game", "Arctis_Chat", "Arctis_Media", "effect_input.sonar-game-eq",
                       "effect_input.sonar-output-eq", "alsa_output.pci-0000_01_00.1.hdmi-surround71",
                       "alsa_output.usb-Generic-00.analog-stereo", "Arctis_Aux", "gone"]
            for k in rng.sample(pool, rng.randint(1, 6)):
                overrides[k] = rng.choice(targets)
            files["routing_overrides.json"] = json.dumps(overrides)
        elif r < 0.92:
            files["routing_overrides.json"] = rng.choice(["{bad", "[]", "{\"a\": 1, \"Firefox\": \"Arctis_Game\"}"])
        if rng.random() < 0.5:
            files["sonar_output_passthrough.json"] = rng.choice(['{"enabled": true}', '{"enabled": false}',
                                                                  '{"enabled": 1}', "[]", "x"])
        if rng.random() < 0.6:
            files["settings/general_settings.yaml"] = rng.choice([
                "external_output_device: HDMI\n", "external_output_device: alsa_output.pci-0000_01_00.1.hdmi-surround71\n",
                "foo: 1\n", "- a\n", "external_output_device: 5\n", ""])
        env = {"pactl": st, "files": files,
               "move_fail": [x["index"] for x in PACTL_STATES[st]["sink-inputs"] if rng.random() < 0.15],
               "missing": rng.choice([[], ["pw-metadata"]])}
        if rng.random() < 0.15:
            env["pulse_fail"] = {rng.choice(["sinks", "sink-inputs", "info", "sources", "cards"]): rng.choice([1, 3, 20])}
        sinks = [s["name"] for s in PACTL_STATES[st]["sinks"]]
        nicks = [s["properties"].get("node.nick") for s in PACTL_STATES[st]["sinks"] if s["properties"].get("node.nick")]
        snap = {k: rng.choice(["Arctis_Game", "Arctis_Chat", "Arctis_Gone"]) for k in
                ["Firefox", "Chromium|vesktop", "game.exe", "Spotify", "mpv"] if rng.random() < 0.5}
        placed = {k: rng.choice(["Arctis_Game", "Arctis_Media", "effect_input.sonar-output-eq", "Arctis_Aux"])
                  for k in ["Firefox", "Chromium|vesktop", "Game", "Spotify", "mpv", "WEBRTC VoiceEngine|discord"]
                  if rng.random() < 0.5}
        calls = [("reapply_routing_overrides", {"timeout": rng.choice([0.0, 0.5, 6.0])}),
                 ("snapshot_channel_streams", {}),
                 ("restore_channel_streams", {"snapshot": snap, "timeout": rng.choice([0.0, 1.0])}),
                 ("reclaim_misrouted_streams", {}),
                 ("reconfig_snapshot", {}),
                 ("reconfig_restore", {"placed": placed, "timeout": rng.choice([0.0, 0.6])}),
                 ("passthrough_sink_name", {}),
                 ("audio_reconfiguration", {"d": rng.choice([25.0, 3.0]), "restore": rng.random() < 0.7}),
                 ("read_conf", {"path": "marker"}),
                 ("save_passthrough", {"on": rng.random() < 0.5}),
                 ("read_conf", {"path": "sonar_output_passthrough.json"}),
                 ("passthrough_sink_name", {})]
        add_cmd(env, calls)
        env2 = dict(env, files=files)
        calls = [("redirect_audio", {"sink": rng.choice(sinks + nicks + ["nope"]) if sinks else "nope"}),
                 ("get_default_device", {}),
                 ("get_physical_source", {"vendor": 0x1038, "pids": rng.choice([None, 0x12e0, [1, 0x12e0]])}),
                 ("has_source", {"name": rng.choice(["alsa_input.webcam", "x"])}),
                 ("set_default_source", {"name": "effect_output.sonar-micro-eq"}),
                 ("set_sink_volume_by_node", {"name": rng.choice(sinks + ["x"]) if sinks else "x",
                                              "pct": rng.choice([0, 37, 100, 150, -5])}),
                 ("mix_stream_levels", {}),
                 ("set_mix", {"media": rng.choice([0, 50, 100, 120]), "chat": rng.choice([0, 33, 100, 200]),
                              "channels": rng.choice([["game"], ["game", "media"], [], ["aux", "media", "game"]])}),
                 ("get_arctis_sinks_classified", {"vendor": 0x1038, "pids": rng.choice([None, 0x12e0])}),
                 ("get_arctis_sinks", {"mode": rng.choice([1, 2, 3]), "vendor": 0x1038, "pids": None}),
                 ("sources_options", {"generic": rng.random() < 0.3, "generic_input": rng.choice(["", "USB Mic"]),
                                      "device": rng.random() < 0.7})]
        if rng.random() < 0.2:
            env2["volume_fail"] = [x["index"] for x in PACTL_STATES[st]["sink-inputs"]][:2]
        if rng.random() < 0.2:
            env2["write_fail"] = ["default"]
        add_cmd(env2, calls)
        dests = rng.sample(sinks + nicks + ["alsa_output.pci-0000_01_00.1.hdmi-surround71", "", "nope"],
                           min(3, len(sinks) + 2))
        env3 = {"pactl": st, "dump": rng.choice([None, "str0", "str1"]),
                "write_fail": rng.choice([[], [], ["card"]])}
        if rng.random() < 0.1:
            env3["pulse_fail"] = {rng.choice(["sinks", "cards"]): 1}
        calls = [("widen_card_profiles", {"dests": dests, "data": rng.choice([None, env3["dump"]])}),
                 ("widen_card_profiles", {"dests": dests, "data": None}),
                 ("ensure_max_channels", {"dests": dests, "data": None, "enabled": rng.random() < 0.8}),
                 ("advance", {"s": rng.choice([5, 31])}),
                 ("ensure_max_channels", {"dests": dests, "data": None, "enabled": True, "force": rng.random() < 0.3})]
        if rng.random() < 0.5:
            calls = calls[2:] + calls[:2]
        add_cmd(env3, calls)


def gen_pure_misc():
    names = ["Chromium", "Firefox", "WEBRTC VoiceEngine", "", "cras", "audio stream", "chromium"]
    for n in names:
        for b in ["", "vesktop", "discord"]:
            add_pure("app_override_key", {"name": n, "binary": b})
    sink_names = ["alsa_output.pci-0000_09_00.1.hdmi-stereo", "alsa_output.pci-0000_09_00.1.hdmi-surround71",
                  "alsa_output.pci-0000_09_00.1.hdmi-stereo-extra1", "alsa_output.usb-X.iec958-stereo",
                  "alsa_output.usb-X.analog-surround-51", "alsa_output.usb-X.multichannel-output",
                  "bluez_output.AA_BB.1", "bluez_output.AA_BB.a2dp-sink", "Arctis_Game", "alsa_output.",
                  "alsa_output.x.", "alsa_output.mono", "bluez_outputx.y", "effect_input.sonar-game-eq",
                  "alsa_output.pci.pro-output-0", "alsa_output.pci.surround-71", "alsa_output.pci.surround40-x"]
    for s in sink_names + ["output:hdmi-stereo", "output:analog-surround-71+input:mono", "pro-audio", "stereomono"]:
        add_pure("profile_family", {"s": s})
        add_pure("device_identity", {"s": s})
        add_pure("is_asm_internal_stream", {"s": s})
        add_pure("is_asm_sink", {"s": s})
    for t in sink_names + ["", "HDMI", "USB Audio", "nick-dup"]:
        for _ in range(4):
            cands = [[rng.choice(sink_names + [""]), rng.choice(["", "HDMI", "USB Audio", "nick-dup"])]
                     for _ in range(rng.randint(0, 6))]
            add_pure("resolve_device_name", {"target": t, "cands": cands})
    for s in ["asm-clip-game", "alsa_loopback_stream.x", "Arctis_Aux_sink_out", "Arctis_Aux", "SteelSeries x",
              "My Arctis", "", "effect_output.", "firefox"]:
        add_pure("is_asm_internal_stream", {"s": s})
        add_pure("is_asm_sink", {"s": s})
    profiles = ["output:hdmi-stereo", "output:hdmi-surround", "output:hdmi-surround71", "output:hdmi-stereo-extra1",
                "output:hdmi-surround71-extra1", "output:iec958-stereo", "output:analog-surround-21",
                "output:analog-surround-40+input:analog-stereo", "output:analog-mono", "input:analog-stereo",
                "pro-audio", "off", "output:analog-stereo+input:analog-stereo", "output:analog-surround-71",
                "output:iec958-ac3-surround-51", "HiFi 7+1", "output:analog-surround-51+input:mono"]
    for p in profiles:
        add_pure("profile_channels", {"s": p})
    for _ in range(300):
        ps = [[rng.choice(profiles), rng.random() < 0.8] for _ in range(rng.randint(0, 7))]
        add_pure("pick_wider_profile", {"profiles": ps, "active": rng.choice(profiles + [""])})
    for c in LIVE_PACTL["cards"]:
        add_pure("pick_wider_profile", {"profiles": [[k, v["available"]] for k, v in c["profiles"].items()],
                                        "active": c["active_profile"]})
    for n, p in [("alsa_card.usb-SteelSeries_x", {}), ("alsa_card.pci", {"device.vendor.id": "1038"}),
                 ("alsa_card.pci", {"device.vendor.id": "0x1038"}), ("alsa_card.pci", {"device.vendor.id": "0x10de"}),
                 ("x", {})]:
        add_pure("is_arctis_card", {"name": n, "props": p})
    for pct in [-10, 0, 1, 25, 50, 66, 75, 99, 100, 150]:
        for vol in [-0.5, 0.0, 0.1, 0.5, 0.7937005259840998, 0.9, 1.0, 1.5, MIXV(pct)]:
            add_pure("mix", {"pct": pct, "vol": vol})
    for pct in range(0, 101):
        add_pure("mix", {"pct": pct, "vol": MIXV(pct)})
    for attr in ["0x12e0", "12e0", "0X12E0", "", "zz", " 12e0 ", "0x_12e0", "1_2e0", "-12e0", "+0x12e0"]:
        for pid in [None, 0x12e0, [0x12e0, 1], [], 0x9999]:
            add_pure("pid_matches", {"attr": attr, "pid": pid})
    for _ in range(40):
        pool = ["alsa_output.a", "alsa_output.b", "", "HDMI", "bluez_output.c"]
        add_pure("external_destinations", {"game": rng.choice(pool), "chat": rng.choice(pool),
                                           "configured": rng.choice(pool),
                                           "dests": [rng.choice(pool) for _ in range(rng.randint(0, 4))]})
    for props in [{}, {"application.name": "Firefox"}, {"application.process.binary": "pw-cli"},
                  {"application.name": "Chromium", "application.process.binary": "vesktop"},
                  {"application.process.binary": "discord"}, {"application.name": "x", "media.name": "Sonar mix"},
                  {"application.name": "Chromium"}, {"application.name": "", "application.process.binary": "Chromium"},
                  {"application.name": "y", "media.name": "Virtual Surround"}]:
        add_pure("stream_identity", {"props": props})
    for chans in CHANSETS + [["AUX10", "AUX2", "AUX1", "FL", "zz", "aa", "MONO", "RC"]]:
        add_pure("channel_sort", {"chans": chans})
    for _ in range(400):
        o = rng.choice(CHANSETS)
        i = rng.choice(CHANSETS)
        out = [[c, rng.randint(1, 999)] for c in o]
        inn = [[c, rng.randint(1, 999)] for c in i]
        add_pure("resolve_channel_pairs", {"out": out, "in": inn})


def MIXV(pct):
    return pactl.mix_to_volume(pct)


def main():
    gen_pure_misc()
    gen_dump_text_cases()
    gen_graph_cases()
    gen_filter_cases()
    gen_grant_cases()
    gen_misc_cmd_cases()
    gen_pulse_cases()
    out = {"dumps": DUMPS, "pactl": {k: v for k, v in PACTL_STATES.items() if k != "live"}, "cases": CASES}
    (HERE / "parity.json.gz").write_bytes(gzip.compress(json.dumps(out, allow_nan=False).encode(), mtime=0))
    kinds = {}
    for c in CASES:
        if c["kind"] == "pure":
            kinds[c["fn"]] = kinds.get(c["fn"], 0) + 1
        else:
            for call_ in c["calls"]:
                kinds[call_["fn"]] = kinds.get(call_["fn"], 0) + 1
    n_calls = sum(len(c.get("calls", [1])) for c in CASES)
    n_argv = sum(len(c.get("log", [])) for c in CASES)
    print(f"{len(CASES)} cases, {n_calls} calls, {n_argv} logged commands")
    for k in sorted(kinds):
        print(f"  {k}: {kinds[k]}")


if __name__ == "__main__":
    main()
