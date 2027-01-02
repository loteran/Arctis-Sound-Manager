# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""
sonar_pw_confparse.py — Parsing / drift-detection helpers for existing generated conf files and persisted EQ state.

Split out of sonar_to_pipewire.py (pure code move, no behaviour change). Names
are re-exported by sonar_to_pipewire so existing imports keep working. Nothing
here may depend on a name that tests monkeypatch on sonar_to_pipewire.
"""
from __future__ import annotations

import json
import logging
import os
import re
from arctis_sound_manager.eq_types import EqBand
from pathlib import Path
from arctis_sound_manager.sonar_pw_eq_blocks import (
    _is_parked,
    _CONF_VERSION,
    _link_fallback_path,
    link_permission_fallback_channels,
)
from arctis_sound_manager.sonar_pw_hesuvi_graph import (
    _HESUVI_CHANNELS,
    _STREAM_MIX_LAYOUT,
    _downmix_input_node,
    _levels_input_node,
)
from arctis_sound_manager.sonar_pw_diff import (
    diff_hesuvi_controls,
)

_log = logging.getLogger("arctis_sound_manager.sonar_to_pipewire")


def mark_link_permission_fallback(channel: str) -> bool:
    """Remember that *channel* needs a pickable class. True if newly added."""
    channels = link_permission_fallback_channels()
    if channel in channels:
        return False
    channels.add(channel)
    path = _link_fallback_path()
    tmp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(sorted(channels), f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(path)
    except OSError as exc:
        _log.warning("could not record the link-permission fallback: %s", exc)
        return False
    _log.warning(
        "channel '%s': PipeWire keeps refusing the loopback link into its EQ "
        "node on permissions. Regenerating it as a pickable Audio/Sink so the "
        "channel can carry audio at all; it will now show up in output pickers.",
        channel,
    )
    return True

_PLUGIN_REF_RE = re.compile(r"plugin\s*=\s*(\S+)")

def _conf_has_bare_ladspa(content: str) -> bool:
    """True if a generated filter-chain config references a LADSPA plugin by
    bare name (no path separator) rather than an absolute path.

    A bare name (e.g. ``plugin = plate_1423``) is what the pre-#100 container
    fallback wrote; it fails to dlopen on a host that lacks the plugin and takes
    the whole module — HeSuVi — down. Detecting it lets the config repair pass
    regenerate the conf so it picks up the staged ~/.ladspa absolute path.

    Every ``plugin =`` in a generated conf belongs to a ladspa node — builtin
    nodes carry a ``label`` and no plugin — so the value alone is the test.
    Requiring ``type = ladspa`` on the *same line* used to miss the nodes this
    module writes across two lines (``dfn`` and ``rnnoise``, see
    generate_sonar_micro_conf), which meant a micro chain referencing them by
    bare name was never seen as stale and never regenerated: exactly the #100
    failure this function exists to catch, still open for the one channel whose
    nodes happen to be formatted differently.
    """
    for line in content.splitlines():
        if line.lstrip().startswith("#"):
            continue  # the header comments mention plugins by name on purpose
        match = _PLUGIN_REF_RE.search(line)
        if match:
            token = match.group(1).strip()
            if token and not token.startswith("/"):
                return True
    return False

_CONF_VERSION_RE = re.compile(r"^\s*#\s*ASM-CONF-VERSION:\s*(\d+)\s*$", re.MULTILINE)

# Header line every HeSuVi conf carries: "… Immersion: N%  |  Distance: N%".
# check_and_fix_stale_configs() reads it back to tell whether the saved
# Immersion/Distance in sonar_spatial_audio*.json still matches what's baked
# into the conf on disk — the drift trigger that makes the sliders live (#169).
_HESUVI_HEADER_RE = re.compile(r"Immersion:\s*(\d+)%\s*\|\s*Distance:\s*(\d+)%")

# Optional trailing header segment "…  |  Boost: N.N dB" (issue #237) — absent
# on any conf baked with boost_db == 0, which is every conf on disk before
# this fix and every channel where the user never touched the slider. Kept
# separate from _HESUVI_HEADER_RE so a boost-less conf's header still matches
# that regex unchanged.
_HESUVI_BOOST_RE = re.compile(r"Boost:\s*([\d.]+)\s*dB")

def _conf_is_outdated(content: str) -> bool:
    """True if a generated conf's *content* predates the current _CONF_VERSION.

    True when the ``# ASM-CONF-VERSION:`` marker is absent entirely (every
    conf written before this mechanism existed — pre-1.2.6 — including the
    pre-1.2.5 HeSuVi confs missing the limiter node) or when it names any
    other value than _CONF_VERSION: lower is a later shape change, higher is a
    develop test build whose shape the release replacing it may not share
    (the bump can be reverted before shipping). False only when the
    marker is present and already current, so a stable, up-to-date conf is
    never rewritten (and never triggers a needless filter-chain restart) just
    because check_and_fix_stale_configs() ran again.
    """
    match = _CONF_VERSION_RE.search(content)
    if not match:
        return True
    try:
        return int(match.group(1)) != _CONF_VERSION
    except ValueError:
        return True

# Optional trailing header segment "…  |  Gains: FL=+0.0 FR=… SR=+0.0",
# present only when at least one channel gain is non-zero — so every conf
# baked before this setting existed, and every install that never touches
# it, keeps its header (and whole conf) byte-identical.
_HESUVI_GAINS_RE = re.compile(r"Gains:\s*([^\n|]*?)\s*(?:\||$)", re.MULTILINE)

def _hesuvi_gains_segment(gains: dict[str, float]) -> str:
    """The header segment baking *gains*, or "" when they are all 0 dB."""
    if all(abs(gains.get(ch, 0.0)) < 0.05 for ch in _HESUVI_CHANNELS):
        return ""
    values = " ".join(f"{ch}={gains.get(ch, 0.0):+.1f}" for ch in _HESUVI_CHANNELS)
    return f"  |  Gains: {values}"

def _hesuvi_conf_has_gain_drift(content: str, gains: dict[str, float]) -> bool:
    """True if the conf's baked per-channel gains differ from the saved JSON.

    No ``Gains:`` segment means the conf was baked with every gain at 0 dB, so
    its absence is drift only when some gain is now non-zero.
    """
    expected = _hesuvi_gains_segment(gains)
    match = _HESUVI_GAINS_RE.search(content)
    if not match:
        return expected != ""
    return expected != f"  |  Gains: {match.group(1)}"

def _hesuvi_conf_has_spatial_drift(
    content: str, immersion_pct: int, distance_pct: int
) -> bool:
    """True if the conf's baked Immersion/Distance differ from the saved JSON.

    The header carries the two percentages verbatim; if it's missing (older
    conf shape) or the numbers no longer match the current
    sonar_spatial_audio*.json, the conf is stale and must be regenerated. This
    is the trigger that makes a slider move actually reach the running
    filter-chain (#169) instead of only landing in the JSON file.
    """
    match = _HESUVI_HEADER_RE.search(content)
    if not match:
        return True
    return (
        int(match.group(1)) != int(immersion_pct)
        or int(match.group(2)) != int(distance_pct)
    )

def _hesuvi_conf_has_boost_drift(content: str, boost_db: float) -> bool:
    """True if the conf's baked Boost differs from the channel's saved EQ state.

    No ``Boost:`` header segment means the conf was baked with boost_db == 0
    (every conf before issue #237's fix, and every channel the user never
    boosted) — so its absence is only drift when the current boost is
    non-zero, not the "older conf shape" case _hesuvi_conf_has_spatial_drift
    treats as automatically stale.
    """
    match = _HESUVI_BOOST_RE.search(content)
    baked = float(match.group(1)) if match else 0.0
    return abs(baked - boost_db) > 0.01

def _hesuvi_suffix(channel: str) -> str:
    """Filename/node suffix for a channel's HeSuVi chain.

    Empty for ``game`` (historical, un-suffixed names — keeps the Game chain
    identical to pre-#169 installs); ``-<channel>`` otherwise.
    """
    return "" if channel == "game" else f"-{channel}"

def _hesuvi_input_node(channel: str) -> str:
    """The ``capture.props`` node.name — the sink EQ output links INTO."""
    return f"effect_input.virtual-surround-7.1-hesuvi{_hesuvi_suffix(channel)}"

# ASM-generated config filenames inside _CONF_DIR — the complete list.
# Keep in sync with generate_sonar_eq_conf / generate_sonar_micro_conf and the
# dynamic HeSuVi sink. Only these are moved aside in safe mode; unrelated/system
# configs in the same directory are never touched.
_ASM_CONF_NAMES = frozenset({
    "sonar-game-eq.conf",
    "sonar-chat-eq.conf",
    "sonar-media-eq.conf",
    "sonar-output-eq.conf",
    "sonar-micro-eq.conf",
    "sink-virtual-surround-7.1-hesuvi.conf",
    # Media's own HeSuVi chain (issue #169) — must be moved aside in safe mode
    # too, or a crash in the media convolver would survive the #88 quiesce.
    "sink-virtual-surround-7.1-hesuvi-media.conf",
    # Streamer mode's mix. Present only while streamer_mode is on; listed so a
    # crash-loop quiesce moves it aside with the rest instead of leaving a
    # module of ours loaded while "safe mode" claims the graph is flat.
    "sonar-stream-mix.conf",
})

def _current_env_versions() -> dict[str, str]:
    """Versions whose change could resolve a filter-chain crash (issue #88).

    Recorded in the safe-mode marker so auto-recovery is retried only when the
    environment actually changed (an ASM or PipeWire update), not on every boot
    of a system that is still genuinely crashing."""
    asm = "unknown"
    try:
        from importlib.metadata import version
        asm = version("arctis-sound-manager")
    except Exception:
        pass
    pipewire = "unknown"
    try:
        import subprocess as _sp
        r = _sp.run(["pw-cli", "--version"], capture_output=True, text=True, timeout=2)
        for line in r.stdout.splitlines():
            if "libpipewire" in line:
                pipewire = line.split()[-1]
                break
    except Exception:
        pass
    return {"asm_version": asm, "pipewire_version": pipewire}

def _dinit_crash_loop_settled(service: str, window_s: float = 12.0,
                               interval_s: float = 1.0) -> bool:
    """Init-agnostic crash-loop fallback for dinit (SD-2).

    systemd exposes a restart counter (``NRestarts``, see :func:`~.service_control.nrestarts`)
    that lets :func:`ensure_filter_chain_healthy` catch a service that has been
    repeatedly crashing even though it happens to be momentarily STARTED at
    the instant it is checked. dinit has no equivalent: verified against the
    dinit 0.22.1 control protocol (``control-cmds.h`` defines no restart-count
    query) and ``dinitctl(8)``, whose ``status`` command only ever reports
    STOPPED/STARTING/STARTED/STOPPING plus pid/exit-status — there is nothing
    to poll for a count.

    What dinit does have is its own crash-loop breaker: ``restart-limit-count``
    / ``restart-limit-interval`` (``dinit-service(5)``), defaulting to 3
    restarts per 10 s. This repository's ``dinit/pipewire-filter-chain`` unit
    does not override either, so on an unmodified ASM install a genuine
    crash-loop exhausts that limit and dinit stops retrying — the service
    settles into STOPPED for good. Instead of a counter, this watches for that
    settling: it samples ``sc.is_active(service)`` once a second for
    ``window_s`` seconds (12 s by default — margin over the 10 s default
    interval) and reports whether the *last* sample is inactive.

    A service that saw one legitimate, unrelated restart mid-window will have
    recovered to STARTED by the final sample, so this does not false-positive
    on an isolated restart — only on dinit itself having given up.
    """
    import time
    from arctis_sound_manager import service_control as sc

    samples = max(1, round(window_s / interval_s))
    settled_inactive = False
    for _ in range(samples):
        time.sleep(interval_s)
        settled_inactive = not sc.is_active(service)
    return settled_inactive

def _backup_conf(path: Path) -> Path | None:
    """Copy *path* to a ``.bak`` sibling before a repair overwrites it (CHA-7).

    Best-effort and never blocks the repair: a failure to back up leaves the
    caller no worse off than before this existed. The conf being backed up
    may itself already be truncated or corrupt — that's fine, a partial copy
    is still worth keeping for support/diagnosis, and this is a forensic
    copy, not something anything reads back automatically.
    """
    if not path.exists():
        return None
    backup = path.with_suffix(path.suffix + ".bak")
    try:
        backup.write_text(path.read_text())
        return backup
    except OSError as exc:
        _log.warning("Could not back up %s before regenerating: %s", path, exc)
        return None

def _eq_state_path(channel: str) -> Path:
    return Path.home() / ".config" / "arctis_manager" / f"sonar_eq_state_{channel}.json"

def _load_eq_state(channel: str) -> dict | None:
    """Read back the last-applied EQ state for *channel*, or ``None``.

    Fails closed on anything malformed — missing file, non-JSON, wrong
    shape, a band that won't coerce to float — so a corrupt state file can
    never crash a repair; the caller falls back to the flat bypass exactly
    as it always has. Non-finite band values are not rejected here: they are
    clamped later, in :func:`_node_block`, the single choke point every
    producer's band literals already pass through (CHA-10).
    """
    try:
        raw = json.loads(_eq_state_path(channel).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    bands_raw = raw.get("bands")
    if not isinstance(bands_raw, list):
        return None
    bands: list[EqBand] = []
    try:
        for b in bands_raw:
            if not isinstance(b, dict):
                return None
            bands.append(EqBand(
                freq=float(b.get("freq", 1000.0)),
                gain=float(b.get("gain", 0.0)),
                q=float(b.get("q", 0.7071)),
                type=str(b.get("type", "peakingEQ")),
                enabled=bool(b.get("enabled", True)),
            ))
        basses_db = float(raw.get("basses_db", 0.0))
        voix_db = float(raw.get("voix_db", 0.0))
        aigus_db = float(raw.get("aigus_db", 0.0))
        boost_db = float(raw.get("boost_db", 0.0))
    except (TypeError, ValueError):
        return None
    smart_volume = raw.get("smart_volume")
    if smart_volume is not None and not isinstance(smart_volume, dict):
        smart_volume = None
    return {
        "bands": bands,
        "basses_db": basses_db,
        "voix_db": voix_db,
        "aigus_db": aigus_db,
        "boost_db": boost_db,
        "smart_volume": smart_volume,
    }

# Inverse of eq_types.PW_LABEL for the labels a recoverable conf can carry.
_LABEL_TO_BAND_TYPE: dict[str, str] = {
    "bq_peaking":   "peakingEQ",
    "bq_lowshelf":  "lowShelving",
    "bq_highshelf": "highShelving",
    "bq_lowpass":   "lowPass",
    "bq_highpass":  "highPass",
    "bq_notch":     "notchFilter",
    "bq_allpass":   "allPass",
    "bq_bandpass":  "bandPassPeak0dB",
}

_BQ_NODE_RE = re.compile(
    r"\{\s*type\s*=\s*builtin\s+name\s*=\s*(?P<name>\S+)\s+label\s*=\s*(?P<label>bq_\w+)"
    r"\s+control\s*=\s*\{\s*Freq\s*=\s*(?P<freq>-?[\d.]+)\s+Q\s*=\s*(?P<q>-?[\d.]+)"
    r"\s+Gain\s*=\s*(?P<gain>-?[\d.]+)\s*\}"
)


def _recover_eq_state_from_conf(content: str) -> dict | None:
    """Rebuild an EQ state (same shape as :func:`_load_eq_state`) from the
    biquad nodes of an existing generated conf, or ``None`` if unparseable.

    Regular bands are the ``bq<N>`` nodes, the macros the ``macro_basses`` /
    ``macro_voix`` / ``macro_aigus`` ones; the ``boost`` node is ignored (it
    folds the headroom in, so it cannot be told apart from the user's boost).
    A conf with no biquad at all (a flat bypass, or garbage) returns ``None``:
    the caller's bypass fallback rebuilds exactly that. Used when a conf predates the current shape
    and no ``sonar_eq_state_<channel>.json`` was ever saved.
    """
    if "filter.graph" not in content:
        return None
    bands: list[EqBand] = []
    macros = {"basses": 0.0, "voix": 0.0, "aigus": 0.0}
    try:
        for m in _BQ_NODE_RE.finditer(content):
            name = m.group("name")
            freq, q, gain = float(m.group("freq")), float(m.group("q")), float(m.group("gain"))
            if name.startswith("macro_"):
                key = name[len("macro_"):]
                if key in macros:
                    macros[key] = gain
                continue
            if re.fullmatch(r"bq\d+", name):
                band = EqBand(
                    freq=freq, gain=gain, q=q,
                    type=_LABEL_TO_BAND_TYPE.get(m.group("label"), "peakingEQ"),
                    enabled=True,
                )
                if not _is_parked(band):
                    bands.append(band)
    except ValueError:
        return None
    if not bands and not any(m.group("name").startswith("macro_")
                             for m in _BQ_NODE_RE.finditer(content)):
        return None
    return {
        "bands": bands,
        "basses_db": macros["basses"],
        "voix_db": macros["voix"],
        "aigus_db": macros["aigus"],
        "boost_db": 0.0,
        "smart_volume": None,
    }

def _micro_state_path() -> Path:
    return Path.home() / ".config" / "arctis_manager" / "sonar_micro_state.json"

def _sanitize_nr_subproc(raw: object, value_default: float) -> dict | None:
    """Validate one noise_reduction sub-processor dict (bgReduction,
    impactReduction, noiseGate or compressor). ``None``/absent coerces to a
    disabled default; any other non-dict shape is malformed. Never raises —
    a coercion failure on "value" returns None like the rest of this module's
    fail-closed loaders."""
    if raw is None:
        return {"enabled": False, "value": value_default}
    if not isinstance(raw, dict):
        return None
    try:
        return {
            "enabled": bool(raw.get("enabled", False)),
            "value": float(raw.get("value", value_default)),
        }
    except (TypeError, ValueError):
        return None

def _load_micro_state() -> dict | None:
    """Read back the last-applied micro state, or ``None``.

    Fails closed on anything malformed — missing file, non-JSON, wrong
    shape, a value that won't coerce to float — so a corrupt state file can
    never crash a repair; the caller falls back to the flat bypass exactly
    as it always has. Unlike generate_sonar_micro_conf()'s own ``.get(...,
    default)`` reads, this validates the *type* of every nested field too:
    generate_sonar_micro_conf() would otherwise raise deep inside its
    noise-reduction block (e.g. comparing a non-numeric "value" against
    0.0/1.0) on a snapshot that was merely mangled, not absent.
    """
    try:
        raw = json.loads(_micro_state_path().read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    bands_raw = raw.get("bands")
    if not isinstance(bands_raw, list):
        return None
    bands: list[EqBand] = []
    try:
        for b in bands_raw:
            if not isinstance(b, dict):
                return None
            bands.append(EqBand(
                freq=float(b.get("freq", 1000.0)),
                gain=float(b.get("gain", 0.0)),
                q=float(b.get("q", 0.7071)),
                type=str(b.get("type", "peakingEQ")),
                enabled=bool(b.get("enabled", True)),
            ))
        basses_db = float(raw.get("basses_db", 0.0))
        voix_db = float(raw.get("voix_db", 0.0))
        aigus_db = float(raw.get("aigus_db", 0.0))
        boost_db = float(raw.get("boost_db", 0.0))
    except (TypeError, ValueError):
        return None

    nc_raw = raw.get("noise_canceling")
    if nc_raw is None:
        noise_canceling: dict = {}
    elif not isinstance(nc_raw, dict):
        return None
    else:
        try:
            noise_canceling = {
                "enabled": bool(nc_raw.get("enabled", False)),
                "value": float(nc_raw.get("value", 0.9)),
                "engine": str(nc_raw.get("engine", "rnnoise")),
            }
        except (TypeError, ValueError):
            return None

    nr_raw = raw.get("noise_reduction")
    if nr_raw is None:
        nr_raw = {}
    elif not isinstance(nr_raw, dict):
        return None
    noise_reduction: dict = {}
    for key, default_value in (
        ("bgReduction", 0.0), ("impactReduction", 0.0),
        ("noiseGate", -40.0), ("compressor", 0.0),
    ):
        sub = _sanitize_nr_subproc(nr_raw.get(key), default_value)
        if sub is None:
            return None
        noise_reduction[key] = sub

    return {
        "bands": bands,
        "basses_db": basses_db,
        "voix_db": voix_db,
        "aigus_db": aigus_db,
        "boost_db": boost_db,
        "noise_canceling": noise_canceling,
        "noise_reduction": noise_reduction,
    }

_WRITTEN_TARGET_RE = re.compile(
    r'^\s*(?:node\.target|target\.object)\s*=\s*"([^"]+)"', re.MULTILINE
)

# The layout a generated EQ conf already negotiates. Read alongside the target
# above: when the configured sink is temporarily absent, its channel count and
# position must survive too — regenerating a 7.1 chain as 2.0 because the
# monitor is asleep would change what the user hears when it wakes.
_CONF_CHANNELS_RE = re.compile(r"audio\.channels\s*=\s*(\d+)")

_CONF_POSITION_RE = re.compile(r"audio\.position\s*=\s*\[\s*([^\]]+?)\s*\]")

def _restore_missing_target(content: str, channel: str, target: str) -> str | None:
    """Put *target* back into a generated conf that carries none, or ``None``.

    The repair for a conf already written without a target, which
    :func:`_target_already_written` cannot help with — there is nothing left
    on disk to preserve. Only the daemon knows the device, so only the daemon
    can do this; it runs from ensure_sonar_eq_configs().

    ``None`` when the conf is not in that state at all: it already names a
    target (a *wrong* one is a different problem — the device moved, and the
    caller regenerates), or it does not have the playback node this expects.
    """
    anchor = f'        node.name           = "effect_output.sonar-{channel}-eq"\n'
    if not target or "node.target" in content or anchor not in content:
        return None
    return content.replace(
        anchor,
        f'{anchor}        node.target         = "{target}"\n'
        f'        target.object       = "{target}"\n',
        1,
    )

def _target_already_written(path: Path) -> str:
    """The target the conf at *path* already carries, or ``""``.

    A fallback for the case where the process regenerating a conf cannot see
    the device. Only ``core.py`` fills :mod:`device_state`, and it runs in the
    daemon — so the GUI, which rewrites these confs every time the user edits
    an EQ, always believes no device is attached. Writing the target out empty
    there is not the harmless "PipeWire will bind on device arrival" the old
    comment claimed: an output node with no target and ``autoconnect`` on is
    handed to WirePlumber, which tries to route it to the default sink, finds
    that sink is one of ASM's own loopbacks (linking there would close a
    cycle), gives up — and retries on every graph change from then on. The
    chat channel lost its target exactly this way, and the retry storm was
    audible on the other channels.

    What the file already says is the best answer a process in the dark has,
    and it is right in the case that matters: the device has not moved, only
    this process cannot see it. It is no worse in the case it isn't — a target
    naming an absent node leaves the node unlinked until it returns, which is
    what an unresolvable target is supposed to mean.
    """
    try:
        match = _WRITTEN_TARGET_RE.search(path.read_text())
    except OSError:
        return ""
    return match.group(1) if match else ""

def _conf_layout(path: Path) -> tuple[int, str] | None:
    """The ``(audio.channels, audio.position)`` already in the conf at *path*.

    ``None`` when the file is absent or either line cannot be read, in which
    case callers keep their freshly resolved defaults rather than guessing.
    """
    try:
        content = path.read_text()
    except OSError:
        return None
    channels = _CONF_CHANNELS_RE.search(content)
    position = _CONF_POSITION_RE.search(content)
    if channels is None or position is None:
        return None
    try:
        return int(channels.group(1)), " ".join(position.group(1).split())
    except ValueError:
        return None

def _live_apply_hesuvi(channel: str, old: str, new: str) -> bool:
    """Push a value-only HeSuVi change into the running chain, no restart.

    True when every changed control was set on the live node. False when the
    change is structural (see diff_hesuvi_controls) or the node refused it /
    is not running — the caller then restarts, which loads the conf just
    written, so the on-disk conf and the running graph can never stay apart.
    """
    controls = diff_hesuvi_controls(old, new)
    if controls is None:
        return False
    if not controls:
        return True  # only the header line moved (nothing audible changed)
    from arctis_sound_manager.pw_utils import set_filter_controls
    # The downmix is its own filter-chain module, with its own node.
    by_node: dict[str, dict[str, float]] = {}
    for key, value in controls.items():
        if key.startswith("dmix"):
            node = _downmix_input_node(channel)
        elif key.startswith("lvl"):
            node = _levels_input_node(channel)
        else:
            node = _hesuvi_input_node(channel)
        by_node.setdefault(node, {})[key] = value
    ok = all(set_filter_controls(node, ctl) for node, ctl in by_node.items())
    if ok:
        _log.info("HeSuVi %s: live-applied %s", channel, controls)
    return ok

# The processed mic: what the Streamer mode mix taps (the capture node above is its input).
_MICRO_OUTPUT_NAME = "effect_output.sonar-micro-eq"

def ensure_stream_mix_links(data: list | None = None) -> bool:
    """Link the five sources into the Streamer mode mix, by explicit port pairs.

    ``effect_input.sonar-stream-mix`` runs ``node.autoconnect = false`` like
    every other ASM node, so nothing feeds it unless ASM does. Each channel's
    *monitor* ports (``Arctis_<Ch>`` ``monitor_FL`` …) go to the matching
    ``playback_AUX<n>`` slot, and the processed mic
    (``effect_output.sonar-micro-eq``) to ``playback_AUX26``. The monitor sits
    before the sink's volume/mute and before ChatMix, which is what makes this
    mix independent of the personal one.

    Only channels the source really has are linked (a 2ch simple-mode Game
    feeds FL/FR; the rest of its slots stay silent; Aux absent: skipped).
    Idempotent: correct links are untouched. Teardown is scoped like
    :func:`~arctis_sound_manager.pw_utils.ensure_capture_link`: only links
    arriving INTO the stream-mix input that are not wanted are removed; the
    source side is never touched, since OBS or the clip capture may be reading
    the very same monitors.

    Returns False when the mix node is absent or a ``pw-link`` failed (so the
    watchdog retries); a source that is merely not in the graph yet is skipped,
    not a failure.
    """
    from arctis_sound_manager.pw_utils import (
        _LINK_DENIED, _index_nodes_by_name, _node_ports, _pw_dump, _pw_link,
        _resolve_unique_node_id, grant_link_permissions,
    )
    from arctis_sound_manager.loopback_manager import DEFAULT_SINKS
    from arctis_sound_manager.stream_mix import STREAM_MIX_INPUT_NODE

    try:
        if data is None:
            data = _pw_dump()
        nodes = _index_nodes_by_name(data)
        mix_id = _resolve_unique_node_id(nodes, STREAM_MIX_INPUT_NODE, "ensure_stream_mix_links")
        if mix_id is None:
            return False
        in_ports = _node_ports(data, mix_id, "in")
        if not in_ports:
            return False

        sinks = {s["channel"]: s["capture_name"] for s in DEFAULT_SINKS}
        wanted: set[tuple[int, int]] = set()
        for channel, base, positions in _STREAM_MIX_LAYOUT:
            if channel == "mic":
                src_name = _MICRO_OUTPUT_NAME
            else:
                src_name = sinks.get(channel, "")
            src_id = _resolve_unique_node_id(nodes, src_name, "ensure_stream_mix_links") if src_name else None
            if src_id is None:
                continue  # absent (Aux off, chain restarting): nothing to link
            out_ports = _node_ports(data, src_id, "out")
            if channel == "mic":
                # The mic is mono, but take whatever single port it exposes
                # rather than depend on its channel name.
                if not out_ports:
                    continue
                pairs = [(next(iter(out_ports.values())), "AUX26")]
            else:
                pairs = [(out_ports[pos], f"AUX{base + i}")
                         for i, pos in enumerate(positions) if pos in out_ports]
            for out_port, aux in pairs:
                if aux in in_ports:
                    wanted.add((out_port, in_ports[aux]))

        existing: set[tuple[int, int]] = set()
        stray: list[tuple[int, int]] = []
        for obj in data:
            if not obj.get("type", "").endswith("Link"):
                continue
            props = obj.get("info", {}).get("props", {})
            if props.get("link.input.node") != mix_id:
                continue
            pair = (props.get("link.output.port"), props.get("link.input.port"))
            if pair in wanted:
                existing.add(pair)
            else:
                stray.append(pair)

        for out_port, in_port in stray:
            _pw_link(out_port, in_port, delete=True)

        ok = True
        created = 0
        for out_port, in_port in sorted(wanted - existing):
            r = _pw_link(out_port, in_port)
            err = (r.stderr or b"").decode(errors="replace").strip()
            if r.returncode != 0 and _LINK_DENIED in err.lower():
                if grant_link_permissions(out_port, in_port):
                    r = _pw_link(out_port, in_port)
                    err = (r.stderr or b"").decode(errors="replace").strip()
            if r.returncode == 0:
                created += 1
            else:
                ok = False
                _log.warning("ensure_stream_mix_links: pw-link %s->%s failed: %s",
                             out_port, in_port, err)
        if created:
            _log.info("ensure_stream_mix_links: %d link(s) created", created)
        return ok
    except Exception as exc:
        _log.warning("ensure_stream_mix_links failed: %s", exc)
        return False
