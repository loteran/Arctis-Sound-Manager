# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""
sonar_page.py — Full Sonar mode UI: Game / Chat / Micro tabs.

Each tab contains:
  - PresetBar    (active preset + search + 9 favorite slots)
  - EqCurveWidget (interactive parametric EQ)
  - MacroSliders  (Basses / Voix / Aigus)

Changes are applied to PipeWire filter-chain via sonar_to_pipewire.py.
"""
from __future__ import annotations

import json
import math
import subprocess
from pathlib import Path

from arctis_sound_manager import service_control as sc
from arctis_sound_manager.gui.qt_widgets.no_wheel_slider import NoWheelSlider
from arctis_sound_manager.gui.channel_output_selector import ChannelOutputSelector
from arctis_sound_manager.gui.output_selector import OutputSelector
from arctis_sound_manager.gui.search_pick_dialog import SearchPickDialog
from arctis_sound_manager.gui.settings_widget import QSettingsWidget
from arctis_sound_manager.i18n import I18n

from PySide6.QtCore import QSize, QThread, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QSizePolicy,
    QTabWidget,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from arctis_sound_manager.eq_types import EqBand
from arctis_sound_manager.gui.eq_curve_widget import EqCurveWidget

_IMAGES_DIR = Path(__file__).parent / "images"

def _t(key: str) -> str:
    return I18n.translate("ui", key)


def _svg_icon(svg_name: str, color: str, size: int = 20) -> QIcon:
    """Load an SVG from images dir, replace stroke color, return QIcon."""
    svg_data = (_IMAGES_DIR / svg_name).read_text(encoding="utf-8")
    svg_data = svg_data.replace('stroke="currentColor"', f'stroke="{color}"')
    pixmap = QPixmap(size, size)
    pixmap.fill(QColor(0, 0, 0, 0))
    renderer = QSvgRenderer(svg_data.encode("utf-8"))
    if renderer.isValid():
        painter = QPainter(pixmap)
        renderer.render(painter)
        painter.end()
    return QIcon(pixmap)


# The page scrolls under the pointer; a slider takes the wheel once clicked.
_NoWheelSlider = NoWheelSlider
from arctis_sound_manager.gui.qt_widgets.no_wheel_combo import NoWheelComboBox
from arctis_sound_manager.gui.qt_widgets.q_toggle import QToggle
from arctis_sound_manager.system_deps_checker import _find_ladspa_plugin
import arctis_sound_manager.gui.theme as _theme
from arctis_sound_manager.gui.theme import (
    ACCENT,
    BG_BUTTON,
    BG_BUTTON_HOVER,
    BG_CARD,
    BG_MAIN,
    BORDER,
    TEXT_PRIMARY,
    TEXT_SECONDARY,
)
from arctis_sound_manager.stream_guard import GuardConfig
from arctis_sound_manager.stream_guard import load_config as load_guard_config
from arctis_sound_manager.stream_guard import save_config as save_guard_config
from arctis_sound_manager.sonar_to_pipewire import (
    _MACRO_PARAMS as MACRO_PARAMS,
    CHANNEL_GAIN_MAX_DB,
    CHANNEL_GAIN_MIN_DB,
    check_and_fix_stale_configs,
    diff_filter_conf,
    ensure_filter_chain_healthy,
    generate_sonar_eq_conf,
    generate_sonar_micro_conf,
    is_filter_chain_safe_mode_armed,
)

# ── Paths ─────────────────────────────────────────────────────────────────────

_CFG          = Path.home() / ".config" / "arctis_manager"
_PRESETS_DIR  = _CFG / "sonar_presets"
# SteelSeries presets pulled by preset_sync. Read like the bundled ones and
# deliberately NOT like _PRESETS_DIR: everything in that folder is treated as
# the user's own work — sorted first, painted in the accent colour, offered a
# rename and a delete. A synced preset is none of those things, and deleting
# one only makes it come back on the next sync.
_SYNCED_DIR   = _CFG / "sonar_presets_synced"
# Presets imported from loteran.github.io/asm-presets.
_COMMUNITY_DIR = _CFG / "sonar_presets_community"

# Where a preset comes from is the one thing its name cannot tell you, so the
# list says it in colour:
#   SteelSeries (bundled or synced) — default text, no tint
#   the user's own                  — ACCENT
#   community (asm-presets)         — the teal below
# That teal is the accent of loteran.github.io/asm-presets itself (its
# `--accent` custom property), so a preset carries the colour of the site it was
# shared on. Fixed rather than themed for that reason — it identifies an origin,
# not a state, and has to stay legible on all five palettes.
COMMUNITY_COLOR = "#22D3B4"
_RAW_DIR      = Path(__file__).parent / "presets"

_CHANNEL_TAG  = {"game": "[Game]", "media": "[Game]", "aux": "[Game]",
                 "chat": "[Chat]", "micro": "[Mic]", "output": "[Game]"}
_FAV_ROW_SIZE = 9   # slots per row before wrapping to a new row
_APPLY_DELAY  = 600   # ms debounce before restarting filter-chain
# Curve edits ride the live-apply path (a handful of pw-cli set-param calls,
# no restart) and only land when the drag ends, so they get a much shorter
# debounce — long enough to coalesce a burst of inspector edits, short enough
# that the curve you drew is what you hear.
_BAND_APPLY_DELAY = 120
# Spatial sliders: the daemon sets gain stages and the reverb mix on the
# running HeSuVi chain (no restart), so a short settle is enough.
_SPATIAL_APPLY_DELAY = 300

# ── Preset I/O ────────────────────────────────────────────────────────────────

# Real domains a band value can take, matching what the interactive EQ curve
# itself clamps to (eq_curve_widget.py: _FREQ_RANGE, _GAIN_RANGE, and the Q
# spinbox clamp at :420/:617) rather than an invented range.
_PRESET_FREQ_RANGE = (20.0, 20000.0)
_PRESET_Q_RANGE = (0.1, 10.0)
_PRESET_GAIN_RANGE = (-12.0, 12.0)


def _clamp_preset_value(value: float, lo: float, hi: float, default: float) -> float:
    """Clamp a value parsed from preset JSON into ``[lo, hi]``; *default* when
    it is not finite (CHA-10).

    Presets are shared, third-party content — the import dialog and the
    asm-presets feature both feed arbitrary JSON here — and Python's ``json``
    module accepts ``Infinity``/``NaN`` literals by default and turns
    ``1e400`` into ``inf``. Nothing downstream of this parse validated a
    band's numbers before they reached the filter-chain conf, so reject
    non-finite values at this boundary, once, before an ``EqBand`` is even
    constructed.
    """
    if not math.isfinite(value):
        return default
    return max(lo, min(hi, value))


def _parse_preset_data(data: dict) -> list[EqBand]:
    payload = data.get("data", data)  # GG 113+ wraps settings in a "data" key
    eq = payload.get("parametricEQ", {})
    indexed = sorted(
        ((int(k[6:]), v) for k, v in eq.items()
         if k.startswith("filter") and k[6:].isdigit()),
        key=lambda x: x[0],
    )
    bands: list[EqBand] = []
    for _, f in indexed:
        try:
            freq = float(f.get("frequency", 1000))
        except (TypeError, ValueError):
            freq = 1000.0
        try:
            gain = float(f.get("gain", 0))
        except (TypeError, ValueError):
            gain = 0.0
        try:
            q = float(f.get("qFactor", 0.707))
        except (TypeError, ValueError):
            q = 0.707
        bands.append(EqBand(
            freq=_clamp_preset_value(freq, *_PRESET_FREQ_RANGE, 1000.0),
            gain=_clamp_preset_value(gain, *_PRESET_GAIN_RANGE, 0.0),
            q=_clamp_preset_value(q, *_PRESET_Q_RANGE, 0.707),
            type=f.get("type", "peakingEQ"),
            enabled=bool(f.get("enabled", True)),
        ))
    return bands


# Sonar's capture settings (BaseCaptureConfig) → the micro tab's own state
# keys. volumeStabilizerState is what the Compressor card stands for.
_PRESET_MICRO_KEYS = {
    "noiseCancelingState":       "noiseCanceling",
    "noiseReductionState":       "bgReduction",
    "impactNoiseReductionState": "impactReduction",
    "noiseGateState":            "noiseGate",
    "volumeStabilizerState":     "compressor",
}


def _parse_preset_micro_processing(data: dict) -> dict:
    """The micro processing a Sonar preset carries, in _MICRO_PROC_DEFAULTS'
    shape — only the keys the preset sets, so an ASM preset (which has none)
    leaves the user's processing alone.

    Sonar applies it this way (CaptureConfigSettings.Apply): ClearCast on
    turns background and impact reduction off, whatever the preset says.
    """
    payload = data.get("data", data)
    out: dict = {}
    for sonar_key, key in _PRESET_MICRO_KEYS.items():
        state = payload.get(sonar_key)
        if not isinstance(state, dict):
            continue
        entry: dict = {"enabled": bool(state.get("enabled", False))}
        try:
            value = float(state.get("value"))
        except (TypeError, ValueError):
            value = None
        if value is not None:
            lo, hi = (-60.0, -10.0) if key == "noiseGate" else (0.0, 1.0)
            entry["value"] = _clamp_preset_value(value, lo, hi, lo)
        out[key] = entry
    auto = payload.get("automaticNoiseGateState")
    if "noiseGate" in out and isinstance(auto, dict):
        out["noiseGate"]["auto"] = bool(auto.get("enabled", False))
    if out.get("noiseCanceling", {}).get("enabled"):
        for key in ("bgReduction", "impactReduction"):
            if key in out:
                out[key]["enabled"] = False
    return out


def _parse_preset(path: Path) -> list[EqBand]:
    return _parse_preset_data(json.loads(path.read_text()))


def _list_presets(channel: str) -> dict[str, Path]:
    """Return {preset_name: path} for all presets matching the channel tag."""
    # The module's folders, so tests patching them still steer the listing.
    from arctis_sound_manager.sonar_preset_files import list_preset_files
    return list_preset_files(channel, (_RAW_DIR, _PRESETS_DIR, _COMMUNITY_DIR, _SYNCED_DIR))


def _load_favorites(channel: str) -> list[str]:
    f = _CFG / f".sonar_favorites_{channel}.json"
    if f.exists():
        try:
            return json.loads(f.read_text())
        except Exception:
            pass
    return []


def _save_favorites(channel: str, names: list[str]) -> None:
    _CFG.mkdir(parents=True, exist_ok=True)
    (_CFG / f".sonar_favorites_{channel}.json").write_text(json.dumps(names))


def _active_preset_name(channel: str) -> str:
    f = _CFG / f".sonar_preset_{channel}"
    return f.read_text().strip() if f.exists() else "Flat"


def _set_active_preset(channel: str, name: str) -> None:
    _CFG.mkdir(parents=True, exist_ok=True)
    (_CFG / f".sonar_preset_{channel}").write_text(name)


_SPATIAL_FILE = _CFG / "sonar_spatial_audio.json"
_SPATIAL_DEFAULTS: dict = {
    "enabled": True,
    "auto": False,           # surround sources only (5.1/7.1); off = Sonar's way
    "mode": "headphones",    # "headphones" | "speakers"
    "immersion": 50,         # 0–100, pending USB
    "distance": 50,          # 0–100, pending USB
    # Per-virtual-speaker gain in dB (Sonar's virtualSurroundChannels gain),
    # absent = 0 dB everywhere. Read back by the daemon in
    # sonar_to_pipewire._load_channel_gains.
}

# Virtual speakers drawn around the head, with Sonar's default azimuths
# (degrees, 0 = straight ahead, positive = to the left). LFE is not drawn,
# as in Sonar: it has no direction, and its gain stays at 0 dB.
_SPATIAL_SPEAKERS: tuple[tuple[str, float], ...] = (
    ("FC", 0.0), ("FL", 30.0), ("FR", -30.0),
    ("SL", 90.0), ("SR", -90.0), ("RL", 150.0), ("RR", -150.0),
)


def _spatial_file_for_channel(channel: str = "game") -> Path:
    suffix = "" if channel == "game" else f"_{channel}"
    return Path.home() / ".config" / "arctis_manager" / f"sonar_spatial_audio{suffix}.json"


def _load_spatial_audio(channel: str = "game") -> dict:
    f = _spatial_file_for_channel(channel)
    if f.exists():
        try:
            d = json.loads(f.read_text())
            return {**_SPATIAL_DEFAULTS, **d}
        except Exception:
            pass
    return dict(_SPATIAL_DEFAULTS)


def _save_spatial_audio(state: dict, channel: str = "game") -> None:
    _CFG.mkdir(parents=True, exist_ok=True)
    _spatial_file_for_channel(channel).write_text(json.dumps(state, indent=2))


# Spatial "tuning" = what a preset may carry: Immersion, Distance and the
# speaker levels. The on/off switch and "only for surround sources" are
# listening choices and stay common to every preset.
_SPATIAL_TUNING_KEYS = ("immersion", "distance", "channel_gains")


def _spatial_tuning(state: dict) -> dict:
    """The tuning part of a Spatial state, deep-copied and always complete:
    a missing key reads as its default, so applying a tuning saved before the
    speaker levels existed still puts every level back to 0 dB."""
    return {
        "immersion": state.get("immersion", _SPATIAL_DEFAULTS["immersion"]),
        "distance": state.get("distance", _SPATIAL_DEFAULTS["distance"]),
        "channel_gains": dict(state.get("channel_gains") or {}),
    }


def _spatial_tuning_file(channel: str = "game") -> Path:
    suffix = "" if channel == "game" else f"_{channel}"
    return Path.home() / ".config" / "arctis_manager" / f"sonar_spatial_tuning{suffix}.json"


def _load_spatial_tuning_store(channel: str = "game") -> dict:
    """``{"default": tuning | None, "presets": {key: tuning}}`` for *channel*.

    "default" is the tuning every preset without its own gets ("Save for all
    presets"); "presets" holds the ones saved "for this preset".
    """
    store: dict = {"default": None, "presets": {}}
    f = _spatial_tuning_file(channel)
    if channel == "aux" and not f.exists():
        # Aux used to share Media's file: take over what was saved for its
        # presets there, but not Media's common tuning (#499).
        shared = _load_spatial_tuning_store("media")["presets"]
        store["presets"] = {k: v for k, v in shared.items() if k.startswith("aux/")}
        return store
    try:
        data = json.loads(f.read_text()) if f.exists() else {}
    except Exception:
        data = {}
    if isinstance(data.get("default"), dict):
        store["default"] = data["default"]
    if isinstance(data.get("presets"), dict):
        store["presets"] = {k: v for k, v in data["presets"].items() if isinstance(v, dict)}
    return store


def _save_spatial_tuning_store(store: dict, channel: str = "game") -> None:
    _CFG.mkdir(parents=True, exist_ok=True)
    _spatial_tuning_file(channel).write_text(json.dumps(store, indent=2, ensure_ascii=False))


def _spatial_preset_key(sonar_channel: str, preset: str) -> str:
    # The channel stays in the key from when Media and Aux shared one file.
    return f"{sonar_channel}/{preset}"


def _resolve_spatial_tuning(store: dict, key: str, legacy: dict | None) -> tuple[dict | None, str]:
    """The tuning a preset gets, and where it came from.

    Its own ("preset"), else the Spatial block a user preset was saved with
    before per-preset tuning existed ("legacy"), else the common one
    ("default"). ``(None, "none")`` when there is nothing to apply.
    """
    own = store["presets"].get(key)
    if own:
        return _spatial_tuning(own), "preset"
    if legacy and any(k in legacy for k in _SPATIAL_TUNING_KEYS):
        return _spatial_tuning(legacy), "legacy"
    if store.get("default"):
        return _spatial_tuning(store["default"]), "default"
    return None, "none"


def _preset_path(name: str, tag: str) -> Path:
    """The file a user preset called *name* lives in.

    A "/" in the name used to be read as a folder, so saving a preset named
    like GG's "Content/Media/Talking" crashed (#391). It becomes U+2215
    (DIVISION SLASH), which looks the same in the preset list; every save,
    lookup and delete goes through here, so they all agree on the file.
    """
    safe = name.replace("/", "\u2215").replace("\0", "")
    return _PRESETS_DIR / f"{safe} {tag}.json"


def _strip_preset_spatial_tuning(channel: str, name: str) -> None:
    """Drop the tuning keys from a user preset's saved Spatial block, so a
    "forget" or "save for all" is not undone by that file on the next load."""
    tag = _CHANNEL_TAG.get(channel, "[Game]")
    path = _preset_path(name, tag)
    if not path.exists():
        return
    try:
        data = json.loads(path.read_text())
        spatial = (data.get("settings") or {}).get("spatial")
        if not isinstance(spatial, dict) or not any(k in spatial for k in _SPATIAL_TUNING_KEYS):
            return
        for k in _SPATIAL_TUNING_KEYS:
            spatial.pop(k, None)
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False))
    except Exception:
        pass


def _spatial_channel_for(sonar_channel: str) -> str | None:
    """The Spatial state file a Sonar channel uses, None without Spatial Audio."""
    return sonar_channel if sonar_channel in ("game", "media", "aux") else None


def apply_preset_spatial_tuning(sonar_channel: str, preset: str) -> bool:
    """Write the tuning *preset* should get into the Spatial state file.

    For appliers that switch presets without the Sonar page (the tray, the
    automatic game preset). Returns True when the file changed, in which case
    the caller asks the daemon to apply it.
    """
    sp_channel = _spatial_channel_for(sonar_channel)
    if sp_channel is None:
        return False
    legacy = None
    path = _list_presets(sonar_channel).get(preset)
    if path is not None:
        try:
            legacy = (json.loads(path.read_text()).get("settings") or {}).get("spatial")
        except Exception:
            legacy = None
    store = _load_spatial_tuning_store(sp_channel)
    tuning, _src = _resolve_spatial_tuning(
        store, _spatial_preset_key(sonar_channel, preset),
        legacy if isinstance(legacy, dict) else None)
    state = _load_spatial_audio(sp_channel)
    if not tuning or tuning == _spatial_tuning(state):
        return False
    state.update(tuning)
    _save_spatial_audio(state, sp_channel)
    return True


def _load_macro(channel: str) -> dict[str, float]:
    f = _CFG / f"sonar_macro_{channel}.json"
    if f.exists():
        try:
            return json.loads(f.read_text())
        except Exception:
            pass
    return {"basses": 0.0, "voix": 0.0, "aigus": 0.0}


def _save_macro(channel: str, values: dict[str, float]) -> None:
    _CFG.mkdir(parents=True, exist_ok=True)
    (_CFG / f"sonar_macro_{channel}.json").write_text(json.dumps(values))


def _save_custom_preset(channel: str, name: str, bands: list,
                        macros: dict | None = None,
                        settings: dict | None = None) -> Path:
    """Save current EQ bands (and optionally macro values) as a custom preset JSON."""
    tag = _CHANNEL_TAG.get(channel, "[Game]")
    _PRESETS_DIR.mkdir(parents=True, exist_ok=True)
    preset_data: dict = {
        "parametricEQ": {
            f"filter{i+1}": {
                "enabled": b.enabled,
                "qFactor": round(b.q, 4),
                "frequency": round(b.freq, 2),
                "gain": round(b.gain, 4),
                "type": b.type,
            }
            for i, b in enumerate(bands)
        }
    }
    if macros:
        preset_data["macros"] = {k: round(float(v), 2) for k, v in macros.items()}
    if settings:
        preset_data["settings"] = settings
    path = _preset_path(name, tag)
    path.write_text(json.dumps(preset_data, indent=2, ensure_ascii=False))
    return path


def _read_preset_macros(path: Path) -> dict[str, float] | None:
    """Return the macros dict from a preset JSON, or None if absent."""
    try:
        return json.loads(path.read_text()).get("macros") or None
    except Exception:
        return None


def _is_custom_preset(channel: str, name: str) -> bool:
    tag = _CHANNEL_TAG.get(channel, "[Game]")
    return _preset_path(name, tag).exists()


def _delete_custom_preset(channel: str, name: str) -> bool:
    tag = _CHANNEL_TAG.get(channel, "[Game]")
    path = _preset_path(name, tag)
    if path.exists():
        path.unlink()
        return True
    return False


# ── Apply worker ──────────────────────────────────────────────────────────────

class _ApplyWorker(QThread):
    done = Signal(bool)

    # Minimum interval between filter-chain restarts (seconds).
    # Rapid restarts can lock up the USB ALSA driver.
    _MIN_RESTART_INTERVAL = 2.0
    _last_restart: float = 0.0

    def __init__(self, channel: str, bands: list[EqBand],
                 basses: float, voix: float, aigus: float,
                 target_override: str | None = None):
        super().__init__()
        self._channel = channel
        self._bands   = bands
        self._basses  = basses
        self._voix    = voix
        self._aigus   = aigus
        self._target_override = target_override

    # ── helpers ────────────────────────────────────────────────────────────
    @staticmethod
    def _wait_for_node(node_name: str, timeout_ms: int = 5000) -> bool:
        """Poll pw-cli until *node_name* appears (or timeout)."""
        import time
        deadline = time.monotonic() + timeout_ms / 1000.0
        while time.monotonic() < deadline:
            try:
                r = subprocess.run(
                    ["pw-cli", "list-objects", "Node"],
                    capture_output=True, text=True, timeout=2,
                )
                if node_name in r.stdout:
                    return True
            except Exception:
                pass
            time.sleep(0.15)
        return False

    # ── stream snapshot helpers ──────────────────────────────────────────

    @staticmethod
    def _snapshot_source_outputs(log) -> list[str]:
        """Return list of source-output IDs before restart."""
        try:
            r = subprocess.run(
                ["pactl", "list", "source-outputs", "short"],
                capture_output=True, text=True, timeout=3,
            )
            return [line.split()[0] for line in r.stdout.splitlines() if line.strip()]
        except Exception as e:
            log.warning("Could not snapshot source-outputs: %s", e)
            return []

    @staticmethod
    def _find_pactl_index(name: str, kind: str, log) -> str | None:
        """Find the pactl numeric index of a sink or source by node name."""
        cmd = "sinks" if kind == "sink" else "sources"
        try:
            r = subprocess.run(
                ["pactl", "list", cmd, "short"],
                capture_output=True, text=True, timeout=3,
            )
            for line in r.stdout.splitlines():
                if name in line:
                    return line.split()[0]
        except Exception as e:
            log.warning("Could not list %s: %s", cmd, e)
        return None

    @staticmethod
    def _move_streams_with_retry(
        stream_ids: list[str], target_idx: str,
        kind: str, log, retries: int = 3,
    ) -> None:
        """Move sink-inputs or source-outputs to target, with retry."""
        import time
        cmd = "move-sink-input" if kind == "sink" else "move-source-output"
        for sid in stream_ids:
            for attempt in range(retries):
                r = subprocess.run(
                    ["pactl", cmd, sid, target_idx],
                    capture_output=True, text=True, check=False, timeout=3,
                )
                if r.returncode == 0:
                    break
                if attempt < retries - 1:
                    time.sleep(0.3 * (attempt + 1))
                else:
                    log.warning("Failed to %s %s → %s after %d attempts: %s",
                                cmd, sid, target_idx, retries, r.stderr.strip())

    # ── main ───────────────────────────────────────────────────────────────
    def run(self):
        import json as _json
        import logging
        log = logging.getLogger(__name__)
        try:
            try:
                boost_state = _load_boost()
                boost_db = boost_state.get("db", 0.0) if boost_state.get("enabled") else 0.0
            except Exception as e:
                log.warning("boost load failed: %s — using default", e)
                boost_db = 0.0
            try:
                smart_state = _load_smart_volume()
            except Exception as e:
                log.warning("smart_volume load failed: %s — using default", e)
                smart_state = {"enabled": False, "level": 0.0, "loudness": "balanced"}

            # ── Guard: read existing conf before regenerating (1c) ───────────
            _conf_dir = Path.home() / ".config" / "pipewire" / "filter-chain.conf.d"
            _eq_conf_path = _conf_dir / (
                "sonar-micro-eq.conf" if self._channel == "micro"
                else f"sonar-{self._channel}-eq.conf"
            )
            _old_eq_conf = _eq_conf_path.read_text() if _eq_conf_path.exists() else None

            if self._channel == "micro":
                micro_proc = _load_micro_proc()
                _new_eq_conf = generate_sonar_micro_conf(
                    self._bands, self._basses, self._voix, self._aigus,
                    boost_db=boost_db,
                    noise_canceling=micro_proc.get("noiseCanceling"),
                    noise_reduction=micro_proc,
                )
            elif self._channel == "output" and _load_output_passthrough():
                # Output passthrough: send audio to the external sink as-is, no
                # EQ. Empty bands + zero macros/boost → generate_sonar_eq_conf
                # emits a plain copy at the sink's native channel count (2.0–7.1).
                _new_eq_conf = generate_sonar_eq_conf(
                    "output", [], 0.0, 0.0, 0.0,
                    boost_db=0.0,
                    smart_volume=None,
                    target_override=self._target_override,
                )
            else:
                if self._channel == "game":
                    spatial = _load_spatial_audio("game")["enabled"]
                elif self._channel in ("media", "aux"):
                    spatial = _load_spatial_audio(self._channel)["enabled"]
                else:
                    spatial = True
                _new_eq_conf = generate_sonar_eq_conf(
                    self._channel, self._bands,
                    self._basses, self._voix, self._aigus,
                    spatial_audio=spatial if self._channel == "game" else True,
                    media_spatial_audio=spatial if self._channel in ("media", "aux") else True,
                    boost_db=boost_db,
                    smart_volume=smart_state,
                    target_override=self._target_override,
                )


            # ── HeSuVi (Spatial Audio) is owned by the DAEMON, not here (#169) ──
            # generate_hesuvi_conf() can only write in a process where a device
            # is registered (device_state) — and that's the daemon, never this
            # GUI process. Calling it here therefore always no-ops, which is why
            # Immersion/Distance slider moves used to be dead. SonarPage now
            # sends the daemon a debounced ApplySpatialAudio D-Bus call, which
            # regenerates the per-channel HeSuVi chains and restarts the
            # filter-chain only when they changed. So from the EQ worker's point
            # of view HeSuVi never changes: a Spatial Audio toggle produces a
            # byte-identical EQ conf and is applied purely by moving the
            # EQ→{HeSuVi,physical} link below — no restart, no #100/#88 exposure.
            _hesuvi_unchanged = True

            # ── Guard: skip filter-chain restart if nothing changed on disk ──
            if _old_eq_conf is not None and _new_eq_conf == _old_eq_conf and _hesuvi_unchanged:
                log.debug(
                    "_ApplyWorker: conf unchanged for channel=%s — skipping restart",
                    self._channel,
                )
                if self._channel in ("game", "media", "aux"):
                    # Phase 3 (issue #100/#88): the conf itself never encodes
                    # the Spatial Audio routing decision anymore (see
                    # generate_sonar_eq_conf's docstring) — a toggle alone
                    # produces a byte-identical conf and lands exactly here.
                    # ensure_spatial_eq_links() is what actually moves the
                    # EQ→target link, with no restart.
                    from arctis_sound_manager.sonar_to_pipewire import ensure_spatial_eq_links
                    ensure_spatial_eq_links((self._channel,))
                self.done.emit(True)
                return

            # ── Live-apply path (Phase 2, issue #100/#88) ────────────────────
            # generate_sonar_eq_conf()/generate_sonar_micro_conf() above have
            # already written the new conf to disk. If it differs from the
            # old one ONLY in Freq/Q/Gain control literals — the common case
            # for macro/boost/band-gain edits now that macro and boost nodes
            # are always present in the graph (Phase 1) — push the changed
            # values straight to the running filter-chain via pw-cli
            # set-param instead of restarting the service. This sidesteps the
            # SIGTERM-during-DSP race that SEGVs filter-chain on PipeWire
            # 1.6.7 (coredump, issue #100). diff_filter_conf() also covers
            # micro: it safely returns None (forcing the full restart path)
            # the moment a noise-processing toggle changes the LADSPA chain,
            # so this is not limited to game/chat/media/output.
            if _old_eq_conf is not None and _hesuvi_unchanged:
                node_diff = diff_filter_conf(_old_eq_conf, _new_eq_conf)
                if node_diff is not None:
                    from arctis_sound_manager.pw_utils import set_filter_controls
                    sink_name = f"effect_input.sonar-{self._channel}-eq"
                    # One set-param for the whole edit. Per-control calls each
                    # cost a pw-dump and a pw-cli spawn, and an edit that
                    # shifts a rack slot moves a dozen or more of them.
                    controls = {
                        f"{internal_name}:{control}": val
                        for internal_name, fields in node_diff.items()
                        for control, val in fields.items()
                    }
                    if set_filter_controls(sink_name, controls):
                        log.debug(
                            "_ApplyWorker: live-applied %d control change(s) on "
                            "channel=%s, no filter-chain restart needed",
                            len(controls), self._channel,
                        )
                        if self._channel in ("game", "media", "aux"):
                            from arctis_sound_manager.sonar_to_pipewire import ensure_spatial_eq_links
                            ensure_spatial_eq_links((self._channel,))
                        elif self._channel == "micro":
                            # issue #127: live-apply does not restart the
                            # filter-chain, so the capture node is not
                            # recreated here — but re-asserting the link is
                            # cheap and idempotent, and guards against a
                            # competing mic having stolen it between applies.
                            from arctis_sound_manager.sonar_to_pipewire import ensure_micro_capture_link
                            ensure_micro_capture_link()
                        self.done.emit(True)
                        return
                    # A control could not be pushed. Two different situations
                    # land here and they are not equally benign:
                    #  - the node is not in the graph yet (filter-chain not
                    #    up) — heal, the new conf is already on disk and will
                    #    be picked up once the service is (re)started.
                    #  - the node IS present but PipeWire refused set-param
                    #    even after grant_props_permissions()'s repair retry
                    #    (#181) — the running graph and the conf on disk now
                    #    disagree, and nothing here will make that converge
                    #    on its own. Reporting success would be the exact bug
                    #    reported against SteamOS: presets/EQ look applied in
                    #    the GUI while the headset keeps playing the old curve.
                    from arctis_sound_manager.pw_utils import pw_node_exists
                    node_missing = not pw_node_exists(sink_name)
                    log.warning(
                        "_ApplyWorker: live-apply could not reach channel=%s "
                        "(filter-chain node %s) — %s", self._channel,
                        "missing" if node_missing else "present but refused",
                        "healing instead of a raw restart" if node_missing
                        else "restarting filter-chain to load the new conf",
                    )
                    if node_missing:
                        ensure_filter_chain_healthy()
                        if self._channel in ("game", "media", "aux"):
                            from arctis_sound_manager.sonar_to_pipewire import ensure_spatial_eq_links
                            ensure_spatial_eq_links((self._channel,))
                        elif self._channel == "micro":
                            from arctis_sound_manager.sonar_to_pipewire import ensure_micro_capture_link
                            ensure_micro_capture_link()
                        self.done.emit(True)
                        return
                    # Refused (#181, SteamOS): the running graph will not take
                    # the values, but a restart loads the conf already on disk.
                    # Falling through is what a structural change does anyway.
                # else: a real structural change (band added/removed/retyped,
                # preset switch, spatial/channel-count change, …) — fall
                # through to the full restart path below.

            # Snapshot active streams BEFORE restart so we can restore them.
            #
            # Keyed by application identity, not by PulseAudio index: an app
            # that reconnects while the sinks are gone (Electron ones do)
            # returns under a new index, and the saved one then names either
            # nothing or an unrelated stream. Opening the window here also
            # stops arctis-video-router recording the displacement as the
            # user's own choice while the restart runs.
            from arctis_sound_manager import audio_reconfig
            saved_streams = audio_reconfig.snapshot_channel_streams()
            audio_reconfig.begin()
            saved_source_outputs = self._snapshot_source_outputs(log)

            # Throttle restarts to avoid locking up the USB ALSA driver
            import time
            elapsed = time.monotonic() - _ApplyWorker._last_restart
            if elapsed < _ApplyWorker._MIN_RESTART_INTERVAL:
                wait = _ApplyWorker._MIN_RESTART_INTERVAL - elapsed
                log.debug("Throttling filter-chain restart (%.1fs)", wait)
                self.msleep(int(wait * 1000))

            # Check whether the EQ channel count changed (spatial toggle).
            # A full pipewire restart is needed so the loopback reconnects
            # to the new sink with the correct channel count.
            _ApplyWorker._last_restart = time.monotonic()

            # Restart audio services.
            #
            # We never restart the pipewire / pipewire-pulse daemons for a
            # profile/EQ change: a full restart tears down every node (including
            # the physical output) and breaks apps that don't re-enumerate when
            # the PulseAudio server connection drops — Discord (Electron) loses
            # its sink and stays silent until restarted.
            #
            # Instead: restart filter-chain only (recreates the
            # effect_input.sonar-*-eq nodes with the new curve), wait for the
            # node, then ask the daemon to recreate the Arctis_* loopbacks (fresh
            # pw-loopback processes). A freshly-created loopback re-negotiates its
            # width (2ch chat / 8ch game+media) and relinks to the EQ node by
            # node.target reliably — which WirePlumber does NOT do for a
            # pre-existing loopback when its target node is swapped underneath it.
            # pipewire / pipewire-pulse stay up, so Discord keeps its sink+audio.
            # (need_full_restart / spatial 2ch↔8ch is handled the same way: the
            # recreated loopback simply negotiates the new width.)
            if self._channel == "micro":
                target_node = "effect_output.sonar-micro-eq"
            else:
                target_node = f"effect_input.sonar-{self._channel}-eq"

            # Imported before the closure below, not after it: the import binds
            # the name in run(), and _give_streams_back() reads it as a free
            # variable. Leaving the import further down makes the closure depend
            # on run() having reached line 690 first, which is one reordering
            # away from an UnboundLocalError on the very failure paths this
            # helper exists to cover.
            from arctis_sound_manager.pw_utils import reapply_routing_overrides

            def _give_streams_back() -> None:
                """Put the apps back and let the router start listening again.

                Called on the failure paths too: a restart that did not come
                back up is precisely when streams are left stranded on whatever
                sink PipeWire could find, and abandoning them there is what the
                user experiences as the game silently changing channel.
                """
                try:
                    audio_reconfig.restore_channel_streams(saved_streams)
                    reapply_routing_overrides()
                except Exception as exc:
                    log.warning("could not restore streams: %s", exc)
                finally:
                    audio_reconfig.end()

            ok = sc.restart("filter-chain", timeout=15)
            if not ok:
                log.error("audio restart failed")
                _give_streams_back()
                self.done.emit(False)
                return

            # Wait for the recreated EQ node before recreating the loopbacks.
            if not self._wait_for_node(target_node, timeout_ms=8000):
                log.warning("Sonar node %s did not appear within timeout", target_node)
                _give_streams_back()
                self.done.emit(False)
                return

            if self._channel == "micro":
                # The freshly-recreated capture node runs with
                # node.autoconnect=false / state.restore-target=false (issue
                # #127) — nothing links it automatically, so ASM must
                # establish the Arctis mic → EQ capture link itself here,
                # right after the restart, exactly like ensure_spatial_eq_links
                # does for the EQ output side (issue #100).
                from arctis_sound_manager.sonar_to_pipewire import ensure_micro_capture_link
                ensure_micro_capture_link()

            # Recreate only the loopback for the edited channel.  Chat
            # (always 2ch) auto-reconnects to its EQ node without being
            # recreated, which keeps Arctis_Chat alive in Discord's device
            # list across filter-chain restarts.  Micro and Output have no
            # Arctis_* loopback of their own.
            if self._channel in ("game", "media", "aux"):
                from arctis_sound_manager.gui.dbus_wrapper import DbusWrapper
                DbusWrapper.recreate_loopback_single_sync(self._channel)

            # Only the micro default source needs an explicit restore of its
            # own; playback streams are handled by _give_streams_back() below,
            # which waits for the channels to come back before moving anything.
            if self._channel == "micro":
                source = "effect_output.sonar-micro-eq"
                source_json = _json.dumps({"name": source})
                subprocess.run(
                    ["pw-metadata", "0", "default.configured.audio.source", source_json],
                    check=False, timeout=5,
                )
                subprocess.run(
                    ["pw-metadata", "0", "default.audio.source", source_json],
                    check=False, timeout=5,
                )
                source_idx = self._find_pactl_index(source, "source", log)
                if source_idx and saved_source_outputs:
                    self._move_streams_with_retry(
                        saved_source_outputs, source_idx, "source", log,
                    )
                elif not source_idx:
                    log.warning("Sonar micro source not found in pactl, "
                                "cannot restore mic streams")

            # Put every app back on the channel it was on, then re-apply the
            # saved routing overrides on top (they are the standing decision and
            # win over the snapshot). Both passes wait for the Arctis_* sinks to
            # come back first (issue #22): a move to a sink that is not there
            # yet fails outright and leaves the app where the restart put it.
            # The micro path runs this too — a mic-only change still restarts
            # the whole filter-chain, so playback streams are displaced by it
            # exactly as they are on every other channel.
            _give_streams_back()

            if self._channel in ("game", "media", "aux"):
                # The freshly-recreated EQ node runs with node.autoconnect=false
                # (Phase 3, issue #100/#88) — nothing links it automatically,
                # so ASM must establish the initial EQ→target link itself here,
                # exactly once, right after the restart.
                from arctis_sound_manager.sonar_to_pipewire import ensure_spatial_eq_links
                ensure_spatial_eq_links((self._channel,))

            self.done.emit(True)
        except subprocess.TimeoutExpired:
            log.error("_ApplyWorker timeout (channel=%s)", self._channel)
            self.done.emit(False)
        except Exception as e:
            log.error("_ApplyWorker error (channel=%s): %s", self._channel, e)
            self.done.emit(False)


def _snapshot_live_confs() -> dict[str, tuple[Path, str | None]]:
    """Every filter-chain conf an Apply-All can rewrite, keyed by the node its
    controls live on: ``{node_name: (path, text or None)}``."""
    from arctis_sound_manager.sonar_to_pipewire import (
        _hesuvi_conf_name, _hesuvi_input_node, spatial_channels)
    conf_dir = Path.home() / ".config" / "pipewire" / "filter-chain.conf.d"
    paths = {f"effect_input.sonar-{ch}-eq": conf_dir / f"sonar-{ch}-eq.conf"
             for ch in ("game", "media", "aux", "chat", "output", "micro")}
    for ch in spatial_channels():
        paths[_hesuvi_input_node(ch)] = conf_dir / _hesuvi_conf_name(ch)
    return {node: (path, path.read_text() if path.exists() else None)
            for node, path in paths.items()}


def _live_apply_conf_changes(before: dict[str, tuple[Path, str | None]]) -> bool:
    """Apply what changed since *before* to the running filter-chain.

    True when nothing changed or every change was a control value that was set
    live. False when a restart is needed: a conf appeared, vanished or changed
    shape, or a set-param failed (the new conf is on disk, so the restart the
    caller then does converges either way).
    """
    from arctis_sound_manager.pw_utils import set_filter_controls

    plan: dict[str, dict[str, float]] = {}
    for node, (path, old) in before.items():
        new = path.read_text() if path.exists() else None
        if new == old:
            continue
        if old is None or new is None:
            return False
        diff = diff_filter_conf(old, new, ladspa=True)
        if diff is None:
            return False
        if diff:
            plan[node] = {f"{name}:{control}": value
                          for name, fields in diff.items()
                          for control, value in fields.items()}
    return all(set_filter_controls(node, controls) for node, controls in plan.items())


class _ApplyAllWorker(QThread):
    """Apply all EQ channels (game/media/chat/micro) in a single filter-chain restart."""
    done = Signal(bool)

    def __init__(self):
        super().__init__()

    def run(self):
        import logging
        log = logging.getLogger(__name__)
        try:
            try:
                boost_state = _load_boost()
                boost_db = boost_state.get("db", 0.0) if boost_state.get("enabled") else 0.0
            except Exception as e:
                log.warning("boost load failed: %s — using default", e)
                boost_db = 0.0
            try:
                smart_state = _load_smart_volume()
            except Exception as e:
                log.warning("smart_volume load failed: %s — using default", e)
                smart_state = {"enabled": False, "level": 0.0, "loudness": "balanced"}
            game_spatial = _load_spatial_audio("game")
            media_spatial = _load_spatial_audio("media")
            from arctis_sound_manager.sonar_to_pipewire import spatial_channels
            # Game and Media, plus Aux while it is switched on (#499): writing
            # its conf when it is off would bring its EQ back.
            spatial_chs = spatial_channels()
            before = _snapshot_live_confs()

            # Generate conf for each channel. "output" is included so its EQ
            # profile is (re)applied on every global apply and its config never
            # goes stale/missing (it also adapts 2.0–7.1 to the external sink).
            for channel in (*spatial_chs, "chat", "output"):
                game_sp_on = game_spatial["enabled"]
                media_sp_on = media_spatial["enabled"]
                # Output passthrough: bypass the EQ profile (empty bands/macros).
                if channel == "output" and _load_output_passthrough():
                    generate_sonar_eq_conf("output", [], 0.0, 0.0, 0.0,
                                           boost_db=0.0, smart_volume=None)
                    continue
                try:
                    bands = _parse_preset(
                        _list_presets(channel).get(_active_preset_name(channel),
                        next(iter(_list_presets(channel).values())))
                    )
                except Exception:
                    bands = []
                macro = _load_macro(channel)
                generate_sonar_eq_conf(
                    channel, bands,
                    macro.get("basses", 0.0),
                    macro.get("voix", 0.0),
                    macro.get("aigus", 0.0),
                    spatial_audio=game_sp_on if channel == "game" else True,
                    media_spatial_audio=media_sp_on if channel in ("media", "aux") else True,
                    boost_db=boost_db,
                    smart_volume=smart_state,
                )

            # Micro channel
            try:
                micro_bands = _parse_preset(
                    _list_presets("micro").get(_active_preset_name("micro"),
                    next(iter(_list_presets("micro").values())))
                )
            except Exception:
                micro_bands = []
            micro_macro = _load_macro("micro")
            micro_proc = _load_micro_proc()
            generate_sonar_micro_conf(
                micro_bands,
                micro_macro.get("basses", 0.0),
                micro_macro.get("voix", 0.0),
                micro_macro.get("aigus", 0.0),
                boost_db=boost_db,
                noise_canceling=micro_proc.get("noiseCanceling"),
                noise_reduction=micro_proc,
            )

            # Regenerate HeSuVi (Phase 3, issue #100/#88; make-up fixed #237):
            # calling generate_hesuvi_conf() directly here always no-op'd — no
            # device is registered in the GUI process (see _ApplyWorker's own
            # comment on this above) — so neither Immersion/Distance nor Volume
            # Boost ever reached the on-disk HeSuVi conf(s) from an Apply-All.
            # DbusWrapper.regenerate_hesuvi_sync() has the daemon (device
            # attached) rewrite them instead, restart-free — the filter-chain
            # restart a few lines below reloads them fresh, in the same pass as
            # the EQ confs just written above.
            from arctis_sound_manager.gui.dbus_wrapper import DbusWrapper
            DbusWrapper.regenerate_hesuvi_sync()

            # Volume Boost and the Smart Volume level only move control values
            # (the boost biquad, the compressor's ratio/makeup, the HeSuVi
            # limiter's compensation). Push those to the running graph like
            # _ApplyWorker does for a curve edit: the restart below recreates
            # every channel and its Arctis_* loopback, and a browser whose
            # output vanishes under it pauses playback. Only a shape change —
            # Smart Volume turned on or off, Boost leaving 0 dB on a HeSuVi
            # chain — still needs it.
            if _live_apply_conf_changes(before):
                log.info("_ApplyAllWorker: applied live, no filter-chain restart")
                # The routing still has to follow: a profile can flip Spatial
                # Audio, which changes no conf, only where each EQ is linked.
                # The daemon relinks (the GUI cannot resolve every target —
                # no device registered here), as on the restart path below.
                DbusWrapper.apply_spatial_audio()
                from arctis_sound_manager.sonar_to_pipewire import ensure_micro_capture_link
                ensure_micro_capture_link()
                self.done.emit(True)
                return

            # Profile-switch path (apply_all_from_files). Same Discord-safe
            # strategy as _ApplyWorker: restart filter-chain only (recreates all
            # effect_input.sonar-*-eq nodes), wait for them, then have the daemon
            # recreate the Arctis_* loopbacks fresh so they relink correctly.
            # Never restart pipewire / pipewire-pulse → connected apps (Discord)
            # keep their sink.
            # A profile switch used to restore only the apps that had a saved
            # routing override; anything the user had simply left on a channel
            # was abandoned wherever PipeWire parked it. audio_reconfiguration()
            # covers both, and holds the router off while it happens so the
            # displacement is not written down as the user's own choice.
            from arctis_sound_manager.audio_reconfig import audio_reconfiguration

            with audio_reconfiguration():
                ok = sc.restart("filter-chain", timeout=15)
                if not ok:
                    log.error("audio restart failed")
                    self.done.emit(False)
                    return

                for node in (f"effect_input.sonar-{ch}-eq" for ch in (*spatial_chs, "chat")):
                    if not _ApplyWorker._wait_for_node(node, timeout_ms=8000):
                        log.warning("%s did not appear", node)

                from arctis_sound_manager.gui.dbus_wrapper import DbusWrapper
                DbusWrapper.recreate_loopbacks_game_media_sync()

            # The freshly-recreated game/media EQ nodes run with
            # node.autoconnect=false (Phase 3, issue #100/#88) — establish
            # their EQ→target link now that they are up.
            from arctis_sound_manager.sonar_to_pipewire import ensure_spatial_eq_links
            ensure_spatial_eq_links(spatial_chs)

            # Same "ASM owns this link" pattern applied to the micro EQ
            # capture side (issue #127): this restart also recreated
            # effect_input.sonar-micro-eq with nothing linked into it.
            from arctis_sound_manager.sonar_to_pipewire import ensure_micro_capture_link
            ensure_micro_capture_link()

            self.done.emit(True)
        except Exception as exc:
            logging.getLogger(__name__).error("_ApplyAllWorker failed: %s", exc)
            self.done.emit(False)


# ── Preset search dialog ──────────────────────────────────────────────────────

class _PresetSearchDialog(SearchPickDialog):
    def __init__(self, presets: dict[str, Path], parent: QWidget | None = None,
                 current: str | None = None, allow_delete: bool = True):
        """*current* starts selected; *allow_delete* off hides the delete menu
        (the Channels page lists favorites, which it has no business deleting)."""
        self._presets = presets
        self._allow_delete = allow_delete
        self._custom_names: set[str] = {
            n for n, p in presets.items() if p.parent == _PRESETS_DIR
        }
        self._community_names: set[str] = {
            n for n, p in presets.items() if p.parent == _COMMUNITY_DIR
        }
        # The user's own first, then community, then SteelSeries' — alphabetical
        # within each group.
        _own = sorted(self._custom_names)
        _shared = sorted(self._community_names)
        names = _own + _shared + [
            n for n in presets.keys()
            if n not in self._custom_names and n not in self._community_names
        ]
        super().__init__(_t("search_preset"), [(n, n) for n in names], parent, current)

    @property
    def selected_name(self) -> str | None:
        return self.selected_key

    def _color_for(self, key: str) -> str | None:
        if key in self._custom_names:
            return _theme.c('ACCENT')
        if key in self._community_names:
            return COMMUNITY_COLOR
        return None  # SteelSeries presets keep the default text colour.

    def _on_context_menu(self, pos) -> None:
        item = self._list.itemAt(pos)
        if not item or not self._allow_delete:
            return
        name = item.text()
        # Rename and delete apply to files the user chose to have — their own
        # presets and the ones they imported from the community site. Not to
        # SteelSeries', which come back on the next sync anyway.
        if name not in self._custom_names and name not in self._community_names:
            return
        menu = QMenu(self)
        menu.setStyleSheet(
            f"QMenu {{ background: {_theme.c('BG_CARD')}; border: 1px solid {_theme.c('BORDER')}; "
            f"color: {_theme.c('TEXT_PRIMARY')}; }}"
            f"QMenu::item:selected {{ background: {_theme.c('ACCENT')}; color: #fff; }}"
        )
        act_delete = menu.addAction(_t("delete_custom_preset"))
        if menu.exec(self._list.mapToGlobal(pos)) == act_delete:
            path = self._presets[name]
            path.unlink(missing_ok=True)
            self._custom_names.discard(name)
            self._community_names.discard(name)
            self._entries.remove((name, name))
            del self._presets[name]
            self._filter(self._search.text())


# ── Favorite slot button ──────────────────────────────────────────────────────

class _FavoriteSlot(QPushButton):
    remove_requested = Signal()
    delete_requested = Signal()

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setFixedHeight(42)
        self.setMinimumWidth(52)
        self.setMaximumWidth(160)
        self._name: str | None = None
        self._is_custom: bool = False
        self._refresh()

    def set_preset(self, name: str | None):
        self._name = name
        self._refresh()

    def set_custom(self, is_custom: bool) -> None:
        self._is_custom = is_custom

    def get_preset(self) -> str | None:
        return self._name

    def contextMenuEvent(self, event):
        if not self._name:
            return
        menu = QMenu(self)
        menu.setStyleSheet(f"""
            QMenu {{
                background: {BG_CARD};
                border: 1px solid {BORDER};
                color: {TEXT_PRIMARY};
            }}
            QMenu::item:selected {{ background: {ACCENT}; }}
        """)
        act_remove = menu.addAction(f"Remove \"{self._name}\"")
        act_delete = menu.addAction(_t("delete_custom_preset")) if self._is_custom else None
        chosen = menu.exec(event.globalPos())
        if chosen == act_remove:
            self.remove_requested.emit()
        elif act_delete and chosen == act_delete:
            self.delete_requested.emit()

    def _refresh(self):
        if self._name:
            label = self._name[:15] + "…" if len(self._name) > 16 else self._name
            self.setText(label)
            self.setToolTip(self._name)
            self.setMinimumWidth(52)
            self.setMaximumWidth(160)
            self.setStyleSheet(f"""
                QPushButton {{
                    background: {BG_BUTTON};
                    border: 1px solid {ACCENT}44;
                    border-radius: 6px;
                    color: {TEXT_PRIMARY};
                    font-size: 9pt;
                    padding: 2px 6px;
                }}
                QPushButton:hover {{ border-color: {ACCENT}; background: {BG_BUTTON_HOVER}; }}
            """)
        else:
            self.setText("")
            self.setToolTip(_t("empty_slot"))
            self.setFixedWidth(52)
            self.setStyleSheet(f"""
                QPushButton {{
                    background: {BG_CARD};
                    border: 1px dashed {BORDER};
                    border-radius: 6px;
                    color: {TEXT_SECONDARY};
                }}
                QPushButton:hover {{ border-color: {ACCENT}55; }}
            """)


# ── Save preset dialog ────────────────────────────────────────────────────────

class _SavePresetDialog(QDialog):
    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setWindowTitle(_t("save_preset"))
        self.setMinimumWidth(340)
        from arctis_sound_manager.gui.theme import BG_MAIN
        self.setStyleSheet(f"background-color: {BG_MAIN}; color: {TEXT_PRIMARY};")
        self.name: str = ""

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)

        layout.addWidget(QLabel(
            _t("save_preset_label"),
            styleSheet=f"color: {TEXT_PRIMARY}; font-size: 11pt; background: transparent;"
        ))

        self._edit = QLineEdit()
        self._edit.setPlaceholderText(_t("preset_name_placeholder"))
        self._edit.setStyleSheet(
            f"QLineEdit {{ background: {BG_BUTTON}; border: 1px solid {BORDER}; "
            f"border-radius: 6px; color: {TEXT_PRIMARY}; padding: 6px 10px; font-size: 11pt; }}"
            f"QLineEdit:focus {{ border-color: {ACCENT}; }}"
        )
        layout.addWidget(self._edit)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._on_save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _on_save(self) -> None:
        name = self._edit.text().strip()
        if not name:
            self._edit.setFocus()
            return
        self.name = name
        self.accept()


# ── Preset bar ────────────────────────────────────────────────────────────────

class _PresetBar(QWidget):
    preset_selected = Signal(str, list)         # name, list[EqBand]
    save_requested  = Signal()                  # quick save (overwrite active)
    save_as_requested = Signal()                # save as a new named preset
    macros_loaded   = Signal(float, float, float)  # basses, voix, aigus
    settings_loaded = Signal(dict)
    processing_loaded = Signal(dict)            # micro: Sonar capture settings

    def __init__(self, channel: str, parent: QWidget | None = None):
        super().__init__(parent)
        self._channel  = channel
        self._presets  = _list_presets(channel)
        self._favs     = _load_favorites(channel)
        self._active   = _active_preset_name(channel)
        self._cur_bands: list[EqBand] = []

        self.setStyleSheet("background: transparent;")
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(6)

        # ── Row 1: active preset name + actions ──────────────────────────────
        row1 = QHBoxLayout()
        row1.setSpacing(8)

        self._name_label = QLabel()
        self._name_label.setStyleSheet(
            f"font-size: 12pt; font-weight: bold; color: {TEXT_PRIMARY}; background: transparent;"
        )
        row1.addWidget(self._name_label)
        row1.addStretch(1)

        save_btn = QPushButton()
        save_btn.setFixedSize(32, 32)
        save_btn.setToolTip(_t("save_overwrite"))
        save_btn.setIcon(_svg_icon("save_icon.svg", TEXT_PRIMARY))
        save_btn.setIconSize(save_btn.size() * 0.55)
        save_btn.setStyleSheet(self._icon_btn_ss())
        save_btn.clicked.connect(self._on_save_custom)
        row1.addWidget(save_btn)

        save_as_btn = QPushButton()
        save_as_btn.setFixedSize(32, 32)
        save_as_btn.setToolTip(_t("save_as"))
        save_as_btn.setIcon(_svg_icon("save_as_icon.svg", TEXT_PRIMARY))
        save_as_btn.setIconSize(save_as_btn.size() * 0.55)
        save_as_btn.setStyleSheet(self._icon_btn_ss())
        save_as_btn.clicked.connect(self._on_save_as)
        row1.addWidget(save_as_btn)

        star_btn = QPushButton()
        star_btn.setFixedSize(32, 32)
        star_btn.setToolTip(_t("add_to_favorites"))
        star_btn.setIcon(_svg_icon("star_icon.svg", TEXT_PRIMARY))
        star_btn.setIconSize(star_btn.size() * 0.55)
        star_btn.setStyleSheet(self._icon_btn_ss())
        star_btn.clicked.connect(self._on_star)
        row1.addWidget(star_btn)

        reset_btn = QPushButton()
        reset_btn.setFixedSize(32, 32)
        reset_btn.setToolTip(_t("reset_to_flat"))
        reset_btn.setIcon(_svg_icon("reset_icon.svg", TEXT_PRIMARY))
        reset_btn.setIconSize(reset_btn.size() * 0.55)
        reset_btn.setStyleSheet(self._icon_btn_ss())
        reset_btn.clicked.connect(lambda: self._load_and_emit("Flat"))
        row1.addWidget(reset_btn)

        import_btn = QPushButton()
        import_btn.setFixedSize(32, 32)
        import_btn.setToolTip(_t("import_preset"))
        import_btn.setIcon(_svg_icon("import_icon.svg", TEXT_PRIMARY))
        import_btn.setIconSize(import_btn.size() * 0.55)
        import_btn.setStyleSheet(self._icon_btn_ss())
        import_btn.clicked.connect(self._on_import)
        row1.addWidget(import_btn)

        self._export_btn = QPushButton()
        self._export_btn.setFixedSize(32, 32)
        self._export_btn.setToolTip(_t("export_preset"))
        self._export_btn.setIcon(_svg_icon("export_icon.svg", TEXT_PRIMARY))
        self._export_btn.setIconSize(self._export_btn.size() * 0.55)
        self._export_btn.setStyleSheet(self._icon_btn_ss())
        self._export_btn.clicked.connect(self._on_export)
        row1.addWidget(self._export_btn)

        self._export_status = QLabel("")
        self._export_status.setStyleSheet(
            f"color: {TEXT_SECONDARY}; font-size: 9pt; background: transparent;"
        )
        row1.addWidget(self._export_status)

        root.addLayout(row1)

        # ── Row 2: search + favorites label ─────────────────────────────────
        row2 = QHBoxLayout()
        row2.setSpacing(8)

        search_btn = QPushButton(f"🔍  {_t('search_preset')}")
        search_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent;
                border: 1px solid {BORDER};
                border-radius: 6px;
                color: {TEXT_SECONDARY};
                padding: 4px 12px;
                font-size: 10pt;
            }}
            QPushButton:hover {{ border-color: {ACCENT}; color: {TEXT_PRIMARY}; }}
        """)
        search_btn.clicked.connect(self._on_search)
        row2.addWidget(search_btn)
        row2.addStretch(1)

        self._fav_count = QLabel()
        self._fav_count.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 10pt; background: transparent;")
        row2.addWidget(self._fav_count)

        root.addLayout(row2)

        # ── Favorite slots (unlimited, wrapped in rows of _FAV_ROW_SIZE) ────────
        self._slots_container = QWidget()
        self._slots_container.setStyleSheet("background: transparent;")
        self._slots_layout = QVBoxLayout(self._slots_container)
        self._slots_layout.setContentsMargins(0, 0, 0, 0)
        self._slots_layout.setSpacing(4)
        self._slots: list[_FavoriteSlot] = []
        root.addWidget(self._slots_container)

        self._refresh_display()

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _icon_btn_ss(self) -> str:
        return f"""
            QPushButton {{
                background: {BG_BUTTON};
                border: 1px solid {BORDER};
                border-radius: 6px;
                color: {TEXT_PRIMARY};
                font-size: 12pt;
            }}
            QPushButton:hover {{ background: {BG_BUTTON_HOVER}; border-color: {ACCENT}; }}
        """

    def _refresh_display(self):
        self._name_label.setText(self._active)
        n = len(self._favs)
        self._fav_count.setText(f"{_t('favorites')} ({n})")

        # Remove old rows — hide() immediately so floating children don't stay
        # visible while Qt's async deleteLater() is pending.
        while self._slots_layout.count():
            item = self._slots_layout.takeAt(0)
            if item.widget():
                item.widget().hide()
                item.widget().deleteLater()
        self._slots.clear()

        # Rebuild rows
        for row_start in range(0, max(n, 1), _FAV_ROW_SIZE):
            row_w = QWidget()
            row_w.setStyleSheet("background: transparent;")
            row_layout = QHBoxLayout(row_w)
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.setSpacing(4)
            for i in range(row_start, min(row_start + _FAV_ROW_SIZE, n)):
                name = self._favs[i]
                slot = _FavoriteSlot()
                slot.set_preset(name)
                slot.set_custom(_is_custom_preset(self._channel, name))
                slot.clicked.connect(lambda checked, idx=i: self._on_fav_slot(idx))
                slot.remove_requested.connect(lambda idx=i: self._on_fav_remove(idx))
                slot.delete_requested.connect(lambda idx=i: self._on_delete_custom(idx))
                row_layout.addWidget(slot)
                self._slots.append(slot)
            row_layout.addStretch(1)
            self._slots_layout.addWidget(row_w)
            if n == 0:
                break

    def _load_and_emit(self, name: str):
        presets = _list_presets(self._channel)
        if name not in presets:
            return
        path = presets[name]
        try:
            data = json.loads(path.read_text())
        except Exception:
            return
        bands = _parse_preset_data(data)
        self._cur_bands = bands
        self._active = name
        _set_active_preset(self._channel, name)
        self._refresh_display()
        self.preset_selected.emit(name, bands)
        macros = data.get("macros") or None
        if macros is not None:
            self.macros_loaded.emit(
                macros.get("basses", 0.0),
                macros.get("voix", 0.0),
                macros.get("aigus", 0.0),
            )
        else:
            self.macros_loaded.emit(0.0, 0.0, 0.0)
        settings = data.get("settings") or None
        if settings is not None:
            self.settings_loaded.emit(settings)
        if self._channel == "micro":
            processing = _parse_preset_micro_processing(data)
            if processing:
                self.processing_loaded.emit(processing)

    # ── Slots ─────────────────────────────────────────────────────────────────

    def _on_search(self):
        presets = _list_presets(self._channel)
        dlg = _PresetSearchDialog(presets, self)
        dlg.exec()
        self._presets = _list_presets(self._channel)
        if dlg.result() == QDialog.DialogCode.Accepted and dlg.selected_name:
            self._load_and_emit(dlg.selected_name)
        else:
            self._refresh_display()

    def _on_star(self):
        if self._active and self._active not in self._favs:
            self._favs.append(self._active)
            _save_favorites(self._channel, self._favs)
            self._refresh_display()

    def _on_save_custom(self):
        self.save_requested.emit()

    def _on_save_as(self):
        self.save_as_requested.emit()

    def notify_saved(self, name: str) -> None:
        """Called by SonarChannelWidget after the preset file has been written."""
        self._presets = _list_presets(self._channel)
        _set_active_preset(self._channel, name)
        self._active = name
        self._refresh_display()

    def _on_delete_custom(self, idx: int) -> None:
        name = self._favs[idx] if idx < len(self._favs) else None
        if not name:
            return
        _delete_custom_preset(self._channel, name)
        self._presets = _list_presets(self._channel)
        self._favs = [f for f in self._favs if f != name]
        _save_favorites(self._channel, self._favs)
        if self._active == name:
            self._active = "Flat"
            _set_active_preset(self._channel, "Flat")
        self._refresh_display()

    def _on_fav_remove(self, idx: int):
        if idx < len(self._favs):
            self._favs.pop(idx)
            _save_favorites(self._channel, self._favs)
            self._refresh_display()

    def _on_fav_slot(self, idx: int):
        name = self._favs[idx] if idx < len(self._favs) else None
        if name:
            self._load_and_emit(name)

    def _on_import(self) -> None:
        from arctis_sound_manager.gui.preset_import_dialog import PresetImportDialog
        dlg = PresetImportDialog(self._channel, self)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.imported_name:
            self._presets = _list_presets(self._channel)
            self._load_and_emit(dlg.imported_name)

    def _on_export(self) -> None:
        from arctis_sound_manager.gui.preset_share import build_asm_link
        from arctis_sound_manager.gui.preset_export_dialog import PresetExportDialog
        presets = _list_presets(self._channel)
        path = presets.get(self._active)
        if not path:
            self._export_status.setText(_t("export_no_preset"))
            return

        try:
            data = json.loads(path.read_text())
        except Exception:
            self._export_status.setText(_t("export_no_preset"))
            return

        # Invert _CHANNEL_TAG to get virtualAudioDevice from channel
        _TAG_TO_DEVICE = {v: k for k, v in _CHANNEL_TAG.items()}
        tag = _CHANNEL_TAG.get(self._channel, "[Game]")
        virtual_device = _TAG_TO_DEVICE.get(tag, self._channel)

        link = build_asm_link(self._active, virtual_device, data)
        dlg = PresetExportDialog(self._active, link, data, self)
        dlg.exec()


# ── Macro sliders ─────────────────────────────────────────────────────────────

class _MacroSliders(QWidget):
    macros_changed = Signal(float, float, float)   # basses, voix, aigus

    _KEYS = [("bass", "basses"), ("voice", "voix"), ("treble", "aigus")]

    def __init__(self, channel: str, parent: QWidget | None = None):
        super().__init__(parent)
        self._channel = channel
        values = _load_macro(channel)

        self.setStyleSheet("background: transparent;")
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(24)

        self._sliders: dict[str, QSlider] = {}
        self._labels:  dict[str, QLabel]  = {}

        for i18n_key, key in self._KEYS:
            label_text = _t(i18n_key)
            col = QVBoxLayout()
            col.setSpacing(4)

            title = QLabel(label_text)
            title.setAlignment(Qt.AlignmentFlag.AlignCenter)
            title.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 10pt;")
            col.addWidget(title)

            slider = _NoWheelSlider(Qt.Orientation.Horizontal)
            slider.setMinimum(-120)
            slider.setMaximum(120)
            slider.setValue(int(values.get(key, 0.0) * 10))
            slider.setFixedWidth(140)
            slider.setStyleSheet(f"""
                QSlider::groove:horizontal {{
                    height: 4px;
                    background: {BG_BUTTON};
                    border-radius: 2px;
                }}
                QSlider::handle:horizontal {{
                    background: {ACCENT};
                    width: 14px;
                    height: 14px;
                    margin: -5px 0;
                    border-radius: 7px;
                }}
                QSlider::sub-page:horizontal {{
                    background: {ACCENT};
                    border-radius: 2px;
                }}
            """)
            slider.valueChanged.connect(lambda v, k=key: self._on_change(k, v))
            col.addWidget(slider, alignment=Qt.AlignmentFlag.AlignCenter)

            val_label = QLabel(self._fmt(values.get(key, 0.0)))
            val_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            val_label.setStyleSheet(f"color: {TEXT_PRIMARY}; font-size: 10pt; font-weight: bold;")
            col.addWidget(val_label)

            self._sliders[key] = slider
            self._labels[key]  = val_label
            row.addLayout(col)

        row.addStretch(1)

    def _fmt(self, db: float) -> str:
        return f"{db:+.1f} dB" if db != 0 else "0 dB"

    def _on_change(self, key: str, raw: int):
        db = raw / 10.0
        self._labels[key].setText(self._fmt(db))
        values = {k: self._sliders[k].value() / 10.0 for k in ("basses", "voix", "aigus")}
        _save_macro(self._channel, values)
        self.macros_changed.emit(values["basses"], values["voix"], values["aigus"])

    def apply_theme(self, t=None) -> None:
        """Restyle macro sliders for the active theme."""
        _slider_qss = f"""
            QSlider::groove:horizontal {{
                height: 4px;
                background: {_theme.c('BG_BUTTON')};
                border-radius: 2px;
            }}
            QSlider::handle:horizontal {{
                background: {_theme.c('ACCENT')};
                width: 14px;
                height: 14px;
                margin: -5px 0;
                border-radius: 7px;
            }}
            QSlider::sub-page:horizontal {{
                background: {_theme.c('ACCENT')};
                border-radius: 2px;
            }}
        """
        for slider in self._sliders.values():
            slider.setStyleSheet(_slider_qss)
        for lbl in self._labels.values():
            lbl.setStyleSheet(
                f"color: {_theme.c('TEXT_PRIMARY')}; font-size: 10pt; font-weight: bold;"
            )

    def get_values(self) -> tuple[float, float, float]:
        return (
            self._sliders["basses"].value() / 10.0,
            self._sliders["voix"].value() / 10.0,
            self._sliders["aigus"].value() / 10.0,
        )

    def set_values(self, basses: float, voix: float, aigus: float,
                   emit: bool = True) -> None:
        for key, val in (("basses", basses), ("voix", voix), ("aigus", aigus)):
            self._sliders[key].blockSignals(True)
            self._sliders[key].setValue(int(val * 10))
            self._labels[key].setText(self._fmt(val))
            self._sliders[key].blockSignals(False)
        _save_macro(self._channel, {"basses": basses, "voix": voix, "aigus": aigus})
        if emit:
            self.macros_changed.emit(basses, voix, aigus)


# ── Channel widget ────────────────────────────────────────────────────────────

class SonarChannelWidget(QWidget):
    def __init__(self, channel: str, parent: QWidget | None = None):
        super().__init__(parent)
        self._channel = channel
        self._target_override: str | None = None
        self._worker: _ApplyWorker | None = None
        self._pending_apply = False
        # The curve as it stands, and as the active preset holds it — the
        # second is what Revert goes back to. There is no third "applied"
        # copy anymore: every edit applies itself, so the curve on screen is
        # the curve in the graph.
        self._cur_bands: list = []
        self._preset_bands: list = []
        self._apply_timer = QTimer(self)
        self._apply_timer.setSingleShot(True)
        self._apply_timer.setInterval(_APPLY_DELAY)
        self._apply_timer.timeout.connect(self._do_apply)

        self.setStyleSheet(f"background-color: {BG_MAIN};")

        root = QVBoxLayout(self)
        self._root_layout = root   # exposed for subclasses
        # 8px of headroom, not 0: whatever sits at index 0 (the output-device
        # selector on every channel that has one) had its rounded top border
        # clipped flush against the tab's edge on some tabs but not others —
        # a QTabWidget quirk, not anything about the selector itself. Fixed
        # here, once, so every channel tab gets identical spacing rather than
        # padding each selector separately and hoping they end up matching.
        root.setContentsMargins(0, 8, 0, 0)
        root.setSpacing(16)

        # ── Preset bar card ───────────────────────────────────────────────────
        preset_card = self._card()
        pcl = QVBoxLayout(preset_card)
        pcl.setContentsMargins(20, 16, 20, 16)
        self._preset_bar = _PresetBar(channel, preset_card)
        self._preset_bar.preset_selected.connect(self._on_preset_selected)
        self._preset_bar.save_requested.connect(self._on_save_custom_preset)
        self._preset_bar.save_as_requested.connect(self._on_save_as_preset)
        self._preset_bar.macros_loaded.connect(
            lambda b, v, a: self._macros.set_values(b, v, a, emit=False)
        )
        self._preset_bar.settings_loaded.connect(self._on_settings_loaded)
        pcl.addWidget(self._preset_bar)

        # ── Output passthrough toggle ─────────────────────────────────────────
        # On the Output tab, let the user send audio to the external sink as-is,
        # bypassing the EQ profile entirely. When enabled the EQ curve/macros are
        # greyed out because they no longer affect anything.
        self._passthrough_cb: QCheckBox | None = None
        if channel == "output":
            self._passthrough_cb = QCheckBox(_t("output_passthrough"))
            self._passthrough_cb.setToolTip(_t("output_passthrough_hint"))
            self._passthrough_cb.setChecked(_load_output_passthrough())
            self._passthrough_cb.toggled.connect(self._on_passthrough_toggled)
            pcl.addWidget(self._passthrough_cb)

        root.addWidget(preset_card)

        # ── EQ curve card ─────────────────────────────────────────────────────
        eq_card = self._card()
        ecl = QVBoxLayout(eq_card)
        ecl.setContentsMargins(16, 14, 16, 14)
        ecl.setSpacing(12)

        eq_header = QHBoxLayout()
        eq_header.addWidget(QLabel(_t("equalizer")))
        eq_header.addStretch(1)

        self._revert_btn = QPushButton(_t("revert"))
        self._revert_btn.setVisible(False)
        self._revert_btn.setToolTip(_t("revert_hint"))
        self._revert_btn.setStyleSheet(self._revert_btn_ss())
        self._revert_btn.clicked.connect(self._on_revert_eq)
        eq_header.addWidget(self._revert_btn)

        self._status_lbl = QLabel()
        self._status_lbl.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 9pt;")
        eq_header.addWidget(self._status_lbl)
        ecl.addLayout(eq_header)

        self._eq_widget = EqCurveWidget(eq_card)
        self._eq_widget.setMinimumHeight(200)
        self._eq_widget.setMaximumHeight(260)
        self._eq_widget.bands_changed.connect(self._on_bands_changed)
        ecl.addWidget(self._eq_widget)

        # Macro sliders
        macro_sep = QLabel(_t("macro"))
        macro_sep.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 10pt; background: transparent;")
        ecl.addWidget(macro_sep)

        self._macros = _MacroSliders(channel, eq_card)
        self._macros.macros_changed.connect(self._on_macros_changed)
        ecl.addWidget(self._macros)

        root.addWidget(eq_card)

        # ── Settings card (game / chat / output) ─────────────────────────────
        if channel == "output":
            settings_card = QWidget()
            settings_card.setObjectName("settingsCard")
            settings_card.setStyleSheet(f"""
                QWidget#settingsCard {{
                    background-color: {BG_CARD};
                    border: 1px solid {BORDER};
                    border-radius: 12px;
                }}
            """)
            scl = QVBoxLayout(settings_card)
            scl.setContentsMargins(0, 0, 0, 0)
            scl.addStretch(1)
            root.addWidget(settings_card)
        elif channel in ("game", "chat", "media", "aux"):
            settings_card = QWidget()
            settings_card.setObjectName("settingsCard")
            settings_card.setStyleSheet(f"""
                QWidget#settingsCard {{
                    background-color: {BG_CARD};
                    border: 1px solid {BORDER};
                    border-radius: 12px;
                }}
            """)
            scl = QVBoxLayout(settings_card)
            scl.setContentsMargins(0, 0, 0, 0)
            scl.setSpacing(0)

            if channel == "game":
                from arctis_sound_manager import device_state as _ds
                _has_spatial = _ds.get_spatial_engine() != "none"
                self._spatial = SpatialAudioWidget(channel="game")
                self._spatial.bind_presets("game", self._active_preset)
                self._spatial.setVisible(_has_spatial)
                scl.addWidget(self._spatial)
                sep = QFrame()
                sep.setFrameShape(QFrame.Shape.HLine)
                sep.setStyleSheet(f"background: {BORDER}; border: none; max-height: 1px;")
                sep.setVisible(_has_spatial)
                scl.addWidget(sep)
            elif channel in ("media", "aux"):
                from arctis_sound_manager import device_state as _ds
                _has_spatial = _ds.get_spatial_engine() != "none"
                self._spatial = SpatialAudioWidget(channel=channel)
                self._spatial.bind_presets(channel, self._active_preset)
                self._spatial.setVisible(_has_spatial)
                scl.addWidget(self._spatial)
                sep = QFrame()
                sep.setFrameShape(QFrame.Shape.HLine)
                sep.setStyleSheet(f"background: {BORDER}; border: none; max-height: 1px;")
                sep.setVisible(_has_spatial)
                scl.addWidget(sep)

            self._boost = BoostVolumeWidget()
            scl.addWidget(self._boost)

            sep2 = QFrame()
            sep2.setFrameShape(QFrame.Shape.HLine)
            sep2.setStyleSheet(f"background: {BORDER}; border: none; max-height: 1px;")
            scl.addWidget(sep2)

            self._smart = SmartVolumeWidget()
            scl.addWidget(self._smart)

            if channel in ("chat", "media", "output"):
                scl.addStretch(1)

            root.addWidget(settings_card)

        # Every tab is as tall as the tallest one (Media/Aux with Spatial Audio
        # expanded). Without this the spare height went into the cards — the
        # preset card on the Game tab grew to three times its size.
        root.addStretch(1)

        # Load initial preset
        self._load_initial()

        # Output tab: reflect the persisted passthrough state (grey out the EQ
        # controls when passthrough is already on).
        if self._passthrough_cb is not None and self._passthrough_cb.isChecked():
            self._set_eq_controls_enabled(False)

        # Apply the currently-active theme on first paint.
        self.apply_theme()

    def _card(self) -> QWidget:
        w = QWidget()
        w.setObjectName("sonarCard")
        w.setStyleSheet(f"""
            QWidget#sonarCard {{
                background-color: {BG_CARD};
                border: 1px solid {BORDER};
                border-radius: 12px;
            }}
        """)
        return w

    def _revert_btn_ss(self) -> str:
        """Secondary (outline) style for the Revert button — visually quieter
        than the accent-filled Apply button next to it."""
        return f"""
            QPushButton {{
                background: transparent;
                color: {_theme.c('TEXT_SECONDARY')};
                border: 1px solid {_theme.c('BORDER')};
                border-radius: 6px;
                padding: 4px 14px;
                font-size: 10pt;
            }}
            QPushButton:hover {{ border-color: {_theme.c('ACCENT')}; color: {_theme.c('TEXT_PRIMARY')}; }}
        """

    def apply_theme(self, t=None) -> None:
        """Restyle this channel widget for the active theme."""
        self.setStyleSheet(f"background-color: {_theme.c('BG_MAIN')};")

        # Restyle all sonarCard widgets (preset card, eq card, settings card)
        for w in self.findChildren(QWidget, "sonarCard"):
            w.setStyleSheet(f"""
                QWidget#sonarCard {{
                    background-color: {_theme.c('BG_CARD')};
                    border: 1px solid {_theme.c('BORDER')};
                    border-radius: 12px;
                }}
            """)

        # Restyle settings card variants (settingsCard, microSettingsCard)
        for obj_name in ("settingsCard", "microSettingsCard"):
            for w in self.findChildren(QWidget, obj_name):
                w.setStyleSheet(f"""
                    QWidget#{obj_name} {{
                        background-color: {_theme.c('BG_CARD')};
                        border: 1px solid {_theme.c('BORDER')};
                        border-radius: 12px;
                    }}
                """)

        # Macro sliders — rebuild their QSS
        if hasattr(self, "_macros"):
            self._macros.apply_theme(t)

        # SpatialAudio / BoostVolume / SmartVolume sub-widgets
        if hasattr(self, "_spatial"):
            self._spatial.apply_theme(t)
        if hasattr(self, "_boost"):
            self._boost.apply_theme(t)
        if hasattr(self, "_smart"):
            self._smart.apply_theme(t)

        # EQ curve widget (already self-themed via paintEvent, just repaint)
        if hasattr(self, "_eq_widget"):
            self._eq_widget.apply_theme(t)

        # Revert button (outline, secondary)
        if hasattr(self, "_revert_btn"):
            self._revert_btn.setStyleSheet(self._revert_btn_ss())

        # Status label
        if hasattr(self, "_status_lbl"):
            self._status_lbl.setStyleSheet(
                f"color: {_theme.c('TEXT_SECONDARY')}; font-size: 9pt;"
            )

    def _load_initial(self):
        name = _active_preset_name(self._channel)
        presets = _list_presets(self._channel)
        if name in presets:
            bands = _parse_preset(presets[name])
        else:
            bands = []
        self._cur_bands = bands
        self._preset_bands = list(bands)
        self._eq_widget.set_bands(bands)
        self._update_macro_curve()

    # ── Signals ───────────────────────────────────────────────────────────────

    @Slot(str, list)
    def _on_preset_selected(self, name: str, bands: list):
        self._cur_bands = bands
        self._preset_bands = list(bands)
        self._eq_widget.set_bands(bands)
        self._update_macro_curve()
        self._revert_btn.setVisible(False)
        self._schedule_apply()
        if hasattr(self, "_spatial"):
            self._spatial.load_preset_tuning(name, self._preset_legacy_spatial(name))

    def _preset_legacy_spatial(self, name: str) -> dict | None:
        """The Spatial block a user preset file carries, if any."""
        path = _list_presets(self._channel).get(name)
        if path is None:
            return None
        try:
            spatial = (json.loads(path.read_text()).get("settings") or {}).get("spatial")
        except Exception:
            return None
        return spatial if isinstance(spatial, dict) else None

    def _active_preset(self) -> str:
        return _active_preset_name(self._channel)

    def _on_bands_changed(self, bands: list):
        """A curve edit is applied as soon as it happens, no Apply in the way.

        It used to sit behind that button because every edit meant
        regenerating the conf and restarting filter-chain, which drops the
        audio for a few seconds; a button at least made the drop the user's
        own doing. The band rack (_band_slot_rack, sonar_to_pipewire) removed
        that cost: moving, adding, deleting or muting a point now only
        rewrites control values, which _ApplyWorker pushes straight into the
        running graph. So the curve applies itself, the way the macro sliders
        next to it always have. Retyping a band still relabels its node and
        so still restarts — the one edit that keeps the old cost.
        """
        self._cur_bands = bands
        self._revert_btn.setVisible(bands != self._preset_bands)
        self._schedule_apply(_BAND_APPLY_DELAY)

    def _on_revert_eq(self):
        """Drop the curve edits and go back to what the preset holds (#152)."""
        self._cur_bands = list(self._preset_bands)
        self._eq_widget.set_bands(self._preset_bands)
        self._revert_btn.setVisible(False)
        self._schedule_apply(_BAND_APPLY_DELAY)

    def _write_preset(self, name: str) -> None:
        """Persist the current EQ curve + macros + settings under *name*."""
        bands = self._eq_widget.get_bands()
        basses, voix, aigus = self._macros.get_values()
        settings: dict = {}
        if hasattr(self, "_spatial"):
            settings["spatial"] = self._spatial.get_state()
        if hasattr(self, "_boost"):
            settings["boost"] = self._boost.get_state()
        if hasattr(self, "_smart"):
            settings["smart_volume"] = self._smart.get_state()
        _save_custom_preset(
            self._channel, name, bands,
            macros={"basses": basses, "voix": voix, "aigus": aigus},
            settings=settings or None,
        )
        self._cur_bands = list(bands)
        self._preset_bands = list(bands)
        self._revert_btn.setVisible(False)
        self._preset_bar.notify_saved(name)

    def _on_save_custom_preset(self) -> None:
        """Quick save (#152): overwrite the active preset when it is a user
        preset; built-in presets can't be overwritten, so fall back to Save As."""
        name = _active_preset_name(self._channel)
        if name and _is_custom_preset(self._channel, name):
            self._write_preset(name)
            self._status_lbl.setText(_t("preset_saved"))
            QTimer.singleShot(2000, self, lambda: self._status_lbl.setText(""))
        else:
            self._on_save_as_preset()

    def _on_save_as_preset(self) -> None:
        dlg = _SavePresetDialog(self)
        if dlg.exec() != QDialog.DialogCode.Accepted or not dlg.name:
            return
        self._write_preset(dlg.name)

    def _on_settings_loaded(self, settings: dict) -> None:
        # Called when a preset is loaded; _on_preset_selected already scheduled
        # an apply via _schedule_apply(), so suppressing the state_changed /
        # macros_changed re-emissions prevents ~10 redundant filter-chain restarts
        # per preset click (emit=False on all sub-widget set_state calls).
        if not settings:
            return
        # Spatial: only its tuning is per preset, and _on_preset_selected
        # resolves it (own > saved with the preset > common). The on/off
        # switch and "only for surround sources" stay common to all presets.
        if hasattr(self, "_boost") and "boost" in settings:
            self._boost.set_state(settings["boost"], emit=False)
        if hasattr(self, "_smart") and "smart_volume" in settings:
            self._smart.set_state(settings["smart_volume"], emit=False)

    def _on_macros_changed(self, basses: float, voix: float, aigus: float):
        self._update_macro_curve()
        self._schedule_apply()

    def _on_passthrough_toggled(self, on: bool):
        """Output tab: toggle EQ-bypass passthrough to the external sink."""
        _save_output_passthrough(on)
        self._set_eq_controls_enabled(not on)
        # Regenerate the output config immediately in the new mode.
        self._do_apply()
        # The apps of this channel move between the Output EQ and the device,
        # and the EQ -> device link is made or removed: both are owned by the
        # router and the daemon's watchdog, which pick the flag up on their
        # next pass. Nudge the router now so the switch is not a 5 s wait.
        try:
            from arctis_sound_manager.pw_utils import reapply_routing_overrides
            reapply_routing_overrides(timeout_s=1.0)
        except Exception:  # noqa: BLE001 — the router catches up anyway
            pass

    def _set_eq_controls_enabled(self, enabled: bool) -> None:
        """Grey out the EQ curve + macros — used when Output passthrough is on,
        since the EQ profile no longer affects anything in that mode."""
        if hasattr(self, "_eq_widget"):
            self._eq_widget.setEnabled(enabled)
        if hasattr(self, "_macros"):
            self._macros.setEnabled(enabled)

    # ── Curve update ──────────────────────────────────────────────────────────

    def _update_macro_curve(self):
        b, v, a = self._macros.get_values()
        extra: list[EqBand] = []
        for key, db in (("basses", b), ("voix", v), ("aigus", a)):
            if abs(db) >= 0.01:
                p = MACRO_PARAMS[key]
                extra.append(EqBand(freq=p["freq"], gain=db, q=p["q"],
                                    type="peakingEQ", enabled=True))
        self._eq_widget.set_extra_bands(extra)

    # ── Apply ─────────────────────────────────────────────────────────────────

    def _schedule_apply(self, delay: int | None = None):
        self._status_lbl.setText(_t("pending"))
        self._apply_timer.start(_APPLY_DELAY if delay is None else delay)

    def _do_apply(self):
        if self._worker is not None:
            # A worker is in flight (running, or finishing but not yet cleaned
            # up) — remember to re-apply once it is fully done.
            self._pending_apply = True
            return
        self._pending_apply = False
        basses, voix, aigus = self._macros.get_values()
        worker = _ApplyWorker(
            self._channel, list(self._cur_bands), basses, voix, aigus,
            target_override=self._target_override,
        )
        self._worker = worker
        worker.done.connect(self._on_apply_result)
        # Clean up only once the QThread has FULLY stopped. Dropping the
        # reference (and letting it be GC'd) from the `done` handler — which
        # fires from inside run() before the thread has actually stopped —
        # aborts with "QThread: Destroyed while thread is still running" when
        # the slider is dragged quickly (rapid re-applies), crashing the GUI
        # (issue #63). `finished` is emitted only after the thread has stopped.
        worker.finished.connect(self._on_worker_finished)
        worker.start()
        self._status_lbl.setText(_t("applying"))

    @Slot(bool)
    def _on_apply_result(self, ok: bool):
        self._status_lbl.setText(_t("applied") if ok else _t("error"))
        QTimer.singleShot(2000, self, lambda: self._status_lbl.setText(""))

    @Slot()
    def _on_worker_finished(self):
        worker = self._worker
        self._worker = None
        if worker is not None:
            worker.deleteLater()
        if self._pending_apply:
            self._pending_apply = False
            self._do_apply()


# ── Boost de Volume / Smart Volume — persistence ─────────────────────────────

_BOOST_FILE  = _CFG / "sonar_boost.json"
_SMART_FILE  = _CFG / "sonar_smart_volume.json"
# Output-channel passthrough: when enabled the apps of the Output channel are
# moved onto the external device itself (no EQ, native channels, bitstream
# allowed); the flag lives in external_output so the router and the daemon read
# the same file.

_BOOST_DEFAULTS: dict  = {"enabled": False, "db": 0.0}
_SMART_DEFAULTS: dict  = {"enabled": False, "level": 0.0, "loudness": "balanced"}


def _load_output_passthrough() -> bool:
    from arctis_sound_manager.external_output import load_output_passthrough
    return load_output_passthrough()


def _save_output_passthrough(enabled: bool) -> None:
    from arctis_sound_manager.external_output import save_output_passthrough
    save_output_passthrough(enabled)


def _load_boost() -> dict:
    if _BOOST_FILE.exists():
        try:
            return {**_BOOST_DEFAULTS, **json.loads(_BOOST_FILE.read_text())}
        except Exception:
            pass
    return dict(_BOOST_DEFAULTS)


def _save_boost(state: dict) -> None:
    _CFG.mkdir(parents=True, exist_ok=True)
    _BOOST_FILE.write_text(json.dumps(state, indent=2))


def _load_smart_volume() -> dict:
    if _SMART_FILE.exists():
        try:
            return {**_SMART_DEFAULTS, **json.loads(_SMART_FILE.read_text())}
        except Exception:
            pass
    return dict(_SMART_DEFAULTS)


def _save_smart_volume(state: dict) -> None:
    _CFG.mkdir(parents=True, exist_ok=True)
    _SMART_FILE.write_text(json.dumps(state, indent=2))


# ── Spatial Audio widget ─────────────────────────────────────────────────────


class _SpeakerGainPopup(QFrame):
    """Small popup holding one virtual speaker's gain slider."""
    gain_changed = Signal(str, float)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent, Qt.WindowType.Popup)
        self._ch = ""
        self.setStyleSheet(f"""
            QFrame {{ background: {_theme.c('BG_CARD')}; border: 1px solid {_theme.c('ACCENT')};
                      border-radius: 8px; }}
            QLabel {{ background: transparent; border: none; color: {_theme.c('TEXT_PRIMARY')}; }}
            QSlider::groove:horizontal {{ height: 4px; background: {_theme.c('BG_BUTTON')};
                                          border-radius: 2px; border: none; }}
            QSlider::handle:horizontal {{ background: {_theme.c('ACCENT')}; width: 14px; height: 14px;
                                          margin: -5px 0; border-radius: 7px; border: none; }}
            QSlider::sub-page:horizontal {{ background: {_theme.c('ACCENT')}; border-radius: 2px; }}
            QPushButton {{ background: {_theme.c('BG_BUTTON')}; border: 1px solid {_theme.c('BORDER')};
                           border-radius: 6px; color: {_theme.c('TEXT_PRIMARY')}; padding: 2px 8px; }}
            QPushButton:hover {{ background: {_theme.c('BG_BUTTON_HOVER')}; border-color: {_theme.c('ACCENT')}; }}
        """)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(8)
        head = QHBoxLayout()
        self._title = QLabel()
        self._title.setStyleSheet("font-weight: bold;")
        head.addWidget(self._title)
        head.addStretch(1)
        self._value = QLabel()
        self._value.setStyleSheet(f"color: {_theme.c('ACCENT')}; font-weight: bold;")
        head.addWidget(self._value)
        lay.addLayout(head)
        row = QHBoxLayout()
        row.setSpacing(8)
        self._slider = NoWheelSlider(Qt.Orientation.Horizontal)
        # Half-dB steps: the slider holds dB x 2.
        self._slider.setMinimum(int(CHANNEL_GAIN_MIN_DB * 2))
        self._slider.setMaximum(int(CHANNEL_GAIN_MAX_DB * 2))
        self._slider.setFixedWidth(180)
        self._slider.valueChanged.connect(self._on_value)
        row.addWidget(self._slider)
        reset = QPushButton("0 dB")
        reset.setToolTip(_t("spatial_speaker_reset"))
        reset.clicked.connect(lambda: self._slider.setValue(0))
        row.addWidget(reset)
        lay.addLayout(row)

    def open_for(self, ch: str, db: float, global_pos) -> None:
        self._ch = ch
        self._title.setText(_t(f"spatial_ch_{ch.lower()}"))
        self._slider.blockSignals(True)
        self._slider.setValue(int(round(db * 2)))
        self._slider.blockSignals(False)
        self._show_value(db)
        self.adjustSize()
        self.move(global_pos)
        self.show()
        self._slider.setFocus()

    def _show_value(self, db: float) -> None:
        self._value.setText("0 dB" if abs(db) < 0.05 else f"{db:+.1f} dB")

    def _on_value(self, value: int) -> None:
        db = value / 2.0
        self._show_value(db)
        self.gain_changed.emit(self._ch, db)


class SpatialSpeakerDisc(QWidget):
    """Top view of the listener with the virtual speakers around, as in Sonar.

    Clicking a speaker opens a popup with its gain. A speaker whose gain is
    not 0 dB is drawn filled, with its value under it.
    """
    gain_changed = Signal(str, float)

    _SIZE = 230
    _SPK_R = 13      # speaker button radius
    _RING = 0.80     # speakers sit at this fraction of the disc radius

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setFixedSize(self._SIZE, self._SIZE)
        self.setMouseTracking(True)
        self._gains: dict[str, float] = {ch: 0.0 for ch, _ in _SPATIAL_SPEAKERS}
        self._hover: str | None = None
        self._selected: str | None = None
        self._popup = _SpeakerGainPopup(self)
        self._popup.gain_changed.connect(self._on_popup_gain)
        self._popup.installEventFilter(self)

    # geometry
    def _center(self):
        return self.width() / 2.0, self.height() / 2.0

    def _speaker_pos(self, azimuth: float) -> tuple[float, float]:
        cx, cy = self._center()
        r = (self._SIZE / 2.0 - self._SPK_R - 2) * self._RING / 0.80
        a = math.radians(azimuth)
        # 0 deg = up, positive azimuth = listener's left = screen left.
        return cx - r * math.sin(a), cy - r * math.cos(a)

    def _speaker_at(self, x: float, y: float) -> str | None:
        for ch, az in _SPATIAL_SPEAKERS:
            sx, sy = self._speaker_pos(az)
            if (x - sx) ** 2 + (y - sy) ** 2 <= (self._SPK_R + 3) ** 2:
                return ch
        return None

    # state
    def set_gains(self, gains: dict) -> None:
        for ch, _ in _SPATIAL_SPEAKERS:
            try:
                self._gains[ch] = float(gains.get(ch, 0.0))
            except (TypeError, ValueError):
                self._gains[ch] = 0.0
        self.update()

    def _on_popup_gain(self, ch: str, db: float) -> None:
        self._gains[ch] = db
        self.update()
        self.gain_changed.emit(ch, db)

    def eventFilter(self, obj, event):
        if obj is self._popup and event.type() == event.Type.Hide:
            self._selected = None
            self.update()
        return super().eventFilter(obj, event)

    # events
    def mouseMoveEvent(self, event):
        ch = self._speaker_at(event.position().x(), event.position().y())
        if ch != self._hover:
            self._hover = ch
            self.setCursor(Qt.CursorShape.PointingHandCursor if ch else Qt.CursorShape.ArrowCursor)
            if ch:
                db = self._gains[ch]
                self.setToolTip(f"{_t(f'spatial_ch_{ch.lower()}')} — "
                                + ("0 dB" if abs(db) < 0.05 else f"{db:+.1f} dB"))
            else:
                self.setToolTip(_t("spatial_speakers_hint"))
            self.update()

    def leaveEvent(self, event):
        self._hover = None
        self.update()

    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return
        ch = self._speaker_at(event.position().x(), event.position().y())
        if not ch:
            return
        self._selected = ch
        self.update()
        sx, sy = self._speaker_pos(dict(_SPATIAL_SPEAKERS)[ch])
        pos = self.mapToGlobal(self.rect().topLeft())
        from PySide6.QtCore import QPoint
        self._popup.open_for(ch, self._gains[ch],
                             pos + QPoint(int(sx + self._SPK_R + 6), int(sy - 20)))

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        cx, cy = self._center()
        accent = QColor(_theme.c("ACCENT"))
        btn = QColor(_theme.c("BG_BUTTON"))
        card = QColor(_theme.c("BG_CARD"))
        text2 = QColor(_theme.c("TEXT_SECONDARY"))

        # outer disc and inner ring
        R = self._SIZE / 2.0 - 1
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(btn)
        p.drawEllipse(int(cx - R), int(cy - R), int(2 * R), int(2 * R))
        r2 = R * 0.48
        p.setBrush(card.darker(115))
        p.drawEllipse(int(cx - r2), int(cy - r2), int(2 * r2), int(2 * r2))

        # head (top view): face + ears + nose pointing up
        p.setBrush(text2)
        hr = 15
        p.drawEllipse(int(cx - hr - 4), int(cy - 5), 8, 10)
        p.drawEllipse(int(cx + hr - 4), int(cy - 5), 8, 10)
        p.drawEllipse(int(cx - hr), int(cy - hr), 2 * hr, 2 * hr)
        path = QPainterPath()
        path.moveTo(cx - 5, cy - hr + 2)
        path.lineTo(cx, cy - hr - 6)
        path.lineTo(cx + 5, cy - hr + 2)
        path.closeSubpath()
        p.drawPath(path)

        # speakers
        font = p.font()
        for ch, az in _SPATIAL_SPEAKERS:
            sx, sy = self._speaker_pos(az)
            db = self._gains.get(ch, 0.0)
            active = abs(db) >= 0.05
            selected = ch == self._selected
            hovered = ch == self._hover
            r = self._SPK_R
            ring = accent if (active or selected or hovered) else text2
            p.setPen(QPen(ring, 2 if (selected or hovered) else 1.5))
            p.setBrush(accent if active else card)
            p.drawEllipse(int(sx - r), int(sy - r), 2 * r, 2 * r)
            f = QFont(font)
            f.setPointSizeF(7.0)
            f.setBold(True)
            p.setFont(f)
            p.setPen(QColor(_theme.c("TEXT_PRIMARY")) if active else text2)
            p.drawText(int(sx - r), int(sy - r), 2 * r, 2 * r,
                       int(Qt.AlignmentFlag.AlignCenter), ch)
            if active:
                f.setBold(False)
                p.setFont(f)
                p.setPen(accent)
                p.drawText(int(sx - 24), int(sy + r + 1), 48, 12,
                           int(Qt.AlignmentFlag.AlignCenter), f"{db:+.1f}")
        p.end()


class SpatialAudioWidget(QWidget):
    """
    Global spatial audio controls (affects Game channel routing only).

    Toggle ON  → sonar-game-eq targets effect_input.virtual-surround-7.1-hesuvi
    Toggle OFF → sonar-game-eq targets physical output directly

    Mode / Immersion / Distance: saved state, pending USB captures for full impl.
    """
    state_changed = Signal()

    def __init__(self, channel: str = "game", parent: QWidget | None = None):
        super().__init__(parent)
        self._channel = channel
        self._state = _load_spatial_audio(channel)
        self._updating = False
        self._sonar_channel = channel
        self._preset_provider = None
        # First run with per-preset tuning: the tuning in use now becomes the
        # common one, so presets without their own keep sounding as they did.
        store = _load_spatial_tuning_store(channel)
        if store["default"] is None:
            store["default"] = _spatial_tuning(self._state)
            try:
                _save_spatial_tuning_store(store, channel)
            except OSError:
                pass

        self.setStyleSheet(f"""
            QLabel {{ background: transparent; border: none; }}
            QSlider::groove:horizontal {{
                height: 4px; background: {BG_BUTTON}; border-radius: 2px;
            }}
            QSlider::handle:horizontal {{
                background: {ACCENT}; width: 14px; height: 14px;
                margin: -5px 0; border-radius: 7px;
            }}
            QSlider::sub-page:horizontal {{ background: {ACCENT}; border-radius: 2px; }}
            QSlider::handle:horizontal:disabled {{ background: #6b7280; }}
            QSlider::sub-page:horizontal:disabled {{ background: #4b5563; }}
            QLabel:disabled {{ color: #6b7280; }}
            QPushButton {{
                background: {BG_BUTTON}; border: 1px solid {BORDER}; border-radius: 6px;
                padding: 4px 10px;
            }}
            QPushButton:hover {{ background: {BG_BUTTON_HOVER}; border-color: {ACCENT}; }}
            QPushButton:disabled {{ color: grey; }}
        """)

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(14)

        # ── Row 1: toggle + title ─────────────────────────────────────────────
        row1 = QHBoxLayout()
        row1.setSpacing(12)

        self._toggle = QToggle(is_checkbox=True)
        self._toggle.setChecked(self._state["enabled"])
        self._toggle.checkStateChanged.connect(self._on_toggle)
        row1.addWidget(self._toggle)

        title = QLabel(_t("spatial_audio"))
        title.setStyleSheet(f"font-size: 12pt; font-weight: bold; color: {TEXT_PRIMARY};")
        row1.addWidget(title)
        row1.addStretch(1)

        self._save_status = QLabel("")
        self._save_status.setStyleSheet(f"color: {ACCENT}; font-size: 9pt;")
        row1.addWidget(self._save_status)

        note = QLabel(_t(f"{channel}_channel"))
        note.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 9pt;")
        row1.addWidget(note)

        # Headphones / Speakers, as Sonar's two-button switch.
        self._mode_btns: dict[str, QPushButton] = {}
        mode_box = QHBoxLayout()
        mode_box.setSpacing(0)
        for key, label, tip in (("headphones", "spatial_mode_headphones", "spatial_mode_headphones_hint"),
                                ("speakers", "spatial_mode_speakers", "spatial_mode_speakers_hint")):
            b = QPushButton(_t(label))
            b.setCheckable(True)
            b.setToolTip(_t(tip))
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _c=False, k=key: self._on_mode(k))
            mode_box.addWidget(b)
            self._mode_btns[key] = b
        row1.addLayout(mode_box)

        self._menu_btn = QPushButton("⋮")
        self._menu_btn.setFixedSize(28, 28)
        self._menu_btn.setToolTip(_t("spatial_menu_tooltip"))
        self._menu_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._menu_btn.setStyleSheet("font-size: 14pt; font-weight: bold; padding: 0;")
        self._menu_btn.clicked.connect(self._open_save_menu)
        row1.addWidget(self._menu_btn)
        root.addLayout(row1)

        # ── Collapsible section ───────────────────────────────────────────────
        self._detail = QWidget()
        self._style_detail()
        detail_layout = QVBoxLayout(self._detail)
        detail_layout.setContentsMargins(0, 0, 0, 0)
        detail_layout.setSpacing(12)

        self._auto_cb = QCheckBox(_t("spatial_auto"))
        self._auto_cb.setToolTip(_t("spatial_auto_hint"))
        self._auto_cb.setChecked(bool(self._state.get("auto", False)))
        self._auto_cb.toggled.connect(self._on_auto)
        detail_layout.addWidget(self._auto_cb)

        # Sonar's layout: speaker disc on the left, Tuning on the right.
        body = QHBoxLayout()
        body.setSpacing(24)
        self._disc = SpatialSpeakerDisc()
        self._disc.set_gains(self._state.get("channel_gains") or {})
        self._disc.setToolTip(_t("spatial_speakers_hint"))
        self._disc.gain_changed.connect(self._on_channel_gain)
        body.addWidget(self._disc, 0, Qt.AlignmentFlag.AlignTop)

        tuning = QVBoxLayout()
        tuning.setSpacing(10)
        tuning_title = QLabel(_t("spatial_tuning"))
        tuning_title.setStyleSheet(f"color: {TEXT_PRIMARY}; font-size: 11pt; font-weight: bold;")
        tuning.addWidget(tuning_title)
        tuning_hint = QLabel(_t("spatial_tuning_hint"))
        tuning_hint.setWordWrap(True)
        tuning_hint.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 9pt;")
        tuning.addWidget(tuning_hint)
        tuning.addWidget(self._slider_row(_t("spatial_immersion"), "immersion"))
        tuning.addWidget(self._slider_row(_t("spatial_distance"), "distance"))
        reset_row = QHBoxLayout()
        self._reset_gains_btn = QPushButton(_t("spatial_channel_levels_reset"))
        self._reset_gains_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._reset_gains_btn.clicked.connect(self._reset_channel_gains)
        self._reset_gains_btn.setEnabled(self._has_channel_gains())
        reset_row.addWidget(self._reset_gains_btn)
        reset_row.addStretch(1)
        tuning.addLayout(reset_row)
        tuning.addStretch(1)
        body.addLayout(tuning, 1)
        detail_layout.addLayout(body)

        # Which HRIR the virtual surround uses — one setting for the whole app,
        # so the Game and Media tabs show the same choice. It used to sit on
        # the Settings page as "HRIR / Spatial Audio profile", away from the
        # only thing it affects.
        self._hrir = QSettingsWidget(None, None, "general", keys=("hrir_id",), compact=True,
                                     labels={"hrir_id": _t("spatial_hrir")})
        detail_layout.addWidget(self._hrir)
        self._hrir_hint = QLabel(_t("spatial_hrir_hint"))
        self._hrir_hint.setWordWrap(True)
        self._hrir_hint.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 9pt;")
        detail_layout.addWidget(self._hrir_hint)
        # Breathing room under the disc, so it does not touch the next card.
        detail_layout.addSpacing(16)

        root.addWidget(self._detail)
        self._detail.setVisible(self._state["enabled"])
        self._sync_mode()
        self._pin_min_height()

    # ── Helpers ───────────────────────────────────────────────────────────────

    def update_settings(self, settings: dict) -> None:
        """The daemon's settings push, for the surround profile picker."""
        self._hrir.update_settings(settings)

    def _pin_min_height(self) -> None:
        """Make the minimum height explicit, so the channel tab cannot squeeze
        this widget: inside the tab stack only an explicit minimum is honoured,
        and the speaker disc lost its rear speakers to a 21 px shortfall."""
        self.setMinimumHeight(0)
        self.setMinimumHeight(self.minimumSizeHint().height())

    # ── Headphones / Speakers ─────────────────────────────────────────────────

    def _mode(self) -> str:
        return "speakers" if self._state.get("mode") == "speakers" else "headphones"

    def _sync_mode(self) -> None:
        mode = self._mode()
        accent, btn, border = _theme.c("ACCENT"), _theme.c("BG_BUTTON"), _theme.c("BORDER")
        for key, b in self._mode_btns.items():
            on = key == mode
            b.setChecked(on)
            left = key == "headphones"
            radius = ("border-top-left-radius: 6px; border-bottom-left-radius: 6px;" if left
                      else "border-top-right-radius: 6px; border-bottom-right-radius: 6px;")
            b.setStyleSheet(
                f"QPushButton {{ background: {accent if on else btn}; color: {'#fff' if on else _theme.c('TEXT_SECONDARY')};"
                f" border: 1px solid {accent if on else border}; border-radius: 0; {radius}"
                f" padding: 4px 12px; font-weight: {'bold' if on else 'normal'}; }}")
        # No HRTF in speakers mode: Immersion and Distance shape HeSuVi only.
        for key in ("immersion", "distance"):
            for attr in (f"_slider_{key}", f"_val_lbl_{key}"):
                w = self.__dict__.get(attr)
                if w is not None:
                    w.setEnabled(mode == "headphones")
                    w.setToolTip("" if mode == "headphones" else _t("spatial_speakers_no_tuning"))

    def _on_mode(self, mode: str) -> None:
        if mode == self._mode():
            self._sync_mode()   # keep the clicked button checked
            return
        self._state["mode"] = mode
        _save_spatial_audio(self._state, self._channel)
        self._sync_mode()
        self.state_changed.emit()

    # ── Per-preset tuning ─────────────────────────────────────────────────────

    def bind_presets(self, sonar_channel: str, provider) -> None:
        """Tell the widget which channel's presets it follows and how to read
        the active one (a callable returning the preset name)."""
        self._sonar_channel = sonar_channel
        self._preset_provider = provider

    def _preset_key(self) -> str | None:
        name = self._preset_provider() if self._preset_provider else ""
        return _spatial_preset_key(self._sonar_channel, name) if name else None

    def load_preset_tuning(self, preset: str, legacy: dict | None = None) -> None:
        """Apply the tuning *preset* should get: its own, else the one a user
        preset was saved with, else the common one. Emits only on a change."""
        store = _load_spatial_tuning_store(self._channel)
        tuning, _src = _resolve_spatial_tuning(
            store, _spatial_preset_key(self._sonar_channel, preset), legacy)
        if not tuning or tuning == _spatial_tuning(self._state):
            return
        self.set_state(tuning, emit=True)

    def _flash_status(self, text: str) -> None:
        self._save_status.setText(text)
        QTimer.singleShot(2500, self, lambda: self._save_status.setText(""))

    def _open_save_menu(self) -> None:
        key = self._preset_key()
        name = self._preset_provider() if self._preset_provider else ""
        store = _load_spatial_tuning_store(self._channel)
        menu = QMenu(self)
        menu.setStyleSheet(
            f"QMenu {{ background: {_theme.c('BG_CARD')}; border: 1px solid {_theme.c('BORDER')}; "
            f"color: {_theme.c('TEXT_PRIMARY')}; }}"
            f"QMenu::item:selected {{ background: {_theme.c('ACCENT')}; color: #fff; }}"
            f"QMenu::item:disabled {{ color: {_theme.c('TEXT_SECONDARY')}; }}"
        )
        act_preset = menu.addAction(_t("spatial_save_preset").format(name or "—"))
        act_preset.setEnabled(key is not None)
        act_all = menu.addAction(_t("spatial_save_all"))
        menu.addSeparator()
        act_forget = menu.addAction(_t("spatial_forget_preset"))
        has_own = key is not None and (
            key in store["presets"] or self._preset_has_legacy(name))
        act_forget.setEnabled(has_own)
        chosen = menu.exec(self._menu_btn.mapToGlobal(self._menu_btn.rect().bottomLeft()))
        if chosen is act_preset:
            self.save_tuning_for_preset()
        elif chosen is act_all:
            self.save_tuning_for_all()
        elif chosen is act_forget:
            self.forget_preset_tuning()

    def _preset_has_legacy(self, name: str) -> bool:
        if not name:
            return False
        tag = _CHANNEL_TAG.get(self._sonar_channel, "[Game]")
        path = _preset_path(name, tag)
        try:
            spatial = (json.loads(path.read_text()).get("settings") or {}).get("spatial") \
                if path.exists() else None
        except Exception:
            return False
        return isinstance(spatial, dict) and any(k in spatial for k in _SPATIAL_TUNING_KEYS)

    def save_tuning_for_preset(self) -> None:
        key = self._preset_key()
        if key is None:
            return
        store = _load_spatial_tuning_store(self._channel)
        store["presets"][key] = _spatial_tuning(self._state)
        _save_spatial_tuning_store(store, self._channel)
        self._flash_status(_t("spatial_saved_preset"))

    def save_tuning_for_all(self) -> None:
        store = _load_spatial_tuning_store(self._channel)
        store["default"] = _spatial_tuning(self._state)
        prefix = f"{self._sonar_channel}/"
        dropped = [k for k in store["presets"] if k.startswith(prefix)]
        for k in dropped:
            del store["presets"][k]
        _save_spatial_tuning_store(store, self._channel)
        # User presets saved with a Spatial block would otherwise win again.
        tag = _CHANNEL_TAG.get(self._sonar_channel, "[Game]")
        if _PRESETS_DIR.exists():
            for f in _PRESETS_DIR.glob(f"* {tag}.json"):
                _strip_preset_spatial_tuning(self._sonar_channel, f.name[: -len(f" {tag}.json")])
        self._flash_status(_t("spatial_saved_all"))

    def forget_preset_tuning(self) -> None:
        key = self._preset_key()
        if key is None:
            return
        name = self._preset_provider()
        store = _load_spatial_tuning_store(self._channel)
        store["presets"].pop(key, None)
        _save_spatial_tuning_store(store, self._channel)
        _strip_preset_spatial_tuning(self._sonar_channel, name)
        if store.get("default") and store["default"] != _spatial_tuning(self._state):
            self.set_state(dict(store["default"]), emit=True)
        self._flash_status(_t("spatial_forgot_preset"))

    def showEvent(self, event):
        # Fonts and the theme are only final once the widget is polished and
        # shown; a minimum computed in __init__ can come out a few px short.
        super().showEvent(event)
        QTimer.singleShot(0, self._pin_min_height)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (event.Type.FontChange, event.Type.StyleChange):
            QTimer.singleShot(0, self._pin_min_height)

    def _slider_row(self, label: str, key: str) -> QWidget:
        w = QWidget()
        w.setStyleSheet("background: transparent;")
        row = QHBoxLayout(w)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(12)

        lbl = QLabel(label)
        lbl.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 10pt; min-width: 180px;")
        row.addWidget(lbl)

        slider = _NoWheelSlider(Qt.Orientation.Horizontal)
        slider.setMinimum(0)
        slider.setMaximum(100)
        slider.setValue(self._state.get(key, 50))
        slider.setFixedWidth(160)
        slider.valueChanged.connect(lambda v, k=key: self._on_slider(k, v))
        row.addWidget(slider)

        val_lbl = QLabel(str(self._state.get(key, 50)))
        val_lbl.setFixedWidth(28)
        val_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        val_lbl.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 10pt;")
        row.addWidget(val_lbl)

        row.addStretch(1)

        # Store val_lbl ref on slider for update
        slider.setProperty("val_lbl_ptr", id(val_lbl))
        self.__dict__[f"_val_lbl_{key}"] = val_lbl
        self.__dict__[f"_slider_{key}"] = slider

        return w

    def _has_channel_gains(self) -> bool:
        for v in (self._state.get("channel_gains") or {}).values():
            try:
                if abs(float(v)) >= 0.05:
                    return True
            except (TypeError, ValueError):
                pass
        return False

    def _sync_channel_gain_sliders(self) -> None:
        self._disc.set_gains(self._state.get("channel_gains") or {})
        self._reset_gains_btn.setEnabled(self._has_channel_gains())

    # ── Slots ─────────────────────────────────────────────────────────────────

    def _on_channel_gain(self, ch: str, db: float) -> None:
        gains = dict(self._state.get("channel_gains") or {})
        gains[ch] = db
        self._state["channel_gains"] = gains
        _save_spatial_audio(self._state, self._channel)
        self._reset_gains_btn.setEnabled(self._has_channel_gains())
        self.state_changed.emit()

    def _reset_channel_gains(self) -> None:
        if not self._has_channel_gains():
            return
        self._state["channel_gains"] = {ch: 0.0 for ch, _ in _SPATIAL_SPEAKERS}
        _save_spatial_audio(self._state, self._channel)
        self._sync_channel_gain_sliders()
        self.state_changed.emit()

    def _on_toggle(self, checked):
        # checkStateChanged emits a Qt.CheckState; bool(Qt.CheckState.Unchecked)
        # is True in PySide6 (the enum is always truthy), so bool(checked) would
        # never register the OFF state — the Spatial Audio toggle was never saved
        # as disabled (issue #62). Compare against Checked explicitly.
        enabled = checked == Qt.CheckState.Checked
        self._state["enabled"] = enabled
        _save_spatial_audio(self._state, self._channel)
        self._detail.setVisible(enabled)
        self._pin_min_height()
        self.state_changed.emit()

    def _on_auto(self, checked: bool) -> None:
        self._state["auto"] = checked
        _save_spatial_audio(self._state, self._channel)
        self.state_changed.emit()

    def _on_slider(self, key: str, value: int):
        self._state[key] = value
        _save_spatial_audio(self._state, self._channel)
        lbl = self.__dict__.get(f"_val_lbl_{key}")
        if lbl:
            lbl.setText(str(value))
        self.state_changed.emit()

    def apply_theme(self, t=None) -> None:
        """Restyle spatial audio widget sliders for the active theme."""
        _slider_qss = f"""
            QLabel {{ background: transparent; border: none; }}
            QSlider::groove:horizontal {{
                height: 4px; background: {_theme.c('BG_BUTTON')}; border-radius: 2px;
            }}
            QSlider::handle:horizontal {{
                background: {_theme.c('ACCENT')}; width: 14px; height: 14px;
                margin: -5px 0; border-radius: 7px;
            }}
            QSlider::sub-page:horizontal {{ background: {_theme.c('ACCENT')}; border-radius: 2px; }}
            QSlider::handle:horizontal:disabled {{ background: #6b7280; }}
            QSlider::sub-page:horizontal:disabled {{ background: #4b5563; }}
            QLabel:disabled {{ color: #6b7280; }}
            QPushButton {{
                background: {_theme.c('BG_BUTTON')}; border: 1px solid {_theme.c('BORDER')}; border-radius: 6px;
                padding: 4px 10px;
            }}
            QPushButton:hover {{ background: {_theme.c('BG_BUTTON_HOVER')}; border-color: {_theme.c('ACCENT')}; }}
            QPushButton:disabled {{ color: grey; }}
        """
        self.setStyleSheet(_slider_qss)
        self._style_detail()
        self._hrir.apply_theme()
        self._sync_mode()

    def _style_detail(self) -> None:
        """Transparent section, opaque drop-down lists.

        The transparent background reaches every descendant, the surround
        profile's drop-down list included, which then opened see-through and
        unreadable over the page. The list gets the theme's card colour back.
        """
        self._detail.setStyleSheet(f"""
            QWidget {{ background: transparent; }}
            QComboBoxPrivateContainer {{ background-color: {_theme.c('BG_CARD')}; }}
            QComboBox QAbstractItemView {{
                background-color: {_theme.c('BG_CARD')};
                color: {_theme.c('TEXT_PRIMARY')};
                border: 1px solid {_theme.c('BORDER')};
            }}
        """)

    def get_state(self) -> dict:
        return dict(self._state)

    def set_state(self, state: dict, emit: bool = True) -> None:
        if not state:
            return
        self._state.update(state)
        _save_spatial_audio(self._state, self._channel)
        self._toggle.blockSignals(True)
        self._toggle.setChecked(self._state.get("enabled", False))
        self._toggle.blockSignals(False)
        self._detail.setVisible(self._state.get("enabled", False))
        self._sync_mode()
        self._pin_min_height()
        self._auto_cb.blockSignals(True)
        self._auto_cb.setChecked(bool(self._state.get("auto", False)))
        self._auto_cb.blockSignals(False)
        for key in ("immersion", "distance"):
            slider = self.__dict__.get(f"_slider_{key}")
            lbl = self.__dict__.get(f"_val_lbl_{key}")
            val = self._state.get(key, 50)
            if slider:
                slider.blockSignals(True)
                slider.setValue(int(val))
                slider.blockSignals(False)
            if lbl:
                lbl.setText(str(val))
        self._sync_channel_gain_sliders()
        if emit:
            self.state_changed.emit()


# ── Boost de Volume widget ────────────────────────────────────────────────────

def _restart_hint(key: str) -> QLabel:
    """Which changes restart the audio engine (and so can pause playback).

    _ApplyAllWorker applies a value change live; only a change of graph shape
    restarts the filter-chain, recreating every channel under the apps.
    """
    hint = QLabel(_t(key))
    hint.setWordWrap(True)
    hint.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 9pt;")
    return hint


class BoostVolumeWidget(QWidget):
    """
    Adds a linear gain node at the end of every channel's filter chain.
    Fully functional via PipeWire builtin gain node.
    """
    state_changed = Signal()

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._state = _load_boost()

        self.setStyleSheet(f"""
            QLabel {{ background: transparent; border: none; }}
            QSlider::groove:horizontal {{
                height: 4px; background: {BG_BUTTON}; border-radius: 2px;
            }}
            QSlider::handle:horizontal {{
                background: {ACCENT}; width: 14px; height: 14px;
                margin: -5px 0; border-radius: 7px;
            }}
            QSlider::sub-page:horizontal {{ background: {ACCENT}; border-radius: 2px; }}
        """)

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(12)

        # Toggle + title
        row1 = QHBoxLayout()
        row1.setSpacing(12)
        self._toggle = QToggle(is_checkbox=True)
        self._toggle.setChecked(self._state["enabled"])
        self._toggle.checkStateChanged.connect(self._on_toggle)
        row1.addWidget(self._toggle)
        title = QLabel(_t("volume_boost"))
        title.setStyleSheet(f"font-size: 12pt; font-weight: bold; color: {TEXT_PRIMARY};")
        row1.addWidget(title)
        row1.addStretch(1)
        self._db_label = QLabel(self._fmt(self._state["db"]))
        self._db_label.setStyleSheet(
            f"font-size: 11pt; font-weight: bold; color: {ACCENT}; min-width: 60px;"
        )
        self._db_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        row1.addWidget(self._db_label)
        root.addLayout(row1)
        root.addWidget(_restart_hint("volume_boost_restart_hint"))

        # Slider
        self._detail = QWidget()
        self._detail.setStyleSheet("background: transparent;")
        dl = QHBoxLayout(self._detail)
        dl.setContentsMargins(0, 0, 0, 0)
        dl.setSpacing(10)
        lbl_min = QLabel("0 dB")
        lbl_min.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 9pt;")
        dl.addWidget(lbl_min)
        self._slider = _NoWheelSlider(Qt.Orientation.Horizontal)
        self._slider.setMinimum(0)
        self._slider.setMaximum(120)   # 0 → +12 dB  (steps of 0.1 dB)
        self._slider.setValue(int(self._state["db"] * 10))
        self._slider.valueChanged.connect(self._on_slider)
        dl.addWidget(self._slider, 1)
        lbl_max = QLabel("+12 dB")
        lbl_max.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 9pt;")
        dl.addWidget(lbl_max)
        root.addWidget(self._detail)

        self._detail.setVisible(self._state["enabled"])

    def apply_theme(self, t=None) -> None:
        """Restyle boost volume widget for the active theme."""
        _slider_qss = f"""
            QLabel {{ background: transparent; border: none; }}
            QSlider::groove:horizontal {{
                height: 4px; background: {_theme.c('BG_BUTTON')}; border-radius: 2px;
            }}
            QSlider::handle:horizontal {{
                background: {_theme.c('ACCENT')}; width: 14px; height: 14px;
                margin: -5px 0; border-radius: 7px;
            }}
            QSlider::sub-page:horizontal {{ background: {_theme.c('ACCENT')}; border-radius: 2px; }}
        """
        self.setStyleSheet(_slider_qss)
        self._db_label.setStyleSheet(
            f"font-size: 11pt; font-weight: bold; color: {_theme.c('ACCENT')}; min-width: 60px;"
        )

    def _fmt(self, db: float) -> str:
        return f"+{db:.1f} dB" if db > 0 else "0 dB"

    def get_boost_db(self) -> float:
        return self._state["db"] if self._state["enabled"] else 0.0

    def _on_toggle(self, checked):
        self._state["enabled"] = checked == Qt.CheckState.Checked
        _save_boost(self._state)
        self._detail.setVisible(self._state["enabled"])
        self.state_changed.emit()

    def _on_slider(self, value: int):
        db = value / 10.0
        self._state["db"] = db
        _save_boost(self._state)
        self._db_label.setText(self._fmt(db))
        self.state_changed.emit()

    def showEvent(self, event):
        # One setting for every channel, one widget per tab: another tab, a
        # preset or a profile may have changed it. Showing the old value also
        # meant writing it back on the next touch.
        super().showEvent(event)
        self.set_state(_load_boost(), emit=False)

    def get_state(self) -> dict:
        return dict(self._state)

    def set_state(self, state: dict, emit: bool = True) -> None:
        if not state:
            return
        self._state.update(state)
        _save_boost(self._state)
        self._toggle.blockSignals(True)
        self._toggle.setChecked(self._state.get("enabled", False))
        self._toggle.blockSignals(False)
        self._slider.blockSignals(True)
        self._slider.setValue(int(self._state.get("db", 0.0) * 10))
        self._slider.blockSignals(False)
        self._db_label.setText(self._fmt(self._state.get("db", 0.0)))
        self._detail.setVisible(self._state.get("enabled", False))
        if emit:
            self.state_changed.emit()


# ── Smart Volume widget ────────────────────────────────────────────────────────

class SmartVolumeWidget(QWidget):
    """
    Smart Volume — dynamic compressor (LADSPA SC4M) controlled via PipeWire filter-chain.
    """
    state_changed = Signal()

    _LOUDNESS_KEYS = ["quiet", "balanced", "loud"]

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._state = _load_smart_volume()

        self.setStyleSheet(f"""
            QLabel {{ background: transparent; border: none; }}
            QSlider::groove:horizontal {{
                height: 4px; background: {BG_BUTTON}; border-radius: 2px;
            }}
            QSlider::handle:horizontal {{
                background: {ACCENT}; width: 14px; height: 14px;
                margin: -5px 0; border-radius: 7px;
            }}
            QSlider::sub-page:horizontal {{ background: {ACCENT}; border-radius: 2px; }}
        """)

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(12)

        # Toggle + title
        row1 = QHBoxLayout()
        row1.setSpacing(12)
        self._toggle = QToggle(is_checkbox=True)
        self._toggle.setChecked(self._state["enabled"])
        self._toggle.checkStateChanged.connect(self._on_toggle)
        row1.addWidget(self._toggle)
        title = QLabel(_t("smart_volume"))
        title.setStyleSheet(f"font-size: 12pt; font-weight: bold; color: {TEXT_PRIMARY};")
        row1.addWidget(title)
        row1.addStretch(1)
        root.addLayout(row1)
        root.addWidget(_restart_hint("smart_volume_restart_hint"))

        # Detail section
        self._detail = QWidget()
        self._detail.setStyleSheet("background: transparent;")
        dl = QVBoxLayout(self._detail)
        dl.setContentsMargins(0, 0, 0, 0)
        dl.setSpacing(10)

        # Loudness mode
        loudness_row = QHBoxLayout()
        loudness_row.setSpacing(8)
        loudness_lbl = QLabel(_t("mode"))
        loudness_lbl.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 10pt; min-width: 60px;")
        loudness_row.addWidget(loudness_lbl)
        self._loudness_btns: dict[str, QPushButton] = {}
        for value in self._LOUDNESS_KEYS:
            label = _t(value)
            btn = QPushButton(label)
            btn.setFixedHeight(28)
            btn.setProperty("mode_value", value)
            btn.clicked.connect(lambda _, v=value: self._on_loudness(v))
            self._loudness_btns[value] = btn
            loudness_row.addWidget(btn)
        loudness_row.addStretch(1)
        dl.addLayout(loudness_row)
        self._refresh_loudness()

        # Level slider
        level_row = QHBoxLayout()
        level_row.setSpacing(10)
        level_lbl = QLabel(_t("level"))
        level_lbl.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 10pt; min-width: 60px;")
        level_row.addWidget(level_lbl)
        self._level_slider = _NoWheelSlider(Qt.Orientation.Horizontal)
        self._level_slider.setMinimum(0)
        self._level_slider.setMaximum(100)
        self._level_slider.setValue(int(self._state.get("level", 50)))
        self._level_slider.valueChanged.connect(self._on_level)
        level_row.addWidget(self._level_slider, 1)
        self._level_val = QLabel(str(int(self._state.get("level", 50))))
        self._level_val.setFixedWidth(28)
        self._level_val.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._level_val.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 10pt;")
        level_row.addWidget(self._level_val)
        dl.addLayout(level_row)

        root.addWidget(self._detail)
        self._detail.setVisible(self._state["enabled"])

    def apply_theme(self, t=None) -> None:
        """Restyle smart volume widget for the active theme."""
        _slider_qss = f"""
            QLabel {{ background: transparent; border: none; }}
            QSlider::groove:horizontal {{
                height: 4px; background: {_theme.c('BG_BUTTON')}; border-radius: 2px;
            }}
            QSlider::handle:horizontal {{
                background: {_theme.c('ACCENT')}; width: 14px; height: 14px;
                margin: -5px 0; border-radius: 7px;
            }}
            QSlider::sub-page:horizontal {{ background: {_theme.c('ACCENT')}; border-radius: 2px; }}
        """
        self.setStyleSheet(_slider_qss)
        self._refresh_loudness()

    def _refresh_loudness(self):
        active = self._state.get("loudness", "balanced")
        for value, btn in self._loudness_btns.items():
            selected = value == active
            btn.setStyleSheet(f"""
                QPushButton {{
                    background: {_theme.c('ACCENT') if selected else _theme.c('BG_BUTTON')};
                    color: {"#fff" if selected else _theme.c('TEXT_SECONDARY')};
                    border: 1px solid {_theme.c('ACCENT') if selected else _theme.c('BORDER')};
                    border-radius: 6px; padding: 0 12px; font-size: 10pt;
                }}
            """)

    def _on_toggle(self, checked):
        self._state["enabled"] = checked == Qt.CheckState.Checked
        _save_smart_volume(self._state)
        self._detail.setVisible(self._state["enabled"])
        self.state_changed.emit()

    def _on_loudness(self, value: str):
        self._state["loudness"] = value
        _save_smart_volume(self._state)
        self._refresh_loudness()
        self.state_changed.emit()

    def _on_level(self, value: int):
        self._state["level"] = float(value)
        _save_smart_volume(self._state)
        self._level_val.setText(str(value))
        self.state_changed.emit()

    def showEvent(self, event):
        # One setting for every channel, one widget per tab: another tab, a
        # preset or a profile may have changed it. Showing the old value also
        # meant writing it back on the next touch.
        super().showEvent(event)
        self.set_state(_load_smart_volume(), emit=False)

    def get_state(self) -> dict:
        return dict(self._state)

    def set_state(self, state: dict, emit: bool = True) -> None:
        if not state:
            return
        self._state.update(state)
        _save_smart_volume(self._state)
        self._toggle.blockSignals(True)
        self._toggle.setChecked(self._state.get("enabled", False))
        self._toggle.blockSignals(False)
        self._level_slider.blockSignals(True)
        self._level_slider.setValue(int(self._state.get("level", 50)))
        self._level_slider.blockSignals(False)
        self._level_val.setText(str(int(self._state.get("level", 50))))
        self._detail.setVisible(self._state.get("enabled", False))
        self._refresh_loudness()
        if emit:
            self.state_changed.emit()


# ── Micro processing persistence ──────────────────────────────────────────────

_MICRO_PROC_FILE = _CFG / "sonar_micro_processing.json"
_MICRO_PROC_DEFAULTS: dict = {
    "noiseCanceling":   {"enabled": False, "value": 0.9, "engine": "rnnoise"},
    "bgReduction":      {"enabled": False, "value": 0.0},
    "impactReduction":  {"enabled": False, "value": 0.0},
    "noiseGate":        {"enabled": False, "value": -60.0, "auto": False},
    "compressor":       {"enabled": False, "value": 0.0},
}


def _load_micro_proc() -> dict:
    if _MICRO_PROC_FILE.exists():
        try:
            saved = json.loads(_MICRO_PROC_FILE.read_text())
            result = {k: (dict(v) if isinstance(v, dict) else v)
                      for k, v in _MICRO_PROC_DEFAULTS.items()}
            for k, v in saved.items():
                if k in result and isinstance(result[k], dict) and isinstance(v, dict):
                    result[k] = {**result[k], **v}
                else:
                    result[k] = v
            return result
        except Exception:
            pass
    return {k: (dict(v) if isinstance(v, dict) else v)
            for k, v in _MICRO_PROC_DEFAULTS.items()}


def _save_micro_proc(state: dict) -> None:
    _CFG.mkdir(parents=True, exist_ok=True)
    _MICRO_PROC_FILE.write_text(json.dumps(state, indent=2))


# ── Waveform animation ────────────────────────────────────────────────────────

class _WaveformWidget(QWidget):
    """Animated two-phase waveform: noisy input (red) + processed output (grey)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(54)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._phase = 0.0
        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    def showEvent(self, event):
        super().showEvent(event)
        self._timer.start()

    def hideEvent(self, event):
        super().hideEvent(event)
        self._timer.stop()

    def _tick(self):
        self._phase = (self._phase + 0.12) % (2 * math.pi * 50)
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        mid = h / 2.0
        p.fillRect(self.rect(), QColor(BG_CARD))
        n = 260

        # Noisy input (red) — left 55 %
        path = QPainterPath()
        for i in range(n):
            t = i / (n - 1)
            x = t * w * 0.55
            amp = 14.0 * (0.6 + 0.4 * math.sin(t * math.pi))
            y = (mid + amp * (math.sin(self._phase + i * 0.19)
                               + 0.4 * math.sin(self._phase * 2.1 + i * 0.33)
                               + 0.15 * math.sin(self._phase * 3.7 + i * 0.57)))
            if i == 0:
                path.moveTo(x, y)
            else:
                path.lineTo(x, y)
        p.setPen(QPen(QColor("#C04040"), 1.5))
        p.drawPath(path)

        # Processed output (grey) — right 55 %
        path2 = QPainterPath()
        for i in range(n):
            t = i / (n - 1)
            x = w * 0.45 + t * w * 0.55
            amp = 5.0 * math.sin(self._phase * 0.6 + i * 0.09)
            y = mid + amp
            if i == 0:
                path2.moveTo(x, y)
            else:
                path2.lineTo(x, y)
        p.setPen(QPen(QColor("#5A7080"), 1.5))
        p.drawPath(path2)
        p.end()


# ── Shared card helpers ───────────────────────────────────────────────────────

def _micro_card_style() -> str:
    return f"""
        QLabel {{ background: transparent; border: none; }}
        QSlider::groove:horizontal {{
            height: 4px; background: {BG_BUTTON}; border-radius: 2px;
        }}
        QSlider::handle:horizontal {{
            background: {ACCENT}; width: 14px; height: 14px;
            margin: -5px 0; border-radius: 7px;
        }}
        QSlider::sub-page:horizontal {{ background: {ACCENT}; border-radius: 2px; }}
        QCheckBox {{ color: {TEXT_SECONDARY}; font-size: 9pt; background: transparent; }}
        QCheckBox::indicator {{
            width: 14px; height: 14px;
            border: 1px solid {BORDER}; border-radius: 3px; background: {BG_BUTTON};
        }}
        QCheckBox::indicator:checked {{ background: {ACCENT}; border-color: {ACCENT}; }}
    """


def _make_header_row(title: str, toggle) -> QHBoxLayout:
    row = QHBoxLayout()
    row.setSpacing(10)
    row.addWidget(toggle)
    lbl = QLabel(title)
    lbl.setStyleSheet(f"font-size: 10pt; font-weight: bold; color: {TEXT_PRIMARY};")
    row.addWidget(lbl)
    row.addStretch(1)
    return row


# ── AI Noise Cancellation card (RNNoise / DeepFilterNet) ──────────────────────

class _DeepFilterInstallWorker(QThread):
    """Fetch the DeepFilterNet LADSPA plugin off the UI thread. Emits
    done(ok, path) — the network download must never block the Qt loop."""
    done = Signal(bool, str)

    def run(self) -> None:
        try:
            from arctis_sound_manager.system_deps_checker import ensure_deepfilter_plugin
            path = ensure_deepfilter_plugin()
        except Exception:
            path = None
        self.done.emit(bool(path), path or "")


class _NoiseCancelingCard(QWidget):
    state_changed = Signal()

    # Cached at class level so we only hit the filesystem once per session.
    _rnnoise_available: bool | None = None
    _deepfilter_available: bool | None = None

    _ENGINES = (("rnnoise", "RNNoise (ClearCast)"), ("deepfilternet", "DeepFilterNet"))

    @classmethod
    def _check_rnnoise(cls) -> bool:
        if cls._rnnoise_available is None:
            cls._rnnoise_available = _find_ladspa_plugin("librnnoise*.so") is not None
        return cls._rnnoise_available

    @classmethod
    def _check_deepfilter(cls, refresh: bool = False) -> bool:
        if cls._deepfilter_available is None or refresh:
            from arctis_sound_manager.system_deps_checker import _find_best_deepfilter_ladspa
            cls._deepfilter_available = _find_best_deepfilter_ladspa() is not None
        return cls._deepfilter_available

    def _engine_available(self, engine: str) -> bool:
        return self._check_deepfilter() if engine == "deepfilternet" else self._check_rnnoise()

    def __init__(self, state: dict, parent=None):
        super().__init__(parent)
        self._state = state
        self._nc = state["noiseCanceling"]
        self._engine = self._nc.get("engine", "rnnoise")
        self._install_worker: _DeepFilterInstallWorker | None = None
        self._pending_enable = False
        self.setObjectName("microCard")
        self.setStyleSheet(_micro_card_style())

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 14, 20, 14)
        root.setSpacing(8)

        self._toggle = QToggle(is_checkbox=True)
        self._toggle.setChecked(self._nc["enabled"])
        root.addLayout(_make_header_row(_t("nc_title"), self._toggle))

        # ── Engine selector (RNNoise ↔ DeepFilterNet) ──
        engine_row = QHBoxLayout()
        engine_row.setSpacing(10)
        eng_lbl = QLabel(_t("nc_engine"))
        eng_lbl.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 9pt;")
        engine_row.addWidget(eng_lbl)
        self._engine_combo = NoWheelComboBox()
        for key, label in self._ENGINES:
            self._engine_combo.addItem(label, key)
        _idx = self._engine_combo.findData(self._engine)
        if _idx >= 0:
            self._engine_combo.setCurrentIndex(_idx)
        self._engine_combo.currentIndexChanged.connect(self._on_engine_changed)
        engine_row.addWidget(self._engine_combo, 1)
        root.addLayout(engine_row)

        # Status line: missing-plugin hint, or download progress.
        self._status_lbl = QLabel("")
        self._status_lbl.setWordWrap(True)
        self._status_lbl.setStyleSheet("color: #e8a000; font-size: 9pt; font-style: italic;")
        root.addWidget(self._status_lbl)

        self._waveform = _WaveformWidget(self)
        root.addWidget(self._waveform)

        slider_row = QHBoxLayout()
        slider_row.setSpacing(10)
        lbl_min = QLabel(_t("min"))
        lbl_min.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 9pt;")
        slider_row.addWidget(lbl_min)
        self._slider = _NoWheelSlider(Qt.Orientation.Horizontal)
        self._slider.setMinimum(0)
        self._slider.setMaximum(100)
        self._slider.setValue(int(self._nc["value"] * 100))
        self._slider.valueChanged.connect(self._on_slider)
        slider_row.addWidget(self._slider, 1)
        lbl_max = QLabel(_t("max"))
        lbl_max.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 9pt;")
        slider_row.addWidget(lbl_max)
        root.addLayout(slider_row)

        self._toggle.checkStateChanged.connect(self._on_toggle)
        self._refresh_engine_ui()

    # ── availability / UI state ──
    def _refresh_engine_ui(self) -> None:
        """Reflect the current engine's availability in the toggle + status line."""
        available = self._engine_available(self._engine)
        if self._engine == "rnnoise":
            # RNNoise is a system package ASM can't fetch — lock the toggle off
            # when it's missing so the user gets a clear reason, not a no-op.
            self._toggle.setEnabled(available)
            if not available:
                self._toggle.blockSignals(True)
                self._toggle.setChecked(False)
                self._toggle.blockSignals(False)
                self._nc["enabled"] = False
            self._status_lbl.setStyleSheet("color: #e8a000; font-size: 9pt; font-style: italic;")
            self._status_lbl.setText("" if available else _t("nc_rnnoise_missing"))
        else:  # deepfilternet — installable on demand, toggle stays usable
            self._toggle.setEnabled(True)
            self._status_lbl.setStyleSheet("color: #e8a000; font-size: 9pt; font-style: italic;")
            self._status_lbl.setText("" if available else _t("nc_dfn_not_installed"))
        self._set_enabled(self._nc["enabled"] and available)

    def _set_enabled(self, enabled: bool) -> None:
        self._slider.setEnabled(enabled)
        self._waveform.setVisible(enabled)

    def _revert_combo(self, engine: str) -> None:
        self._engine_combo.blockSignals(True)
        idx = self._engine_combo.findData(engine)
        if idx >= 0:
            self._engine_combo.setCurrentIndex(idx)
        self._engine_combo.blockSignals(False)

    # ── engine change ──
    def _on_engine_changed(self, _index: int) -> None:
        new_engine = self._engine_combo.currentData()
        if new_engine == self._engine:
            return
        if new_engine == "deepfilternet" and not self._check_deepfilter():
            # Offer to download the plugin. Commit the switch only once it lands
            # (in _on_deepfilter_installed); revert the combo if declined.
            if not self._prompt_install_deepfilter():
                self._revert_combo(self._engine)
            return
        self._engine = new_engine
        self._nc["engine"] = new_engine
        self._refresh_engine_ui()
        self.state_changed.emit()

    # ── toggle ──
    def _on_toggle(self, checked) -> None:
        # bool(Qt.CheckState.Unchecked) is True in PySide6 — compare explicitly
        # so the OFF state actually registers (same class of bug as issue #62).
        enabled = checked == Qt.CheckState.Checked
        if enabled and self._engine == "deepfilternet" and not self._check_deepfilter():
            # Turning DeepFilterNet on while its plugin is missing: don't enable
            # yet — offer the download, and enable once it succeeds.
            self._toggle.blockSignals(True)
            self._toggle.setChecked(False)
            self._toggle.blockSignals(False)
            self._prompt_install_deepfilter(enable_after=True)
            return
        self._nc["enabled"] = enabled
        self._set_enabled(enabled and self._engine_available(self._engine))
        self.state_changed.emit()

    def _on_slider(self, value: int) -> None:
        self._nc["value"] = value / 100.0
        self.state_changed.emit()

    def reload(self) -> None:
        """Show the state again after it was changed under the card."""
        for widget in (self._toggle, self._slider):
            widget.blockSignals(True)
        self._toggle.setChecked(self._nc["enabled"])
        self._slider.setValue(int(self._nc["value"] * 100))
        for widget in (self._toggle, self._slider):
            widget.blockSignals(False)
        self._refresh_engine_ui()

    # ── DeepFilterNet install flow ──
    def _prompt_install_deepfilter(self, enable_after: bool = False) -> bool:
        """Offer to download the DeepFilterNet plugin. Returns True when a
        download was started, False when declined or no prebuilt exists (the
        worker finalises state on completion)."""
        from PySide6.QtWidgets import QMessageBox
        from arctis_sound_manager.system_deps_checker import _deepfilter_asset
        if _deepfilter_asset() is None:
            QMessageBox.warning(self, "DeepFilterNet", _t("nc_dfn_no_prebuilt"))
            return False
        box = QMessageBox(self)
        box.setWindowTitle("DeepFilterNet")
        box.setIcon(QMessageBox.Icon.Question)
        box.setText(_t("nc_dfn_install_prompt"))
        box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        box.button(QMessageBox.StandardButton.Yes).setText(_t("nc_dfn_install_btn"))
        if box.exec() != QMessageBox.StandardButton.Yes:
            return False
        self._pending_enable = enable_after
        self._engine_combo.setEnabled(False)
        self._toggle.setEnabled(False)
        self._status_lbl.setStyleSheet("color: #4ea1ff; font-size: 9pt; font-style: italic;")
        self._status_lbl.setText(_t("nc_dfn_downloading"))
        worker = _DeepFilterInstallWorker()
        self._install_worker = worker
        worker.done.connect(self._on_deepfilter_installed)
        worker.finished.connect(lambda: setattr(self, "_install_worker", None))
        worker.start()
        return True

    @Slot(bool, str)
    def _on_deepfilter_installed(self, ok: bool, path: str) -> None:
        type(self)._deepfilter_available = ok
        self._engine_combo.setEnabled(True)
        if ok:
            self._engine = "deepfilternet"
            self._nc["engine"] = "deepfilternet"
            self._revert_combo("deepfilternet")
            if self._pending_enable:
                self._nc["enabled"] = True
                self._toggle.blockSignals(True)
                self._toggle.setChecked(True)
                self._toggle.blockSignals(False)
            self._refresh_engine_ui()
            self.state_changed.emit()
        else:
            self._status_lbl.setStyleSheet("color: #e8a000; font-size: 9pt; font-style: italic;")
            self._status_lbl.setText(_t("nc_dfn_install_failed"))
            self._engine = "rnnoise"
            self._nc["engine"] = "rnnoise"
            self._revert_combo("rnnoise")
            self._refresh_engine_ui()
        self._pending_enable = False


# ── Noise Reduction card ──────────────────────────────────────────────────────

class _NoiseReductionCard(QWidget):
    state_changed = Signal()

    def __init__(self, state: dict, parent=None):
        super().__init__(parent)
        self._state = state
        self.setObjectName("microCard")
        self.setStyleSheet(_micro_card_style())

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        title_row = QHBoxLayout()
        title = QLabel(_t("noise_reduction").upper())
        title.setStyleSheet(f"font-size: 10pt; font-weight: bold; color: {TEXT_PRIMARY};")
        title_row.addWidget(title)
        title_row.addStretch(1)
        root.addLayout(title_row)

        root.addLayout(self._slider_row("Background", "bgReduction"))
        root.addLayout(self._slider_row("Impact",     "impactReduction"))
        root.addStretch(1)

    def _slider_row(self, label: str, key: str) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(8)
        toggle = QToggle(is_checkbox=True)
        toggle.setChecked(self._state[key]["enabled"])
        # bool(Qt.CheckState.Unchecked) is True in PySide6 — compare explicitly,
        # otherwise this reduction could never be turned off (issue #62 class).
        toggle.checkStateChanged.connect(
            lambda c, k=key: self._on_toggle(k, c == Qt.CheckState.Checked))
        row.addWidget(toggle)
        lbl = QLabel(label)
        lbl.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 9pt; min-width: 68px;")
        row.addWidget(lbl)
        slider = _NoWheelSlider(Qt.Orientation.Horizontal)
        slider.setMinimum(0)
        slider.setMaximum(100)
        slider.setValue(int(self._state[key]["value"] * 100))
        slider.valueChanged.connect(lambda v, k=key: self._on_slider(k, v))
        row.addWidget(slider, 1)
        val_lbl = QLabel(f"{self._state[key]['value']:.2f}")
        val_lbl.setFixedWidth(34)
        val_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        val_lbl.setStyleSheet(f"color: {TEXT_PRIMARY}; font-size: 9pt;")
        row.addWidget(val_lbl)
        setattr(self, f"_val_{key}", val_lbl)
        setattr(self, f"_toggle_{key}", toggle)
        setattr(self, f"_slider_{key}", slider)
        return row

    def reload(self) -> None:
        """Show the state again after it was changed under the card."""
        for key in ("bgReduction", "impactReduction"):
            toggle = getattr(self, f"_toggle_{key}")
            slider = getattr(self, f"_slider_{key}")
            for widget in (toggle, slider):
                widget.blockSignals(True)
            toggle.setChecked(self._state[key]["enabled"])
            slider.setValue(int(self._state[key]["value"] * 100))
            for widget in (toggle, slider):
                widget.blockSignals(False)
            getattr(self, f"_val_{key}").setText(f"{self._state[key]['value']:.2f}")

    def _on_toggle(self, key: str, enabled: bool):
        self._state[key]["enabled"] = enabled
        self.state_changed.emit()

    def _on_slider(self, key: str, value: int):
        v = value / 100.0
        self._state[key]["value"] = v
        lbl = getattr(self, f"_val_{key}", None)
        if lbl:
            lbl.setText(f"{v:.2f}")
        self.state_changed.emit()


# ── Noise Gate card ───────────────────────────────────────────────────────────

class _NoiseGateCard(QWidget):
    state_changed = Signal()

    def __init__(self, state: dict, parent=None):
        super().__init__(parent)
        self._state = state
        self.setObjectName("microCard")
        self.setStyleSheet(_micro_card_style())

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        self._toggle = QToggle(is_checkbox=True)
        self._toggle.setChecked(state["noiseGate"]["enabled"])
        self._toggle.checkStateChanged.connect(self._on_toggle)
        root.addLayout(_make_header_row(_t("noise_gate").upper(), self._toggle))

        # Threshold slider
        seuil_row = QHBoxLayout()
        seuil_row.setSpacing(8)
        seuil_lbl = QLabel(_t("threshold"))
        seuil_lbl.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 9pt; min-width: 36px;")
        seuil_row.addWidget(seuil_lbl)
        self._seuil = _NoWheelSlider(Qt.Orientation.Horizontal)
        self._seuil.setMinimum(-600)    # -60.0 dB × 10
        self._seuil.setMaximum(-100)    # -10.0 dB × 10
        self._seuil.setValue(int(state["noiseGate"]["value"] * 10))
        self._seuil.valueChanged.connect(self._on_seuil)
        seuil_row.addWidget(self._seuil, 1)
        self._seuil_val = QLabel(f'{state["noiseGate"]["value"]:.1f} dB')
        self._seuil_val.setFixedWidth(60)
        self._seuil_val.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._seuil_val.setStyleSheet(f"color: {TEXT_PRIMARY}; font-size: 9pt;")
        seuil_row.addWidget(self._seuil_val)
        root.addLayout(seuil_row)

        # Auto checkbox
        self._auto_cb = QCheckBox(_t("noise_gate_auto"))
        self._auto_cb.setChecked(state["noiseGate"]["auto"])
        self._auto_cb.toggled.connect(self._on_auto)
        root.addWidget(self._auto_cb)

        root.addStretch(1)
        self._set_enabled(state["noiseGate"]["enabled"])

    def _set_enabled(self, enabled: bool):
        self._seuil.setEnabled(enabled and not self._state["noiseGate"]["auto"])
        self._auto_cb.setEnabled(enabled)

    def _on_toggle(self, checked):
        # bool(Qt.CheckState.Unchecked) is True in PySide6 — compare explicitly
        # so the OFF state actually registers (same class of bug as issue #62).
        enabled = checked == Qt.CheckState.Checked
        self._state["noiseGate"]["enabled"] = enabled
        self._set_enabled(enabled)
        self.state_changed.emit()

    def _on_seuil(self, value: int):
        db = value / 10.0
        self._state["noiseGate"]["value"] = db
        self._seuil_val.setText(f"{db:.1f} dB")
        self.state_changed.emit()

    def _on_auto(self, checked: bool):
        self._state["noiseGate"]["auto"] = checked
        self._seuil.setEnabled(self._state["noiseGate"]["enabled"] and not checked)
        self.state_changed.emit()

    def reload(self) -> None:
        """Show the state again after it was changed under the card."""
        gate = self._state["noiseGate"]
        for widget in (self._toggle, self._seuil, self._auto_cb):
            widget.blockSignals(True)
        self._toggle.setChecked(gate["enabled"])
        self._seuil.setValue(int(gate["value"] * 10))
        self._auto_cb.setChecked(gate["auto"])
        for widget in (self._toggle, self._seuil, self._auto_cb):
            widget.blockSignals(False)
        self._seuil_val.setText(f'{gate["value"]:.1f} dB')
        self._set_enabled(gate["enabled"])


# ── Compressor / Volume Stabilizer card ───────────────────────────────────────

class _CompressorCard(QWidget):
    state_changed = Signal()

    def __init__(self, state: dict, parent=None):
        super().__init__(parent)
        self._state = state
        self.setObjectName("microCard")
        self.setStyleSheet(_micro_card_style())

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 14, 20, 14)
        root.setSpacing(10)

        self._toggle = QToggle(is_checkbox=True)
        self._toggle.setChecked(state["compressor"]["enabled"])
        self._toggle.checkStateChanged.connect(self._on_toggle)
        root.addLayout(_make_header_row(_t("compressor").upper(), self._toggle))

        self._detail = QWidget()
        self._detail.setStyleSheet("background: transparent;")
        dl = QHBoxLayout(self._detail)
        dl.setContentsMargins(0, 0, 0, 0)
        dl.setSpacing(10)
        niv_lbl = QLabel(_t("level"))
        niv_lbl.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 9pt; min-width: 52px;")
        dl.addWidget(niv_lbl)
        self._slider = _NoWheelSlider(Qt.Orientation.Horizontal)
        self._slider.setMinimum(0)
        self._slider.setMaximum(100)
        self._slider.setValue(int(state["compressor"]["value"] * 100))
        self._slider.valueChanged.connect(self._on_slider)
        dl.addWidget(self._slider, 1)
        self._val_lbl = QLabel(f'{state["compressor"]["value"]:.2f}')
        self._val_lbl.setFixedWidth(36)
        self._val_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._val_lbl.setStyleSheet(f"color: {TEXT_PRIMARY}; font-size: 9pt;")
        dl.addWidget(self._val_lbl)
        root.addWidget(self._detail)

        self._set_enabled(state["compressor"]["enabled"])

    def _set_enabled(self, enabled: bool):
        self._detail.setVisible(enabled)

    def _on_toggle(self, checked):
        # bool(Qt.CheckState.Unchecked) is True in PySide6 — compare explicitly
        # so the OFF state actually registers (same class of bug as issue #62).
        enabled = checked == Qt.CheckState.Checked
        self._state["compressor"]["enabled"] = enabled
        self._set_enabled(enabled)
        self.state_changed.emit()

    def _on_slider(self, value: int):
        v = value / 100.0
        self._state["compressor"]["value"] = v
        self._val_lbl.setText(f"{v:.2f}")
        self.state_changed.emit()

    def reload(self) -> None:
        """Show the state again after it was changed under the card."""
        comp = self._state["compressor"]
        for widget in (self._toggle, self._slider):
            widget.blockSignals(True)
        self._toggle.setChecked(comp["enabled"])
        self._slider.setValue(int(comp["value"] * 100))
        for widget in (self._toggle, self._slider):
            widget.blockSignals(False)
        self._val_lbl.setText(f'{comp["value"]:.2f}')
        self._set_enabled(comp["enabled"])


# ── Sonar Micro widget ────────────────────────────────────────────────────────

class SonarMicroWidget(SonarChannelWidget):
    """Micro tab: EQ preset + ClearCast + Noise Reduction + Noise Gate + Compressor."""

    def __init__(self, parent=None):
        super().__init__("micro", parent)
        self._micro_state = _load_micro_proc()
        root = self._root_layout

        # Réduire l'écart entre l'EQ et les cartes de traitement
        root.setSpacing(8)

        # ── Micro processing card ────────────────────────────────────────────
        micro_settings = QWidget()
        micro_settings.setObjectName("microSettingsCard")
        micro_settings.setStyleSheet(f"""
            QWidget#microSettingsCard {{
                background-color: {BG_CARD};
                border: 1px solid {BORDER};
                border-radius: 12px;
            }}
        """)
        msl = QVBoxLayout(micro_settings)
        msl.setContentsMargins(0, 0, 0, 0)
        msl.setSpacing(0)

        self._nc_card = _NoiseCancelingCard(self._micro_state)
        self._nc_card.state_changed.connect(self._on_micro_changed)
        msl.addWidget(self._nc_card)

        sep1 = QFrame()
        sep1.setFrameShape(QFrame.Shape.HLine)
        sep1.setStyleSheet(f"background: {BORDER}; border: none; max-height: 1px;")
        msl.addWidget(sep1)

        # Noise Reduction + Noise Gate side by side
        side = QWidget()
        side.setStyleSheet("background: transparent;")
        side_hl = QHBoxLayout(side)
        side_hl.setContentsMargins(20, 12, 20, 12)
        side_hl.setSpacing(8)
        self._nr_card = _NoiseReductionCard(self._micro_state)
        self._ng_card = _NoiseGateCard(self._micro_state)
        self._nr_card.state_changed.connect(self._on_micro_changed)
        self._ng_card.state_changed.connect(self._on_micro_changed)
        side_hl.addWidget(self._nr_card, 6)
        side_hl.addWidget(self._ng_card, 4)
        msl.addWidget(side)

        sep2 = QFrame()
        sep2.setFrameShape(QFrame.Shape.HLine)
        sep2.setStyleSheet(f"background: {BORDER}; border: none; max-height: 1px;")
        msl.addWidget(sep2)

        self._comp_card = _CompressorCard(self._micro_state)
        self._comp_card.state_changed.connect(self._on_micro_changed)
        msl.addWidget(self._comp_card)

        root.addWidget(micro_settings)
        root.addStretch(1)
        self._preset_bar.processing_loaded.connect(self._on_preset_processing)

        # Generate sonar-micro-eq.conf if it doesn't exist yet (first run)
        _micro_conf = Path.home() / ".config" / "pipewire" / "filter-chain.conf.d" / "sonar-micro-eq.conf"
        if not _micro_conf.exists():
            self._schedule_apply()

    def _on_preset_processing(self, processing: dict) -> None:
        """A Sonar preset sets the micro processing too, as it does in GG.

        The cards hold references to the inner dicts, so update them in place.
        The apply _on_preset_selected scheduled picks the new state up.
        """
        for key, values in processing.items():
            self._micro_state.setdefault(key, {}).update(values)
        _save_micro_proc(self._micro_state)
        for card in (self._nc_card, self._nr_card, self._ng_card, self._comp_card):
            card.reload()
        self._schedule_apply()

    def _on_micro_changed(self):
        _save_micro_proc(self._micro_state)
        # Re-generate filter-chain conf (EQ part — DSP for noise/gate pending plugins)
        self._schedule_apply()


# ── Sonar page (top-level) ────────────────────────────────────────────────────

class _SafeModeResetWorker(QThread):
    """Off-UI-thread reset of filter-chain safe mode (issue #88).

    The daemon call restores the EQ configs and restarts the filter-chain,
    which blocks — so it must not run on the Qt UI thread."""
    done = Signal(bool)

    def run(self) -> None:
        from arctis_sound_manager.gui.dbus_wrapper import DbusWrapper
        ok = DbusWrapper.reset_filter_chain_safe_mode_sync()
        self.done.emit(ok)


class _StreamGuardBar(QFrame):
    """Pick which Sonar channels are allowed into a screen share.

    Discord creates its own capture node when a share starts and links every
    playback stream into it, so without this the whole system — browser tabs,
    the Chat channel, notifications — goes out to the call. The guard daemon
    (``asm-stream-guard``) enforces the choice made here; this widget only
    writes the config, which the daemon re-reads on change.
    """

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("streamGuardBar")

        cfg = load_guard_config()
        self._writing = False

        row = QHBoxLayout(self)
        row.setContentsMargins(14, 8, 14, 8)
        row.setSpacing(12)

        # is_checkbox=True matches every other toggle in the app: the track is
        # painted in the accent colour while on, which is what makes "guard is
        # active" readable at a glance rather than just the knob position.
        self._enable = QToggle(is_checkbox=True)
        self._enable.setChecked(cfg.enabled)
        self._enable.stateChanged.connect(self._on_changed)
        row.addWidget(self._enable)

        self._title = QLabel(_t("stream_guard"))
        self._title.setStyleSheet(f"color: {TEXT_PRIMARY}; font-size: 11pt; font-weight: bold;")
        row.addWidget(self._title)

        self._boxes: dict[str, QCheckBox] = {}
        for channel in ("game", "media", "aux", "chat"):
            cb = QCheckBox(_t(channel))
            cb.setChecked(channel in cfg.channels)
            cb.stateChanged.connect(self._on_changed)
            self._boxes[channel] = cb
            row.addWidget(cb)

        row.addStretch(1)

        self._hint = QLabel(_t("stream_guard_hint"))
        self._hint.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 9pt;")
        row.addWidget(self._hint)

        self._sync_enabled_state()
        self.apply_theme()

    def _sync_enabled_state(self) -> None:
        for cb in self._boxes.values():
            cb.setEnabled(self._enable.isChecked())

    def _on_changed(self, *_args) -> None:
        # Qt emits stateChanged while we are repopulating the widgets; without
        # this the save would race with its own reload.
        if self._writing:
            return
        self._writing = True
        try:
            self._sync_enabled_state()
            channels = tuple(ch for ch, cb in self._boxes.items() if cb.isChecked())
            try:
                save_guard_config(GuardConfig(enabled=self._enable.isChecked(),
                                              channels=channels))
            except OSError as exc:
                import logging
                logging.getLogger(__name__).warning(
                    "Could not save stream guard config: %s", exc
                )
        finally:
            self._writing = False

    def apply_theme(self, t=None) -> None:
        self.setStyleSheet(f"""
            QFrame#streamGuardBar {{
                background-color: {_theme.c('BG_CARD')};
                border: 1px solid {_theme.c('BORDER')};
                border-radius: 10px;
            }}
            QFrame#streamGuardBar QCheckBox {{
                background: transparent;
                color: {_theme.c('TEXT_PRIMARY')};
                font-size: 10pt;
                spacing: 6px;
            }}
            QFrame#streamGuardBar QCheckBox::indicator {{
                width: 16px;
                height: 16px;
                border: 1px solid {_theme.c('BORDER')};
                border-radius: 4px;
                background-color: {_theme.c('TOGGLE_OFF')};
            }}
            QFrame#streamGuardBar QCheckBox::indicator:checked {{
                background-color: {_theme.c('TOGGLE_ON')};
                border-color: {_theme.c('TOGGLE_ON')};
            }}
            QFrame#streamGuardBar QCheckBox:disabled {{
                color: {_theme.c('TEXT_SECONDARY')};
            }}
        """)
        self._title.setStyleSheet(
            f"color: {_theme.c('TEXT_PRIMARY')}; font-size: 11pt; font-weight: bold; "
            f"background: transparent;"
        )
        self._hint.setStyleSheet(
            f"color: {_theme.c('TEXT_SECONDARY')}; font-size: 9pt; background: transparent;"
        )


class _AutoGamePresetBar(QFrame):
    """Opt-in switch: apply a Sonar Game preset automatically per detected game.

    The tray process polls ``game_presets.is_enabled()`` on every tick, so this
    widget only has to persist the choice (the tray resets itself on disable)."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("autoGamePresetBar")
        from arctis_sound_manager import game_presets as gp
        self._gp = gp

        row = QHBoxLayout(self)
        row.setContentsMargins(14, 8, 14, 8)
        row.setSpacing(12)

        self._toggle = QToggle(is_checkbox=True)
        try:
            self._toggle.setChecked(bool(gp.is_enabled()))
        except Exception:
            pass
        self._toggle.stateChanged.connect(self._on_changed)
        row.addWidget(self._toggle)

        self._title = QLabel(_t("auto_game_preset"))
        row.addWidget(self._title)
        row.addStretch(1)

        self._hint = QLabel(_t("auto_game_preset_hint"))
        self._hint.setWordWrap(True)
        row.addWidget(self._hint, 2)
        self.setToolTip(_t("auto_game_preset_hint"))
        self.apply_theme()

    def _on_changed(self, *_args) -> None:
        try:
            self._gp.set_enabled(self._toggle.isChecked())
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning("Could not save auto game preset: %s", exc)

    def apply_theme(self, t=None) -> None:
        self.setStyleSheet(f"""
            QFrame#autoGamePresetBar {{
                background-color: {_theme.c('BG_CARD')};
                border: 1px solid {_theme.c('BORDER')};
                border-radius: 10px;
            }}
        """)
        self._title.setStyleSheet(
            f"color: {_theme.c('TEXT_PRIMARY')}; font-size: 11pt; font-weight: bold; "
            f"background: transparent;"
        )
        self._hint.setStyleSheet(
            f"color: {_theme.c('TEXT_SECONDARY')}; font-size: 9pt; background: transparent;"
        )


def _channel_tabs_qss() -> str:
    """Folder tabs joined to the panel under them.

    The selected tab takes the panel's colour, an accent line on top and no
    bottom edge, and overlaps the panel's border by a pixel: it reads as the
    lid of the box below, so it is plain which channel the EQ is for. Before,
    the panel had no border at all and the tabs looked like a row of buttons
    sitting above unrelated cards.
    """
    return f"""
        QTabWidget::pane {{
            border: 1px solid {_theme.c('BORDER')};
            border-radius: 10px;
            background: transparent;
            top: -1px;
            padding: 12px;
        }}
        QTabWidget::tab-bar {{
            /* Set in from the panel's rounded corner, like a folder tab. Flush
               with the edge, the first tab's border had to meet the panel's
               exactly, and the platform style places the bar unless told
               (Breeze a pixel right): a visible step where they met. */
            left: 14px;
        }}
        QTabBar::tab {{
            background: transparent;
            color: {_theme.c('TEXT_SECONDARY')};
            border: 1px solid transparent;
            border-bottom: none;
            border-top-left-radius: 8px;
            border-top-right-radius: 8px;
            padding: 7px 20px;
            margin-right: 0;
            font-size: 11pt;
        }}
        QTabBar::tab:!selected {{
            /* The tabs cover the row the panel's top border is drawn in, so
               an unselected tab draws that line itself; without it the panel
               had no top edge from the first tab to the last. No gap between
               tabs, or the line breaks there. */
            border-bottom: 1px solid {_theme.c('BORDER')};
        }}
        QTabBar::tab:selected {{
            background: {_theme.c('BG_MAIN')};
            color: {_theme.c('TEXT_PRIMARY')};
            border: 1px solid {_theme.c('BORDER')};
            border-top: 2px solid {_theme.c('ACCENT')};
            border-bottom: 1px solid {_theme.c('BG_MAIN')};
            font-weight: bold;
        }}
        QTabBar::tab:!selected:hover {{
            background: {_theme.c('BG_BUTTON')};
            color: {_theme.c('TEXT_PRIMARY')};
        }}
    """


def _micro_source_qss() -> str:
    return f"""
        QWidget {{ background-color: {_theme.c('BG_MAIN')}; color: {_theme.c('TEXT_PRIMARY')}; }}
        QLabel  {{ background-color: transparent; color: {_theme.c('TEXT_SECONDARY')}; font-size: 10pt; }}
    """


class _FitTabWidget(QTabWidget):
    """A QTabWidget as tall as its open tab, not its tallest one.

    QTabWidget sizes itself from every page (ignoring their size policies),
    so the channel tabs all got the height of the tallest — Media with
    Spatial Audio expanded, or Micro — and the shorter ones a band of empty
    frame under their settings. The tab bar and frame around the pages are
    kept as Qt computes them; only the page part follows the open tab.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        # Never taller than it asks for: QTabWidget expands by default and
        # would soak up spare page height into the frame again.
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)

    def _fit(self, base: QSize, page_hint) -> QSize:
        current = self.currentWidget()
        if current is None or self.count() == 0:
            return base
        tallest = max(page_hint(self.widget(i)).height() for i in range(self.count()))
        chrome = base.height() - tallest
        return QSize(base.width(), chrome + page_hint(current).height())

    def sizeHint(self) -> QSize:  # noqa: N802 — Qt's name
        return self._fit(super().sizeHint(), lambda w: w.sizeHint())

    def minimumSizeHint(self) -> QSize:  # noqa: N802 — Qt's name
        return self._fit(super().minimumSizeHint(), lambda w: w.minimumSizeHint())


def _repair_stale_configs() -> None:
    """check_and_fix_stale_configs(), and the restart a fix needs."""
    import logging
    log = logging.getLogger(__name__)
    try:
        fixed, needs_pw_restart = check_and_fix_stale_configs()
        if not fixed:
            return
        if needs_pw_restart:
            # One-time migration: static HeSuVi was in pipewire.conf.d and created a
            # duplicate node that silenced the Game channel.  A full PipeWire restart
            # is required to unload the old node; subsequent runs won't need this.
            log.info("Stale static HeSuVi config removed — restarting PipeWire to clear duplicate node")
            sc.restart("pipewire", "wireplumber", "pipewire-pulse", "filter-chain", timeout=20)
        else:
            log.info("Stale Sonar configs fixed, restarting filter-chain")
            sc.restart("filter-chain", timeout=15)
    except Exception:  # noqa: BLE001 — a background check must not take the GUI down
        log.warning("Sonar config check failed", exc_info=True)


class SonarPage(QWidget):
    def __init__(self, embedded: bool = False, parent: QWidget | None = None):
        super().__init__(parent)
        self._safe_mode_worker: _SafeModeResetWorker | None = None

        # Anti-amplification state for boost/smart global apply (1a)
        self._apply_all_worker: _ApplyAllWorker | None = None
        self._pending_apply_all: bool = False

        # The stale-config check (_repair_stale_configs) is not run here: the
        # page is now built in the background, often at login inside the
        # tray's prebuild, and a fix ends in a filter-chain or PipeWire
        # restart. QMainApp runs it when the window is first shown, as it
        # used to happen when the window was built on that first open.

        self.setStyleSheet(f"background-color: {BG_MAIN};")

        root = QVBoxLayout(self)
        root.setContentsMargins(0 if embedded else 36, 0 if embedded else 28, 0 if embedded else 36, 0 if embedded else 28)
        root.setSpacing(0)

        if not embedded:
            title = QLabel(_t("app_name"))
            title.setStyleSheet(f"color: {TEXT_PRIMARY}; font-size: 28pt; font-weight: bold; background: transparent;")
            root.addWidget(title)
            root.addSpacing(4)

            subtitle = QLabel(_t("sonar"))
            subtitle.setStyleSheet(f"color: {TEXT_SECONDARY}; font-size: 20pt; font-weight: bold; background: transparent;")
            root.addWidget(subtitle)
            root.addSpacing(20)

        # ── Safe-mode banner (issue #88) ──────────────────────────────────────
        # Shown only while the filter-chain crash-loop safety latch has disabled
        # the EQ. Gives the user a one-click way to re-enable it once the cause
        # is gone (the auto-recovery only fires on an ASM/PipeWire version bump).
        self._safe_mode_banner = self._build_safe_mode_banner()
        root.addWidget(self._safe_mode_banner)
        self._safe_mode_timer = QTimer(self)
        self._safe_mode_timer.setInterval(3000)
        self._safe_mode_timer.timeout.connect(self._refresh_safe_mode_banner)
        # Runs only while the page is shown (showEvent / hideEvent below): the
        # banner is invisible with the window closed, so a 3 s poll of the
        # marker file there is wasted wakeups. showEvent re-reads it at once.
        self._refresh_safe_mode_banner()

        # ── Screen-share guard ────────────────────────────────────────────────
        # Sits above the tabs because it is a cross-channel decision: it says
        # which of the channels below are allowed out to a Discord screen share.
        self._stream_guard_bar = _StreamGuardBar()
        root.addWidget(self._stream_guard_bar)
        self._auto_game_preset_bar = _AutoGamePresetBar()
        root.addWidget(self._auto_game_preset_bar)
        root.addSpacing(12)

        # ── Channel tabs ──────────────────────────────────────────────────────
        self._tabs = _FitTabWidget()
        self._tabs.setStyleSheet(_channel_tabs_qss())

        self._game_widget   = SonarChannelWidget("game")
        self._media_widget  = SonarChannelWidget("media")
        # Same shape as media — 8 channels through the spatial stage — so it
        # gets the same widget and the same game presets (#209).
        self._aux_widget    = SonarChannelWidget("aux")
        self._chat_widget   = SonarChannelWidget("chat")
        self._micro_widget  = SonarMicroWidget()
        self._output_widget = SonarChannelWidget("output")

        # Live device picker for the Output channel. It was previously only
        # settable in Settings and invisible here, which left a user on
        # Bluetooth earbuds with no way to see where the channel was pointing.
        self._output_selector = OutputSelector()
        # A user pick is a decision and is persisted; an automatic fallback or
        # a returning configured device only moves the live link. Conflating
        # the two used to overwrite external_output_device with the headset
        # whenever a monitor went to sleep: the monitor came back but the
        # saved choice did not.
        self._output_selector.target_changed.connect(self._on_output_device_changed)
        self._output_selector.configured_target_changed.connect(self._sync_output_target)
        self._output_selector.live_target_changed.connect(
            self._on_output_live_target_changed)
        _out_layout = self._output_widget.layout()
        if _out_layout is not None:
            _out_layout.insertWidget(0, self._output_selector)

        # Same idea for the other four channels (#262): "send this channel
        # elsewhere" used to live only on the Channels page combo, which is
        # retired now that every channel has its device picker here instead.
        self._game_output_selector = ChannelOutputSelector("game")
        self._chat_output_selector = ChannelOutputSelector("chat")
        self._media_output_selector = ChannelOutputSelector("media")
        self._aux_output_selector = ChannelOutputSelector("aux")
        for widget, selector in (
            (self._game_widget, self._game_output_selector),
            (self._chat_widget, self._chat_output_selector),
            (self._media_widget, self._media_output_selector),
            (self._aux_widget, self._aux_output_selector),
        ):
            layout = widget.layout()
            if layout is not None:
                layout.insertWidget(0, selector)

        # And the microphone the Micro chain listens to. Every other channel
        # had its device on top of its tab; this one only had it in Settings,
        # so on the tab where you tune the mic there was no way to pick it.
        # The same setting as the one in Settings: both read it from the
        # settings push and write it through change_setting.
        self._micro_source = QSettingsWidget(
            None, None, "general", keys=("micro_input_source",), compact=True)
        _micro_layout = self._micro_widget.layout()
        if _micro_layout is not None:
            _micro_layout.insertWidget(0, self._micro_source, 0, Qt.AlignmentFlag.AlignLeft)

        self._tabs.addTab(self._game_widget,   _t("game"))
        self._tabs.addTab(self._media_widget,  _t("media"))
        self._tabs.addTab(self._aux_widget,    _t("aux"))
        self._tabs.addTab(self._chat_widget,   _t("chat"))
        self._tabs.addTab(self._micro_widget,  _t("micro"))
        self._tabs.addTab(self._output_widget, _t("output"))

        # The frame hugs the open tab: a QTabWidget is as tall as its tallest
        # tab (Media with Spatial Audio expanded), which left a large empty
        # band inside the frame under the shorter ones. Spare page height goes
        # below the frame instead.
        self._tabs.currentChanged.connect(self._fit_tabs_to_current)
        self._fit_tabs_to_current(self._tabs.currentIndex())
        # Top-aligned: a layout centres a widget that is shorter than the slot
        # it was given, and the tabs then jumped up and down with the height
        # of the open tab.
        root.addWidget(self._tabs, 0, Qt.AlignmentFlag.AlignTop)
        root.addStretch(1)

        # Load external output target from settings
        self._load_output_target()

        # Debounce the daemon-side Spatial Audio apply (#169): the Immersion/
        # Distance sliders emit state_changed on every tick while dragged, but
        # the daemon has to regenerate the HeSuVi conf and (if it changed)
        # restart the filter-chain — far too heavy to run per tick. Coalesce to
        # a single call once the user settles, shared by both channels since the
        # daemon regenerates game AND media from their JSON in one pass.
        self._spatial_apply_timer = QTimer(self)
        self._spatial_apply_timer.setSingleShot(True)
        self._spatial_apply_timer.setInterval(_SPATIAL_APPLY_DELAY)
        self._spatial_apply_timer.timeout.connect(self._apply_spatial_audio_daemon)

        # ── Connect settings signals from tab widgets ────────────────────────
        self._game_widget._spatial.state_changed.connect(self._on_spatial_changed)
        self._game_widget._boost.state_changed.connect(self._on_boost_changed)
        self._game_widget._smart.state_changed.connect(self._on_smart_changed)
        self._media_widget._spatial.state_changed.connect(self._on_media_spatial_changed)
        self._aux_widget._spatial.state_changed.connect(self._on_aux_spatial_changed)
        self._aux_widget._boost.state_changed.connect(self._on_boost_changed)
        self._aux_widget._smart.state_changed.connect(self._on_smart_changed)
        self._media_widget._boost.state_changed.connect(self._on_boost_changed)
        self._media_widget._smart.state_changed.connect(self._on_smart_changed)
        self._chat_widget._boost.state_changed.connect(self._on_boost_changed)
        self._chat_widget._smart.state_changed.connect(self._on_smart_changed)

        # Apply the currently-active theme so a saved non-default theme renders
        # correctly on first paint.
        self.apply_theme()

    # ── Safe-mode banner (issue #88) ──────────────────────────────────────────
    def _build_safe_mode_banner(self) -> QFrame:
        banner = QFrame()
        banner.setObjectName("safeModeBanner")
        banner.setStyleSheet(
            "#safeModeBanner {"
            f"  background: {BG_CARD};"
            "   border: 1px solid #e6a817;"
            "   border-left: 4px solid #e6a817;"
            "   border-radius: 8px;"
            "}"
        )
        lay = QHBoxLayout(banner)
        lay.setContentsMargins(14, 10, 12, 10)
        lay.setSpacing(12)

        self._safe_mode_label = QLabel(_t("safe_mode_banner"))
        self._safe_mode_label.setWordWrap(True)
        self._safe_mode_label.setStyleSheet(
            f"color: {TEXT_PRIMARY}; font-size: 10pt; background: transparent; border: none;")
        lay.addWidget(self._safe_mode_label, 1)

        self._safe_mode_btn = QPushButton(_t("safe_mode_reset_btn"))
        self._safe_mode_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._safe_mode_btn.setStyleSheet(
            "QPushButton {"
            "  background: #e6a817; color: #1a1a1a; font-weight: bold;"
            "  border: none; border-radius: 6px; padding: 7px 16px; font-size: 10pt;"
            "}"
            "QPushButton:hover { background: #f2b62a; }"
            "QPushButton:disabled { background: #7a6320; color: #cccccc; }"
        )
        self._safe_mode_btn.clicked.connect(self._on_reset_safe_mode)
        lay.addWidget(self._safe_mode_btn)

        banner.setVisible(False)
        return banner

    def showEvent(self, event) -> None:  # noqa: N802 (Qt override)
        super().showEvent(event)
        # Catch up on whatever changed while hidden, then resume the poll.
        self._refresh_safe_mode_banner()
        self._safe_mode_timer.start()

    def hideEvent(self, event) -> None:  # noqa: N802 (Qt override)
        super().hideEvent(event)
        self._safe_mode_timer.stop()

    def _refresh_safe_mode_banner(self) -> None:
        """Poll the on-disk safe-mode marker and show/hide the banner."""
        try:
            armed = is_filter_chain_safe_mode_armed()
        except Exception:
            armed = False
        # Don't flip visibility back while a reset is mid-flight.
        if self._safe_mode_worker is not None:
            return
        self._safe_mode_banner.setVisible(armed)

    def _on_reset_safe_mode(self) -> None:
        if self._safe_mode_worker is not None:
            return
        self._safe_mode_btn.setEnabled(False)
        self._safe_mode_btn.setText(_t("safe_mode_reset_btn_working"))
        self._safe_mode_worker = _SafeModeResetWorker()
        self._safe_mode_worker.done.connect(self._on_safe_mode_reset_done)
        self._safe_mode_worker.finished.connect(self._on_safe_mode_worker_finished)
        self._safe_mode_worker.start()

    def _on_safe_mode_reset_done(self, ok: bool) -> None:
        self._safe_mode_btn.setEnabled(True)
        self._safe_mode_btn.setText(_t("safe_mode_reset_btn"))
        # Hide immediately on success; the timer confirms from the marker.
        if ok and not is_filter_chain_safe_mode_armed():
            self._safe_mode_banner.setVisible(False)

    def _on_safe_mode_worker_finished(self) -> None:
        worker = self._safe_mode_worker
        self._safe_mode_worker = None
        if worker is not None:
            worker.deleteLater()
        self._refresh_safe_mode_banner()

    @staticmethod
    def _canonical_device_id(node_name: str) -> str:
        """The id the rest of ASM stores for an output device.

        ``dbus_service._device_list`` builds every option as ``nick or
        node_name``, and both the Channels tab and the Settings page key their
        combo items on that. OutputSelector works in ``node.name`` — it has to,
        the graph does — so persisting its value verbatim wrote an id those
        combos could not find: picking a device in the Equalizer changed the
        setting, the daemon re-aimed the chain, and the other two views simply
        did not move, because ``findData()`` matched nothing.

        The routing side is unaffected: resolvers match either spelling, which
        is why this only ever showed up as a display bug.

        Except where several sinks share the nick: every output of one USB
        card is "USB Audio", the list then keys them by node.name (#339), and
        storing the nick made the choice ambiguous again — the daemon resolved
        it to whichever output came first (an unconnected S/PDIF jack, where
        the user had picked the speakers). The same rule as the list: the nick
        only when it names this sink alone.
        """
        try:
            import pulsectl
            from arctis_sound_manager.pw_utils import sink_identity, unstable_nicks
            with pulsectl.Pulse("asm-output-canonical") as pulse:
                sinks = pulse.sink_list()
                unstable = unstable_nicks(sinks)
                for sink in sinks:
                    if sink.name == node_name:
                        return sink_identity(sink, unstable) or node_name
        except Exception:
            pass
        return node_name

    def _sync_output_target(self, device_id: str) -> None:
        self._output_widget._target_override = device_id

    def _on_output_device_changed(self, device_id: str) -> None:
        """The user picked *device_id*: persist the choice, then apply it."""
        import logging
        log = logging.getLogger(__name__)

        try:
            from arctis_sound_manager.gui.dbus_wrapper import DbusWrapper
            DbusWrapper.change_setting(
                "external_output_device", self._canonical_device_id(device_id))
        except Exception:
            log.exception("could not persist the output device")
        self._apply_output_target(device_id, log)

    def _on_output_live_target_changed(self, device_id: str) -> None:
        """Point the Output chain at an automatic fallback or returning device.

        The setting is the user's decision and must survive a temporary
        absence. The daemon treats its own fallback the same way
        (ensure_physical_output_links deliberately does not rewrite it), so
        persisting here would make the GUI disagree with the daemon about what
        the user asked for — and a monitor waking up would find itself replaced
        by the headset that stood in while it slept.
        """
        import logging
        self._apply_output_target(
            device_id, logging.getLogger(__name__), update_override=False)

    def _apply_output_target(
        self, device_id: str, log, *, update_override: bool = True,
    ) -> None:
        """Move the Output channel's live link to *device_id*.

        Move one link, do not rebuild anything. Every Sonar channel feeds the
        master output, so the destination is a single link below it: switching
        touches no channel and no application, which is what stops the routing
        overrides from dragging streams back and undoing the choice.

        ``update_override`` is False for an automatic fallback: the override
        is what the Output EQ conf is generated from, and pointing that at the
        temporary stand-in would write the headset into the conf. The saved
        target has to stay the thing the conf keeps aiming at.

        Rebuilding was the old route and it cannot be used here: it restarts
        the loopbacks, and a loopback process *is* its virtual sink — killing
        one orphans every stream playing to it, which is why swapping between
        Bluetooth and the headset lost audio and scattered channels.
        """
        if update_override:
            self._output_widget._target_override = device_id
        try:
            from arctis_sound_manager.pw_utils import retarget_output
            if not retarget_output(device_id):
                log.info("retarget failed for %s — rebuilding the chain", device_id)
                self._output_widget._schedule_apply()
        except Exception:
            log.exception("could not retarget the output — rebuilding instead")
            self._output_widget._schedule_apply()

    def _load_output_target(self):
        """Read external_output_device from settings and set it on the output widget.

        Falls back to auto-detecting the first non-SteelSeries ALSA output sink.
        """
        try:
            import pulsectl
        except ImportError:
            # pulsectl can be absent — an immutable-distro update (SteamOS moving
            # to a new Python) wipes pacman-installed site-packages, or a wheel
            # isn't built yet for a brand-new Python. External-output resolution
            # is then skipped, but the whole GUI must NOT crash on its way up:
            # this import used to sit outside the try/except below and took the
            # entire main window down with a ModuleNotFoundError (issue #175).
            import logging
            logging.getLogger(__name__).warning(
                "pulsectl not installed — skipping external-output resolution; "
                "reinstall it (e.g. `pip install --user pulsectl`) to restore "
                "Output-channel routing (issue #175)"
            )
            return
        from ruamel.yaml import YAML

        nick: str | None = None
        settings_file = Path.home() / ".config" / "arctis_manager" / "settings" / "general_settings.yaml"
        if settings_file.exists():
            try:
                raw = YAML(typ='safe').load(settings_file) or {}
                nick = raw.get("external_output_device")
            except Exception:
                pass

        from arctis_sound_manager.pw_utils import is_external_output_sink
        try:
            with pulsectl.Pulse("asm-output-lookup") as p:
                sinks = p.sink_list()
                if nick:
                    from arctis_sound_manager.external_output import pick_external_sink
                    chosen = pick_external_sink(sinks, nick)
                else:
                    # Auto-detect: first external output (ALSA or Bluetooth)
                    # that is not the SteelSeries headset (issue #134)
                    chosen = next((s for s in sinks if is_external_output_sink(s)), None)
                if chosen is not None:
                    self._output_widget._target_override = chosen.name
        except Exception:
            pass

    def _on_spatial_changed(self):
        """Game Spatial Audio changed — move the EQ→HeSuVi link for the toggle,
        and (debounced) have the daemon apply any Immersion/Distance change."""
        self._game_widget._schedule_apply()
        self._spatial_apply_timer.start()

    def _on_media_spatial_changed(self):
        """Media Spatial Audio changed — same as game, on the media chain (#169)."""
        self._media_widget._schedule_apply()
        self._spatial_apply_timer.start()

    def _on_aux_spatial_changed(self):
        """Aux Spatial Audio changed — same as media, on the aux chain (#499)."""
        self._aux_widget._schedule_apply()
        self._spatial_apply_timer.start()

    def _apply_spatial_audio_daemon(self):
        """Debounced: ask the daemon to regenerate the HeSuVi chains from the
        saved Immersion/Distance/speaker levels. Value changes are set on the
        running chain; only a change of shape (Distance to or from 0) restarts
        the filter-chain.

        Only the daemon can write these confs (the GUI process has no device
        registered, so generate_hesuvi_conf no-ops there — issue #169). The
        daemon self-guards: a pure toggle, which leaves Immersion/Distance
        untouched, produces an identical conf and triggers no restart."""
        from arctis_sound_manager.gui.dbus_wrapper import DbusWrapper
        DbusWrapper.apply_spatial_audio()

    def _on_boost_changed(self):
        """Boost changed — re-apply all EQ channels via a single ApplyAll restart."""
        self._schedule_apply_all()

    def _on_smart_changed(self):
        """Smart Volume changed — re-apply all EQ channels via a single ApplyAll restart."""
        self._schedule_apply_all()

    def _schedule_apply_all(self) -> None:
        """Start (or queue) a single _ApplyAllWorker, coalescing rapid calls.

        Anti-amplification debounce (fix #100 / LOT 1a): boost or smart-volume
        changes used to fan out to 3–4 individual _ApplyWorkers, each triggering
        its own filter-chain restart.  This method ensures at most ONE restart is
        in flight at any time; a second call while a worker is running sets the
        _pending_apply_all flag so that exactly one more restart is scheduled
        when the current worker finishes.
        """
        if self._apply_all_worker is not None:
            # A restart is already in flight — remember to run one more after.
            self._pending_apply_all = True
            return
        self._pending_apply_all = False
        worker = _ApplyAllWorker()
        self._apply_all_worker = worker
        worker.done.connect(self._on_apply_all_done)
        worker.finished.connect(self._on_apply_all_finished)
        worker.start()

    @Slot(bool)
    def _on_apply_all_done(self, ok: bool):
        import logging
        if not ok:
            logging.getLogger(__name__).warning("_ApplyAllWorker reported failure")

    @Slot()
    def _on_apply_all_finished(self):
        worker = self._apply_all_worker
        self._apply_all_worker = None
        if worker is not None:
            worker.deleteLater()
        if self._pending_apply_all:
            self._pending_apply_all = False
            self._schedule_apply_all()

    def _fit_tabs_to_current(self, _index: int) -> None:
        """A new tab, a new height (see _FitTabWidget)."""
        self._tabs.updateGeometry()

    def update_settings(self, settings: dict) -> None:
        """The daemon's settings push: the Micro tab's input picker, and the
        surround profile in each Spatial Audio section."""
        self._micro_source.update_settings(settings)
        for widget in (self._game_widget, self._media_widget, self._aux_widget):
            spatial = getattr(widget, "_spatial", None)
            if spatial is not None:
                spatial.update_settings(settings)

    def apply_theme(self, t=None) -> None:
        """Restyle the Sonar page and all its channel widgets for the active theme."""
        self.setStyleSheet(f"background-color: {_theme.c('BG_MAIN')};")

        if hasattr(self, "_stream_guard_bar"):
            self._stream_guard_bar.apply_theme(t)
        if hasattr(self, "_auto_game_preset_bar"):
            self._auto_game_preset_bar.apply_theme(t)

        self._tabs.setStyleSheet(_channel_tabs_qss())
        if hasattr(self, "_micro_source"):
            self._micro_source.setStyleSheet(_micro_source_qss())
            self._micro_source.apply_theme()

        # Propagate to each channel widget (they own cards, macro sliders, etc.)
        for widget in (self._game_widget, self._media_widget, self._aux_widget,
                       self._chat_widget, self._micro_widget, self._output_widget):
            widget.apply_theme(t)

    def apply_all_from_files(self) -> None:
        """Re-apply all 3 EQ channels from current config files (used by profile system)."""
        worker = _ApplyAllWorker()
        worker.done.connect(lambda ok: None)  # fire-and-forget
        worker.start()
        self._apply_all_worker = worker  # prevent GC

    def notify_external_preset_change(self, channel: str, name: str) -> None:
        """Refresh displayed preset after an external apply (e.g. tray picker).

        Updates the EQ curve, preset label and macro curve without
        triggering a second filter-chain restart.
        """
        widget_map = {
            "game":   self._game_widget,
            "media":  self._media_widget,
            "aux":    self._aux_widget,
            "chat":   self._chat_widget,
            "output": self._output_widget,
        }
        widget = widget_map.get(channel)
        if widget is None:
            return

        presets = _list_presets(channel)
        path = presets.get(name)
        if path is None:
            return
        try:
            bands = _parse_preset(path)
        except Exception:
            return

        widget._cur_bands = bands
        widget._preset_bands = list(bands)
        widget._eq_widget.set_bands(bands)
        widget._update_macro_curve()
        widget._preset_bar._active = name
        widget._preset_bar._refresh_display()
        widget._preset_bar.updateGeometry()
        widget._preset_bar.update()
