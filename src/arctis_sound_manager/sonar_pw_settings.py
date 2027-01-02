# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""
sonar_pw_settings.py — Settings readers, channel/node name constants and small shared constants of the Sonar PipeWire generator.

Split out of sonar_to_pipewire.py (pure code move, no behaviour change). Names
are re-exported by sonar_to_pipewire so existing imports keep working. Nothing
here may depend on a name that tests monkeypatch on sonar_to_pipewire.
"""
from __future__ import annotations

import math
import re
from arctis_sound_manager.eq_types import EqBand, PARKED_FREQ
from pathlib import Path
from arctis_sound_manager.sonar_pw_hesuvi_graph import (
    _HESUVI_CHANNELS,
)
from arctis_sound_manager.sonar_pw_confparse import (
    _hesuvi_suffix,
)


def _load_spatial_pct(channel: str) -> tuple[int, int]:
    """Return the saved ``(immersion_pct, distance_pct)`` for *channel*.

    Reads the same per-channel files the GUI writes — sonar_spatial_audio.json
    (game) / sonar_spatial_audio_media.json (media). Missing or unparseable
    files fall back to the 50/50 default used everywhere else in this module.
    """
    suffix = "" if channel == "game" else f"_{channel}"
    path = Path.home() / ".config" / "arctis_manager" / f"sonar_spatial_audio{suffix}.json"
    try:
        import json as _json
        data = _json.loads(path.read_text()) if path.exists() else {}
        return int(data.get("immersion", 50)), int(data.get("distance", 50))
    except Exception:
        return 50, 50

# Per-channel virtual-speaker gain (Sonar's virtualSurroundChannels[].gain),
# applied on top of Immersion in each channel's gain{ch} node. Range kept
# narrow on the boost side: the stereo mixers sum up to eight convolvers and
# the output limiter is the only headroom stage.
CHANNEL_GAIN_MIN_DB = -12.0

CHANNEL_GAIN_MAX_DB = 6.0

def _load_channel_gains(channel: str) -> dict[str, float]:
    """Return the saved per-virtual-speaker gains (dB) for *channel*.

    Read from ``channel_gains`` in the same sonar_spatial_audio*.json the GUI
    writes; anything missing, unknown or unparseable reads as 0 dB, and every
    value is clamped to [CHANNEL_GAIN_MIN_DB, CHANNEL_GAIN_MAX_DB].
    """
    suffix = "" if channel == "game" else f"_{channel}"
    path = Path.home() / ".config" / "arctis_manager" / f"sonar_spatial_audio{suffix}.json"
    gains = {ch: 0.0 for ch in _HESUVI_CHANNELS}
    try:
        import json as _json
        data = _json.loads(path.read_text()) if path.exists() else {}
        saved = data.get("channel_gains") or {}
        if isinstance(saved, dict):
            for ch in _HESUVI_CHANNELS:
                try:
                    val = float(saved.get(ch, 0.0))
                except (TypeError, ValueError):
                    continue
                gains[ch] = round(max(CHANNEL_GAIN_MIN_DB, min(CHANNEL_GAIN_MAX_DB, val)), 1)
    except Exception:
        pass
    return gains

_SURROUND = "effect_input.virtual-surround-7.1-hesuvi"

# Per-channel HeSuVi chains (issue #169). Game keeps the historical, un-suffixed
# node/conf names so an existing install's Game chain is byte-identical and the
# #100/#88-sensitive path is untouched. Media gets its own parallel chain so the
# two channels can carry independent Immersion/Distance profiles (e.g. reverb on
# Game, none on Media) instead of sharing one shared chain fed by the Game JSON.
_SURROUND_MEDIA = "effect_input.virtual-surround-7.1-hesuvi-media"

# Game and Media always; Aux only when the user switched it on. Everything that
# used to spell ("game", "media") asks this instead — the hand-written list is
# how the Output EQ and the Media surround stage were forgotten by the
# duplicate-config cleanup for months (#205), and this file has a dozen of them.
_SPATIAL_BASE = ("game", "media")

def _streamer_mode_enabled() -> bool:
    """Whether Streamer mode (the independent OBS mix) is switched on.

    Read per call, like :func:`_aux_enabled`: the toggle flips while the
    daemon runs and the stale-config pass must follow it, not a cached value.
    """
    try:
        from arctis_sound_manager.settings import GeneralSettings
        return bool(GeneralSettings.read_from_file().streamer_mode)
    except Exception:  # noqa: BLE001
        return False

def _hesuvi_conf_name(channel: str) -> str:
    """Conf filename in ``filter-chain.conf.d`` for *channel*'s HeSuVi chain."""
    return f"sink-virtual-surround-7.1-hesuvi{_hesuvi_suffix(channel)}.conf"

def _hesuvi_output_node(channel: str) -> str:
    """The ``playback.props`` node.name — links OUT to the physical output."""
    return f"effect_output.virtual-surround-7.1-hesuvi{_hesuvi_suffix(channel)}"

# Bundled HRIR profile used when the user has not picked one, so the HeSuVi
# convolver always has a WAV to load and Spatial Audio is never silent (#100).
_DEFAULT_HRIR_ID = "atmos"

def _get_physical_out() -> str:
    """Return the ALSA output node name for the currently connected device, or ''.
    Back-compat: returns the game output (stereo PCM) or falls back to chat."""
    from arctis_sound_manager import device_state as _ds
    return _ds.get_physical_out()

def _get_device_name() -> str:
    """Return the short device name for the currently connected device, or ''."""
    from arctis_sound_manager import device_state as _ds
    return _ds.get_device_name()

_CHANNEL_CHANNELS: dict[str, int] = {
    "game":   8,
    "chat":   2,
    "media":  8,
    "aux":    8,
    "output": 8,
}

_CHANNEL_POSITION: dict[str, str] = {
    "game":   "FL FR FC LFE RL RR SL SR",
    "chat":   "FL FR",
    "media":  "FL FR FC LFE RL RR SL SR",
    "aux":    "FL FR FC LFE RL RR SL SR",
    "output": "FL FR FC LFE RL RR SL SR",
}

# Static channel targets; chat target is device-specific → use _get_physical_out()
_CHANNEL_TARGET: dict[str, str] = {
    "game":   _SURROUND,
    "media":  _SURROUND,
    # Same path as media: through the spatial stage, then to the headset.
    "aux":    _SURROUND,
    "output": "",
}

_EXT_OUTPUT_POSITIONS: dict[int, str] = {
    2: "FL FR",
    4: "FL FR RL RR",
    6: "FL FR FC LFE RL RR",
    8: "FL FR FC LFE RL RR SL SR",
}

def _read_external_output_setting() -> str:
    """Return the user's saved ``external_output_device`` (node.nick or name).

    Empty string when unset or unreadable, which means "auto-detect".
    """
    path = Path.home() / ".config" / "arctis_manager" / "settings" / "general_settings.yaml"
    try:
        from ruamel.yaml import YAML
        raw = YAML(typ="safe").load(path) or {}
    except Exception:
        return ""
    value = raw.get("external_output_device")
    return value if isinstance(value, str) else ""

# ── CHA-6: the setting is authoritative for the Output channel's target ──────
#
# The Output channel had two readers of "where does it go": the daemon's
# every-5s watchdog (ensure_physical_output_links → _get_configured_external_
# output, cheap — reads the target baked into sonar-output-eq.conf) and the
# repair path (ensure_sonar_eq_configs → _resolve_external_output, expensive —
# resolves the general_settings.yaml `external_output_device` setting against
# the live PipeWire graph). Nothing rewrote the conf when the setting changed
# through SetSetting over D-Bus, a hand-edit, a config restore, a settings
# sync or a package upgrade, so the two could sit diverged indefinitely — the
# watchdog kept enforcing a link to whatever the conf said, not what the
# setting said, until some unrelated escalation happened to call
# ensure_sonar_eq_configs() and silently "fixed" it with no user action.
#
# Fix: the setting is the single owner. This snapshot records which raw
# setting value produced the conf currently on disk, written every time
# generate_sonar_eq_conf("output", ...) actually resolves one. Comparing the
# CURRENT setting against the snapshot is a cheap YAML read — no pulsectl —
# so _get_configured_external_output() can do it on every watchdog tick
# without paying the round-trip _resolve_external_output() itself warns
# about. Only on an actual mismatch does it pay that cost once, to reconcile
# and refresh the snapshot; every following tick is cheap again.
def _output_setting_snapshot_path() -> Path:
    # Resolved at call time, not import time (like _read_external_output_setting
    # itself), so tests that redirect Path.home() see it move too.
    return Path.home() / ".config" / "arctis_manager" / ".sonar_output_setting_snapshot"

def _read_output_setting_snapshot() -> str:
    """Raw ``external_output_device`` value the on-disk conf was last built
    for, or ``""`` if never recorded — the same "unset" sentinel
    :func:`_read_external_output_setting` itself returns, so an install that
    has never set an explicit output device never reports a spurious
    mismatch (both sides read as "").
    """
    try:
        return _output_setting_snapshot_path().read_text().strip()
    except OSError:
        return ""

# Macro slider filter parameters (estimations from visual captures)
_MACRO_PARAMS = {
    "basses": {"freq": 80.0,   "q": 0.50},
    "voix":   {"freq": 2000.0, "q": 0.60},
    "aigus":  {"freq": 9000.0, "q": 0.80},
}

_SMART_PRESETS: dict[str, dict] = {
    "quiet":    {"threshold": -27.0, "ratio": 6.0, "makeup": 4.0,
                 "attack": 5.0,  "release": 200.0, "knee": 8.0},
    "balanced": {"threshold": -18.0, "ratio": 4.0, "makeup": 8.0,
                 "attack": 10.0, "release": 200.0, "knee": 6.0},
    "loud":     {"threshold": -9.0,  "ratio": 3.0, "makeup": 12.0,
                 "attack": 15.0, "release": 300.0, "knee": 4.0},
}

# Real domains a band literal can take, matching what the UI itself already
# clamps to (gui/eq_curve_widget.py: _FREQ_RANGE, _GAIN_RANGE, and the Q
# spinbox clamp at :420/:617) — not invented here, read off the one place a
# user can actually move these numbers.
_BAND_FREQ_RANGE = (20.0, 20000.0)

_BAND_Q_RANGE = (0.1, 10.0)

_BAND_GAIN_RANGE = (-12.0, 12.0)

def _clamp_finite(value: float, lo: float, hi: float, default: float) -> float:
    """Clamp *value* into ``[lo, hi]``; fall back to *default* when not finite.

    CHA-10: presets are shared third-party content (the import dialog, the
    asm-presets feature), and Python's ``json`` module happily parses
    ``Infinity``/``NaN`` literals and turns ``1e400`` into ``inf``. Nothing
    downstream validated a band's numbers before they were formatted with a
    bare ``str()`` into the filter-chain conf, so PipeWire would get
    ``Freq = inf`` / ``Gain = nan`` with no diagnostic at all. This is the
    single point every band literal passes through on the way into the conf
    text (:func:`_node_block`), so it catches every producer — GUI curve
    edits, macro sliders, imported presets, hardware EQ import — regardless
    of which one let a non-finite or out-of-range value through.
    """
    if not math.isfinite(value):
        return default
    return max(lo, min(hi, value))

def _node_block(name: str, label: str, freq: float, q: float, gain: float) -> str:
    if label == "linear":
        # bandPassPeakQ's gain stage: Out = In * Mult, Mult = the band's Q.
        mult = _clamp_finite(q, *_BAND_Q_RANGE, 1.0)
        return (
            f"                    {{ type = builtin  name = {name}  label = linear\n"
            f"                      control = {{ Mult = {mult}  Add = 0.0 }} }}"
        )
    if freq != PARKED_FREQ.get(label):
        freq = _clamp_finite(freq, *_BAND_FREQ_RANGE, 1000.0)
    q = _clamp_finite(q, *_BAND_Q_RANGE, 0.7071)
    gain = _clamp_finite(gain, *_BAND_GAIN_RANGE, 0.0)
    return (
        f"                    {{ type = builtin  name = {name}  label = {label}\n"
        f"                      control = {{ Freq = {freq}  Q = {q}  Gain = {gain} }} }}"
    )

def _is_active(band: EqBand) -> bool:
    """A band that shapes the sound: enabled, and not Sonar's byPass type."""
    return band.enabled and band.type != "byPass"

def _link(out: str, inp: str) -> str:
    return f'                    {{ output = "{out}:Out"  input = "{inp}:In" }}'

_VIRTUAL_SINKS = [
    {"desc": "Game",  "capture": "Arctis_Game",  "playback": "Arctis_Game_sink_out",
     "sonar_target": "effect_input.sonar-game-eq",  "role": "game"},
    {"desc": "Chat",  "capture": "Arctis_Chat",  "playback": "Arctis_Chat_sink_out",
     "sonar_target": "effect_input.sonar-chat-eq",  "role": "chat"},
    {"desc": "Media", "capture": "Arctis_Media", "playback": "Arctis_Media_sink_out",
     "sonar_target": "effect_input.sonar-media-eq", "role": "game"},
]

# The playback.props block of a generated conf, captured so a repair can look
# inside it alone.
_PLAYBACK_BLOCK_RE = re.compile(r"playback\.props\s*=\s*\{(.*?)\n\s*\}", re.DOTALL)

# ── Auto Spatial Audio: source dwell ─────────────────────────────────────────
# A single watchdog snapshot is not proof of surround content: a Cloudflare
# challenge page can open an 8-channel audio context for a few seconds while
# it checks the browser. Acting on that tick moved the whole channel to HeSuVi
# and back. Require the source to persist before turning spatial on; stereo
# still releases immediately, as before.
_AUTO_SPATIAL_ENGAGE_S = 10.0  # 2 watchdog ticks at 5 s

def _spatial_now() -> float:
    """Monotonic clock for the Auto Spatial Audio dwell (patchable in tests)."""
    import time
    return time.monotonic()

_HESUVI_OUTPUT_NAME = "effect_output.virtual-surround-7.1-hesuvi"

_HESUVI_OUTPUT_NAME_MEDIA = "effect_output.virtual-surround-7.1-hesuvi-media"

_CHAT_OUTPUT_NAME = "effect_output.sonar-chat-eq"

_OUTPUT_EQ_OUTPUT_NAME = "effect_output.sonar-output-eq"

_CONF_TARGET_RE = re.compile(r'node\.target\s*=\s*"([^"]*)"')

# How long the Output channel's last hop tolerates its configured external
# sink being absent from the graph before falling back to the headset (SD-1).
# The watchdog ticks every 5 s (see _note_output_fallback's docstring below),
# so this spans at least two ticks — a single missed enumeration right after
# boot (a TV still waking from standby, hotplug settling) must not trigger
# the fallback on its own, only a sink that stays absent across several
# ticks in a row. Long enough to ride out that startup settling window,
# short enough that a genuinely unplugged/off display doesn't leave the
# Output channel silently dead for an uncomfortable amount of time (#246).
_OUTPUT_FALLBACK_GRACE_S = 10.0

_MICRO_CAPTURE_NAME = "effect_input.sonar-micro-eq"

def _get_micro_input_source_setting() -> str:
    """Return the configured ``micro_input_source`` general setting.

    Defaults to ``"__auto__"`` (issue #127 behaviour) when the settings file
    doesn't have the key yet (older config, or a fresh install) or is empty.
    Lazy-imported to avoid a settings.py <-> sonar_to_pipewire.py import cycle.
    """
    from arctis_sound_manager.settings import GeneralSettings

    value = getattr(GeneralSettings.read_from_file(), 'micro_input_source', None)
    return value or "__auto__"
