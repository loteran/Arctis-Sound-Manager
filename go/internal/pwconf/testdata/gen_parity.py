"""Writes parity.json.gz: sonar_to_pipewire.py's conf text / state files for
many inputs, for parity_test.go.

Run from the repo root:  python3 go/internal/pwconf/testdata/gen_parity.py

The current parity.json.gz comes from the Python sources of f4c287d3 plus the
pass-filter slots of the rack (#493); later sources differ in other ways, which
the Rust test accounts for one by one.

Everything runs against a throwaway HOME (set before import, so every
module-level Path.home() constant points into it); subprocess is disabled so
nothing can reach PipeWire, WirePlumber or systemd.
"""
import gzip
import json
import logging
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

HOME = tempfile.mkdtemp(prefix="asm-pwconf-parity-")
os.environ["HOME"] = HOME
os.environ["XDG_CONFIG_HOME"] = HOME + "/.config"
os.environ.pop("LADSPA_PATH", None)


def _no_subprocess(*a, **k):
    raise RuntimeError(f"subprocess disabled in parity generator: {a!r}")


subprocess.run = subprocess.Popen = subprocess.call = subprocess.check_output = _no_subprocess

sys.path.insert(0, "src")
logging.disable(logging.CRITICAL)

from arctis_sound_manager import device_state, hrir_catalog, pw_utils, settings, stream_mix  # noqa: E402
from arctis_sound_manager import sonar_to_pipewire as s2p  # noqa: E402
from arctis_sound_manager.eq_types import EqBand  # noqa: E402

assert str(Path.home()) == HOME and str(s2p._CONF_DIR).startswith(HOME)

# Runtime side effects that must never happen from here.
for _name in ("_restart_filter_chain", "ensure_spatial_eq_links", "ensure_physical_output_links",
              "ensure_filter_chain_healthy", "_enter_filter_chain_safe_mode"):
    setattr(s2p, _name, lambda *a, **k: None)

R = random.Random(20261207)

# ── per-case environment ─────────────────────────────────────────────────────

ENV = {}


def fake_resolve_external_output(target_override=None):
    if not target_override:
        target_override = s2p._read_external_output_setting()
    hit = ENV["sinks"].get(target_override or "")
    if hit:
        return hit[0], hit[1], s2p._EXT_OUTPUT_POSITIONS.get(hit[1], "FL FR")
    return "", 2, "FL FR"


def install_env(env):
    ENV.clear()
    ENV.update(env)
    dev = env["device"]
    if dev:
        device_state.set_current_device(dev["out_game"], dev["out_chat"], dev["in"], "hesuvi",
                                        dev["name"], dev["label"])
    else:
        device_state.clear()
    settings.GeneralSettings.read_from_file = staticmethod(lambda: SimpleNamespace(
        aux_enabled=env["aux"], streamer_mode=env["streamer"], hrir_id=env["hrir_id"],
        micro_input_source="__auto__"))
    s2p._read_external_output_setting = lambda: env["ext_setting"]
    s2p._resolve_external_output = fake_resolve_external_output
    s2p._ladspa_plugin_ref = lambda pattern, resolved=None: env["ladspa"].get(pattern)
    s2p._deepfilter_plugin_ref = lambda: env["dfn"]
    s2p._filter_chain_safe_mode = env["safe_mode"]
    pw_utils.pw_node_exists = lambda name, data=None: name in env["nodes"]
    pw_utils._pw_dump = lambda: []
    pw_utils.node_candidates = lambda data: []
    pw_utils.resolve_device_name = lambda chosen, cands: env["renames"].get(chosen)
    hrir_catalog.package_hrir_path = (
        lambda hid: Path(HOME) / "bundle" / f"{hid}.wav" if hid in env["bundle"] else None)


def go_env():
    """The Env fields Go needs, as device_state/settings report them."""
    return {
        "out_game": device_state.get_physical_out_game(),
        "out_chat": device_state.get_physical_out_chat(),
        "in": device_state.get_physical_in(),
        "name": device_state.get_device_name(),
        "label": device_state._channel_label,
        "aux": ENV["aux"], "streamer": ENV["streamer"], "ext_setting": ENV["ext_setting"],
        "hrir_id": ENV["hrir_id"] or "", "safe_mode": ENV["safe_mode"],
        "ladspa": {k: H(v) for k, v in ENV["ladspa"].items()}, "dfn": ENV["dfn"] or "",
        "sinks": {k: list(v) for k, v in ENV["sinks"].items()},
        "nodes": sorted(ENV["nodes"]), "renames": ENV["renames"], "bundle": sorted(ENV["bundle"]),
    }


def rand_env():
    kind = R.choice(["none", "single", "dual", "dual", "prefixed"])
    dev = None
    if kind == "single":
        o = "alsa_output.usb-SteelSeries_Arctis_Nova_7-00.analog-stereo"
        dev = {"out_game": o, "out_chat": o, "in": "alsa_input.usb-SteelSeries_Arctis_Nova_7-00.mono-fallback",
               "name": "Arctis Nova 7", "label": ""}
    elif kind in ("dual", "prefixed"):
        dev = {"out_game": "alsa_output.usb-SteelSeries_Arctis_7-00.pro-output-1",
               "out_chat": "alsa_output.usb-SteelSeries_Arctis_7-00.pro-output-0",
               "in": R.choice(["alsa_input.usb-SteelSeries_Arctis_7-00.pro-input-0", ""]),
               "name": "SteelSeries Arctis 7" if kind == "prefixed" else "Arctis Pro Wireless",
               "label": R.choice(["", "", "Generic audio device"])}
    lad = {}
    for pat, ref in (("sc4m_1916.so", "/usr/lib/ladspa/sc4m_1916.so"),
                     ("gate_1410.so", "/usr/lib/ladspa/gate_1410.so"),
                     ("librnnoise_ladspa.so", "/usr/lib/ladspa/librnnoise_ladspa.so"),
                     ("plate_1423.so", R.choice(["/usr/lib64/ladspa/plate_1423.so", "plate_1423"])),
                     ("fast_lookahead_limiter_1913.so", HOME + "/.ladspa/fast_lookahead_limiter_1913.so")):
        if R.random() < 0.7:
            lad[pat] = ref
    sinks = {}
    if R.random() < 0.6:
        sinks[""] = ("alsa_output.pci-0000_01_00.1.hdmi-stereo", R.choice([2, 2, 6, 8]))
    if R.random() < 0.6:
        sinks["LG TV"] = ("alsa_output.pci-0000_01_00.1.hdmi-surround71", R.choice([2, 3, 4, 6, 8]))
    return {
        "device": dev, "aux": R.random() < 0.4, "streamer": R.random() < 0.4,
        "ext_setting": R.choice(["", "", "LG TV", "Missing Monitor"]),
        "hrir_id": R.choice([None, "atmos", "dolby", "bogus"]),
        "safe_mode": R.random() < 0.05,
        "ladspa": lad, "dfn": R.choice([None, "/usr/lib/ladspa/libdeep_filter_ladspa-0.5.6.so"]),
        "sinks": sinks, "nodes": set(R.sample(["alsa_output.dock", "bluez_output.buds", "alsa_output.hdmi-a"], R.randint(0, 3))),
        "renames": R.choice([{}, {"alsa_output.hdmi-a-old": "alsa_output.hdmi-a"}]),
        "bundle": set(R.sample(["atmos", "dolby", "sonar"], R.randint(0, 3))),
    }


# ── random inputs ────────────────────────────────────────────────────────────

BAND_TYPES = (["peakingEQ"] * 8 + ["lowShelving", "highShelving"] * 2 +
              ["lowPass", "highPass", "notchFilter", "allPass", "bandPassPeak0dB", "bandPassPeakQ",
               "byPass", "weirdType"])


def rnum(kind):
    r = R.random()
    if r < 0.03:
        return R.choice([float("nan"), float("inf"), float("-inf")])
    if r < 0.08:
        return R.choice([0.0, -0.0, 0.1 + 0.2, 1e-05, 1e16, 123456789.125, -1e-07])
    if kind == "freq":
        return R.choice([float(R.randint(10, 25000)), round(R.uniform(15, 22000), R.randint(0, 3)), R.uniform(20, 20000)])
    if kind == "gain":
        return R.choice([round(R.uniform(-15, 15), 1), float(R.randint(-14, 14)), R.uniform(-13, 13), 0.0])
    if kind == "q":
        return R.choice([0.7071, 0.707, round(R.uniform(0.05, 12), 2), R.uniform(0.1, 10), 1.0])
    if kind == "macro":
        return R.choice([0.0, 0.0, 0.005, round(R.uniform(-12, 12), 1), R.uniform(-12, 12)])
    if kind == "boost":
        return R.choice([0.0, 0.0, 0.009, -0.0, round(R.uniform(-14, 14), 1), R.uniform(-12, 12), 13.0])
    raise ValueError(kind)


def rand_bands():
    n = R.choice([0, 0, 1, 3, 5, 10, 10, 16, 17, 25, 33])
    return [EqBand(freq=rnum("freq"), gain=rnum("gain"), q=rnum("q"), type=R.choice(BAND_TYPES),
                   enabled=R.random() < 0.85) for _ in range(n)]


def rand_smart():
    r = R.random()
    if r < 0.3:
        return None
    if r < 0.35:
        return {}
    sv = {"enabled": R.random() < 0.7, "level": R.choice([0.0, 50, 100, 37.5, 150, -3, R.uniform(0, 100)]),
          "loudness": R.choice(["balanced", "quiet", "loud", "extreme"])}
    if R.random() < 0.15:
        del sv[R.choice(list(sv))]
    return sv


def rand_micro_dicts():
    def sub(vals):
        d = {"enabled": R.random() < 0.5, "value": R.choice(vals)}
        return d
    nc = None if R.random() < 0.2 else {"enabled": R.random() < 0.6, "value": R.choice([0.9, 0.5, 0.0, 1.0, 1.7, 0.33]),
                                        "engine": R.choice(["rnnoise", "deepfilternet", "other"])}
    if nc and R.random() < 0.1:
        del nc["value"]
    nr = None if R.random() < 0.2 else {
        "noiseCanceling": nc,
        "bgReduction": sub([0.0, 0.5, 1.0, 1.4, 0.123]),
        "impactReduction": sub([0.0, 0.0004, 0.5, 1.0, -1]),
        "noiseGate": dict(sub([-60.0, -40.0, -75.0, 0, -12.5]), auto=False),
        "compressor": sub([0.0, 0.3, 1.0, 2.0]),
    }
    if nr and R.random() < 0.2:
        del nr[R.choice(["bgReduction", "impactReduction", "noiseGate", "compressor"])]
    return nc, nr


# ── fixture files ────────────────────────────────────────────────────────────

AM = ".config/arctis_manager/"
FC = ".config/pipewire/filter-chain.conf.d/"
PWD = ".config/pipewire/pipewire.conf.d/"


def write(rel, text):
    p = Path(HOME) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


def rand_spatial_json():
    d = {}
    for key, vals in (("enabled", [True, False, 0, 1]), ("immersion", [0, 50, 100, 73, 150, -5, 42.9, "60"]),
                      ("distance", [0, 50, 100, 12, 0.0]), ("auto", [True, False]),
                      ("mode", ["speakers", "headphones", None])):
        if R.random() < 0.7:
            d[key] = R.choice(vals)
    if R.random() < 0.5:
        d["channel_gains"] = {ch: R.choice([0.0, 0.0, 0.04, -0.05, 3.0, -12.5, 7.0, round(R.uniform(-12, 6), 2), "1.5", None, float("nan")])
                              for ch in R.sample(s2p._HESUVI_CHANNELS, R.randint(1, 8))}
    if R.random() < 0.05:
        return "[1, 2]"
    if R.random() < 0.03:
        return "{not json"
    return json.dumps(d)


def rand_fixtures(env):
    """Random state files + existing confs (some produced by the Python itself, then damaged)."""
    for ch in ("game", "media", "aux"):
        if R.random() < 0.6:
            write(AM + ("sonar_spatial_audio.json" if ch == "game" else f"sonar_spatial_audio_{ch}.json"), rand_spatial_json())
    for ch in ("game", "media", "aux", "chat", "output"):
        if R.random() < 0.4:
            s2p._save_eq_state(ch, rand_bands(), rnum("macro"), rnum("macro"), rnum("macro"), rnum("boost"), rand_smart())
        elif R.random() < 0.05:
            write(AM + f"sonar_eq_state_{ch}.json", R.choice(['{"bands": "x"}', '{"bands": [{"freq": "abc"}]}', "[]",
                                                              '{"bands": [{"freq": "250", "gain": true}], "smart_volume": 5}']))
    if R.random() < 0.4:
        nc, nr = rand_micro_dicts()
        s2p._save_micro_state(rand_bands(), rnum("macro"), rnum("macro"), rnum("macro"), rnum("boost"), nc, nr)
    elif R.random() < 0.05:
        write(AM + "sonar_micro_state.json", R.choice(['{"bands": [], "noise_canceling": 3}',
                                                       '{"bands": [], "noise_reduction": {"noiseGate": {"value": "x"}}}',
                                                       '{"bands": [], "noise_reduction": {"compressor": null}}']))
    if R.random() < 0.2:
        write(AM + "link_permission_fallback.json", json.dumps(R.sample(["game", "chat", "media", "output", 3], R.randint(0, 3))))
    if R.random() < 0.3:
        write(AM + "channel_output_devices.json", json.dumps({ch: R.choice(["alsa_output.dock", "bluez_output.gone", "alsa_output.hdmi-a-old", "", None])
                                                              for ch in R.sample(["game", "media", "aux", "chat"], 2)}))
    if R.random() < 0.3:
        write(AM + "stream_mix.json", json.dumps({ch: {"volume": R.choice([0, 50, 100, 33, 150, -4, 49.5, 50.5, True, "x"]),
                                                       "muted": R.choice([True, False, 1])}
                                                  for ch in R.sample(list(stream_mix.STREAM_CHANNELS), 3)}))
    if R.random() < 0.6:
        write(AM + ".eq_mode", R.choice(["sonar", "sonar\n", "custom"]))
    if R.random() < 0.2:
        write(AM + ".sonar_output_setting_snapshot", "LG TV\n")
    if R.random() < 0.1:
        write(".local/share/pipewire/hrir_hesuvi/hrir.wav", R.choice(["", "RIFFexisting"]))
    for hid in env["bundle"]:
        write(f"bundle/{hid}.wav", f"RIFF-{hid}")
    if R.random() < 0.03:
        write(AM + "filter_chain_safe_mode.json", "{}")
    # Existing confs, generated by the Python under a random env, then damaged.
    if R.random() < 0.7:
        pre = env if R.random() < 0.6 else rand_env()
        install_env(pre)
        for ch in ("game", "media", "chat", "output", "aux"):
            if R.random() < 0.6:
                s2p.generate_sonar_eq_conf(ch, rand_bands(), rnum("macro"), rnum("macro"), rnum("macro"),
                                           output_path=Path(HOME) / FC / f"sonar-{ch}-eq.conf",
                                           boost_db=rnum("boost"), smart_volume=rand_smart())
        if R.random() < 0.6:
            nc, nr = rand_micro_dicts()
            s2p.generate_sonar_micro_conf(rand_bands(), rnum("macro"), rnum("macro"), rnum("macro"),
                                          output_path=Path(HOME) / FC / "sonar-micro-eq.conf",
                                          boost_db=rnum("boost"), noise_canceling=nc, noise_reduction=nr)
        for ch in ("game", "media", "aux"):
            if R.random() < 0.6:
                im, di = s2p._load_spatial_pct(ch) if R.random() < 0.6 else (R.choice([0, 50, 73, 100]), R.choice([0, 50, 12]))
                s2p.generate_hesuvi_conf(im, di,
                                         output_path=Path(HOME) / FC / s2p._hesuvi_conf_name(ch), channel=ch)
        if R.random() < 0.3:
            s2p.generate_stream_mix_conf()
        for p in sorted((Path(HOME) / FC).glob("*.conf")):
            if R.random() < 0.3:
                t = p.read_text()
                t = R.choice([
                    lambda t: t.replace("label = bq_peaking", "label = gain", 1),
                    lambda t: t.replace("audio.channels = 8", "audio.channels = 2"),
                    lambda t: "\n".join(l for l in t.split("\n") if "node.target" not in l and "target.object" not in l),
                    lambda t: t.replace("# ASM-CONF-VERSION: 6", "# ASM-CONF-VERSION: 4"),
                    lambda t: t.replace("# ASM-CONF-VERSION: 6\n", ""),
                    lambda t: t.replace('"/usr/lib64/ladspa/plate_1423.so', '"plate_1423'),
                    lambda t: t.replace("Immersion: 50%", "Immersion: 51%"),
                    lambda t: t.replace("media.class           = Audio/Source", "media.class = Audio/Source/Virtual"),
                    lambda t: re.sub(r'target\.object  = "[^"]*"', 'target.object  = ""', t),
                    lambda t: t.replace("        node.pause-on-idle  = false\n", "        node.passive        = true\n"),
                    lambda t: t.replace("        node.pause-on-idle = false\n", "      node.passive = true\n", 1),
                    lambda t: t.replace('"dfn:Out', '"dfn:Output').replace(":Audio In", ":Input"),
                    lambda t: t.replace("\n", "\r\n"),
                    lambda t: t[: len(t) // 2],
                ])(t)
                p.write_text(t)
            if R.random() < 0.15:
                p.unlink()
    if R.random() < 0.25:
        write(PWD + R.choice(["sink-virtual-surround-7.1-hesuvi.conf", "sonar-game-eq.conf", "mine.conf"]),
              R.choice(["# Convolver sink\ncontext.modules = [ libpipewire-module-filter-chain ]\n",
                        "# Auto-generated by Arctis Sound Manager — DO NOT EDIT\n",
                        "context.modules = [ { name = libpipewire-module-filter-chain } ]\n",
                        "x" * 600 + "Auto-generated by Arctis Sound Manager"]))
    if R.random() < 0.15:
        write(PWD + "10-arctis-virtual-sinks.conf", "context.modules = []\n")


# ── snapshot ─────────────────────────────────────────────────────────────────

def snapshot():
    out = {}
    for root, dirs, files in os.walk(HOME):
        for f in files:
            p = Path(root) / f
            out[str(p.relative_to(HOME))] = p.read_bytes().decode("utf-8", "surrogateescape")
    return out


def wipe():
    for p in Path(HOME).iterdir():
        shutil.rmtree(p) if p.is_dir() else p.unlink()


def canon(x):
    if isinstance(x, EqBand):
        return {"freq": x.freq, "gain": x.gain, "q": x.q, "type": x.type, "enabled": x.enabled}
    if isinstance(x, dict):
        return {k: canon(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [canon(v) for v in x]
    if isinstance(x, set):
        return sorted(x)
    if isinstance(x, Path):
        return str(x)
    return x


def H(s):
    return s.replace(HOME, "@HOME@") if isinstance(s, str) else s


# ── operations ───────────────────────────────────────────────────────────────

def bands_json(bands):
    return [[b.freq, b.gain, b.q, b.type, b.enabled] for b in bands]


def run_op(op):
    k = op["op"]
    out = Path(HOME) / op["out"] if op.get("out") else None
    if k == "eq":
        return s2p.generate_sonar_eq_conf(op["channel"], [EqBand(*b) for b in op["bands"]], *op["macros"],
                                          output_path=out, boost_db=op["boost"], smart_volume=op["smart"],
                                          target_override=op["override"] or None)
    if k == "micro":
        return s2p.generate_sonar_micro_conf([EqBand(*b) for b in op["bands"]], *op["macros"], output_path=out,
                                             boost_db=op["boost"], noise_canceling=op["nc"], noise_reduction=op["nr"])
    if k == "bypass":
        return s2p._bypass_conf(op["sink"], op["target"], op["channels"], op["position"],
                                channel=op["channel"], owns_link=op["owns"])
    if k == "bypass_micro":
        return s2p._bypass_micro_conf()
    if k == "hesuvi":
        return s2p.generate_hesuvi_conf(op["im"], op["di"], output_path=out, channel=op["channel"])
    if k == "stream_mix":
        return s2p.generate_stream_mix_conf(output_path=out)
    if k == "sync_stream":
        return s2p.sync_stream_mix_conf(op["enabled"])
    if k == "check_fix":
        return list(s2p.check_and_fix_stale_configs())
    if k == "ensure_eq":
        return s2p.ensure_sonar_eq_configs()
    if k == "regen_hesuvi":
        s2p._live_apply_hesuvi = lambda ch, old, new: op["live_ok"]
        return s2p.regenerate_hesuvi_if_changed(live_apply=op["live"])
    if k == "virtual_sinks":
        return s2p.generate_virtual_sinks_conf(True)
    if k == "hrir":
        return s2p.ensure_hrir_materialized(op["id"] or None)
    if k == "hrir_choice":
        return s2p.apply_hrir_choice(op["id"] or None)
    if k == "query":
        ch = op["channel"]
        st = s2p._load_eq_state(ch)
        ms = s2p._load_micro_state()
        return {
            "eq_state": st, "micro_state": ms,
            "spatial_pct": list(s2p._load_spatial_pct(ch)),
            "gains": s2p._load_channel_gains(ch),
            "enabled": bool(s2p._spatial_enabled(ch)), "auto": s2p._spatial_auto(ch), "mode": s2p._spatial_mode(ch),
            "speaker_gains": s2p._speaker_mode_gains(ch), "level_gains": s2p._passthrough_level_gains(ch),
            "boost": s2p._hesuvi_boost_db(ch), "dest": s2p.channel_destination(ch),
            "fallback": sorted(s2p.link_permission_fallback_channels()),
            "stream": stream_mix.load_stream_mix(), "controls": stream_mix.stream_mix_controls(),
            "snapshot": s2p._read_output_setting_snapshot(),
            "spatial_channels": list(s2p.spatial_channels()),
            "ext": list(s2p._resolve_external_output(op["override"] or None)),
        }
    if k == "parse":
        p = Path(HOME) / op["path"]
        content = p.read_text() if p.exists() else ""
        ch = op["channel"]
        im, di = s2p._load_spatial_pct(ch)
        return {
            "outdated": s2p._conf_is_outdated(content), "bare": s2p._conf_has_bare_ladspa(content),
            "spatial_drift": s2p._hesuvi_conf_has_spatial_drift(content, im, di),
            "gain_drift": s2p._hesuvi_conf_has_gain_drift(content, s2p._load_channel_gains(ch)),
            "speakers_drift": s2p._hesuvi_conf_has_speakers_drift(content, ch),
            "restore": s2p._restore_missing_target(content, op["eqch"], op["target"]),
            "written": s2p._target_already_written(p), "layout": s2p._conf_layout(p),
            "pause_fixed": s2p._ensure_media_pause_on_idle(p),
        }
    if k == "boost_drift":
        return s2p._hesuvi_conf_has_boost_drift(op["content"], op["boost"])
    if k == "mark_fallback":
        return s2p.mark_link_permission_fallback(op["channel"])
    if k == "save_stream":
        return stream_mix.save_stream_mix_channel(op["channel"], op["volume"], op["muted"])
    if k == "backup":
        return H(str(s2p._backup_conf(Path(HOME) / op["path"])))
    raise ValueError(k)


def rand_op(env):
    k = R.choice(["eq"] * 10 + ["micro"] * 5 + ["hesuvi"] * 5 + ["bypass", "bypass_micro", "stream_mix", "sync_stream",
                  "check_fix", "check_fix", "check_fix", "ensure_eq", "ensure_eq", "regen_hesuvi", "virtual_sinks",
                  "hrir", "hrir_choice", "query", "query", "parse", "parse", "mark_fallback", "save_stream", "backup"])
    op = {"op": k}
    live = R.random() < 0.6
    if k == "eq":
        op.update(channel=R.choice(["game", "chat", "media", "aux", "output"]),
                  bands=bands_json(rand_bands()), macros=[rnum("macro") for _ in range(3)], boost=rnum("boost"),
                  smart=rand_smart(), override=R.choice(["", "", "", "LG TV", "alsa_output.custom"]),
                  out=None if live else R.choice([FC + "x.conf", FC + "sonar-chat-eq.conf", FC + "sonar-output-eq.conf"]))
        if R.random() < 0.1:
            op["bands"], op["macros"], op["boost"] = [], [0.0, 0.0, 0.0], 0.0
    elif k == "micro":
        nc, nr = rand_micro_dicts()
        op.update(bands=bands_json(rand_bands()), macros=[rnum("macro") for _ in range(3)], boost=rnum("boost"),
                  nc=nc, nr=nr, out=None if live else FC + "sonar-micro-eq.conf")
        if R.random() < 0.15:
            op["bands"], op["macros"], op["boost"] = [], [0.0, 0.0, 0.0], 0.0
            if R.random() < 0.5:
                op["nc"] = op["nr"] = None
    elif k == "hesuvi":
        op.update(im=R.choice([0, 50, 100, 33, 150, -10, 67]), di=R.choice([0, 50, 100, 1, 99, 120]),
                  channel=R.choice(["game", "media", "aux"]), out=None if live else "out/h.conf")
    elif k == "bypass":
        op.update(sink=R.choice(["effect_input.sonar-game-eq", "effect_input.sonar-output-eq", "sink"]),
                  target=R.choice(["", "alsa_output.x"]), channels=R.choice([2, 6, 8]),
                  position=R.choice(["FL FR", "FL FR FC LFE RL RR SL SR"]),
                  channel=R.choice(["", "game", "chat", "output", "media"]), owns=R.random() < 0.5)
    elif k == "stream_mix":
        op.update(out=None if live else "out/s.conf")
    elif k == "sync_stream":
        op.update(enabled=R.choice([None, True, False]))
    elif k == "regen_hesuvi":
        op.update(live=R.random() < 0.5, live_ok=R.random() < 0.5)
    elif k in ("hrir", "hrir_choice"):
        op.update(id=R.choice(["", "atmos", "dolby", "bogus"]))
    elif k == "query":
        op.update(channel=R.choice(["game", "media", "aux", "chat"]), override=R.choice(["", "LG TV"]))
    elif k == "parse":
        op.update(path=R.choice([FC + "sink-virtual-surround-7.1-hesuvi.conf", FC + "sink-virtual-surround-7.1-hesuvi-media.conf",
                                 FC + "sonar-game-eq.conf", FC + "sonar-chat-eq.conf", FC + "sonar-media-eq.conf",
                                 FC + "sonar-micro-eq.conf", FC + "sonar-output-eq.conf"]),
                  channel=R.choice(["game", "media", "aux"]), eqch=R.choice(["game", "chat", "output"]),
                  target=R.choice(["", "alsa_output.y"]))
    elif k == "mark_fallback":
        op.update(channel=R.choice(["game", "chat", "output"]))
    elif k == "save_stream":
        op.update(channel=R.choice(list(stream_mix.STREAM_CHANNELS) + ["nope"]), volume=R.choice([None, 0, 42, 100, 140]),
                  muted=R.choice([None, True, False]))
    elif k == "backup":
        op.update(path=R.choice([FC + "sonar-game-eq.conf", FC + "absent.conf"]))
    return op


def ret_json(x):
    return json.dumps(canon(x), indent=2)


cases = []
N = int(os.environ.get("PARITY_CASES", "900"))
try:
    for i in range(N):
        wipe()
        env = rand_env()
        install_env(env)
        rand_fixtures(env)
        install_env(env)
        before = snapshot()
        op = rand_op(env)
        ret = run_op(op)
        after = snapshot()
        cases.append({
            "env": go_env(), "op": op,
            "before": {k: H(v) for k, v in before.items()},
            "ret": H(ret_json(ret)),
            "after": {k: H(v) for k, v in after.items() if before.get(k) != v},
            "removed": sorted(k for k in before if k not in after),
        })
finally:
    shutil.rmtree(HOME, ignore_errors=True)

# Exhaustive numeric tables: the speaker-level fold coefficient (10 ** x) and
# the stream-mix cube for every value the inputs can take.
pow_table = [[g / 10, c, round(c * 10 ** ((g / 10) / 20.0), 4)] for g in range(-120, 61) for c in (1.0, 0.7071)]
cube_table = [[v, f"{stream_mix.stream_gain(v, False):.6f}"] for v in range(101)]
floats = [R.uniform(-1e3, 1e3) for _ in range(300)] + [10 ** R.uniform(-8, 20) for _ in range(300)] + \
    [0.1 * i for i in range(-50, 50)] + [x / 8 for x in range(-80, 80)] + [1e-05, 1e-04, 1e16, 1e15, 9999999999999998.0]
fmt_table = [[x, repr(x), f"{x:.1f}", f"{x:.2f}", f"{x:+.1f}", f"{x:.6f}", repr(round(x, 1)), repr(round(x, 2)), repr(round(x, 4))]
             for x in floats]

out = Path(__file__).parent / "parity.json.gz"
with gzip.open(out, "wt", encoding="utf-8") as f:
    json.dump({"cases": cases, "pow": pow_table, "cube": cube_table, "fmt": fmt_table}, f)
print(len(cases), "cases ->", out)
