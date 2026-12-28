# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""
sonar_to_pipewire.py — Generate PipeWire filter-chain configs for Sonar EQ channels.

One config per channel (game / chat / micro).  Each config inserts a chain of
biquad nodes between the virtual capture sink and its playback target.

Routing (targets resolved at generation time from the currently-attached device):
  game  → effect_input.virtual-surround-7.1-hesuvi        (8ch 7.1 → HeSuVi)
  media → effect_input.virtual-surround-7.1-hesuvi-media  (8ch 7.1 → HeSuVi, #169)
  chat  → physical ALSA output of the current Arctis      (2ch stereo)
  micro → virtual source backed by the physical mic       (1ch mono)

Game and Media each own a SEPARATE HeSuVi chain (issue #169) so their
Immersion/Distance are independent; both surround chains drive the same
physical GAME output. Game keeps the historical un-suffixed names.

All configs are written to filter-chain.conf.d/ and loaded by the filter-chain service.
Restarting only filter-chain (not pipewire) preserves active audio streams.

Config generators return an empty string without writing anything when no
Arctis device is currently attached (`device_state.is_device_set()` == False).
"""
from __future__ import annotations

import logging
import json
import math
import os
import re
from pathlib import Path

from arctis_sound_manager import device_state
from arctis_sound_manager.eq_types import EqBand, PW_LABEL

_log = logging.getLogger(__name__)

# Pure code split into sonar_pw_* modules; re-exported so every existing
# `sonar_to_pipewire.name` access / import keeps working.
from arctis_sound_manager.sonar_pw_diff import (  # noqa: F401
    _BQ_HEADER_RE,
    _BQ_CONTROL_RE,
    _LADSPA_HEADER_RE,
    _LADSPA_INLINE_RE,
    _LADSPA_CONTROL_RE,
    _LADSPA_KV_RE,
    _ladspa_control_diff,
    diff_filter_conf,
    _HESUVI_GAIN_LINE_RE,
    _HESUVI_PLATE_LINE_RE,
    _HESUVI_HEADER_LINE_PREFIX,
    _DOWNMIX_MIXER_LINE_RE,
    _MIXER_GAIN_RE,
    diff_hesuvi_controls,
)
from arctis_sound_manager.sonar_pw_eq_blocks import (  # noqa: F401
    _LINK_FALLBACK_FILE,
    _link_fallback_path,
    link_permission_fallback_channels,
    _media_class_for,
    _CONF_VERSION,
    _channel_node_description,
    _conf_version_header,
    eq_headroom_db,
    _sc4m_node,
    _BAND_SLOTS,
    _BAND_SLOT_STEP,
    _RACK_TYPES,
    _GAIN_STAGE,
    _unity_band,
    _band_slot_rack,
    _label,
    _link_to_ladspa,
    _link_from_ladspa,
    _link_ladspa,
    _LADSPA_AUDIO_PORTS,
    _bypass_conf,
)
from arctis_sound_manager.sonar_pw_hesuvi_graph import (  # noqa: F401
    _downmix_input_node,
    _downmix_output_node,
    _levels_input_node,
    _levels_output_node,
    _DOWNMIX_GAINS,
    _HESUVI_CHANNELS,
    _HESUVI_CONVOLVERS,
    _HESUVI_COPY_CONV_LINKS,
    _HESUVI_CONV_MIX_LINKS,
    _downmix_module,
    _levels_module,
    _STREAM_MIX_CONF_NAME,
    _STREAM_MIX_LAYOUT,
    _STREAM_MIX_INPUTS,
)
from arctis_sound_manager.sonar_pw_confparse import (  # noqa: F401
    mark_link_permission_fallback,
    _PLUGIN_REF_RE,
    _conf_has_bare_ladspa,
    _CONF_VERSION_RE,
    _HESUVI_HEADER_RE,
    _HESUVI_BOOST_RE,
    _conf_is_outdated,
    _HESUVI_GAINS_RE,
    _hesuvi_gains_segment,
    _hesuvi_conf_has_gain_drift,
    _hesuvi_conf_has_spatial_drift,
    _hesuvi_conf_has_boost_drift,
    _hesuvi_suffix,
    _hesuvi_input_node,
    _ASM_CONF_NAMES,
    _current_env_versions,
    _dinit_crash_loop_settled,
    _backup_conf,
    _eq_state_path,
    _load_eq_state,
    _recover_eq_state_from_conf,
    _micro_state_path,
    _sanitize_nr_subproc,
    _load_micro_state,
    _WRITTEN_TARGET_RE,
    _CONF_CHANNELS_RE,
    _CONF_POSITION_RE,
    _restore_missing_target,
    _target_already_written,
    _conf_layout,
    _live_apply_hesuvi,
    _MICRO_OUTPUT_NAME,
    ensure_stream_mix_links,
)
from arctis_sound_manager.sonar_pw_settings import (  # noqa: F401
    _load_spatial_pct,
    CHANNEL_GAIN_MIN_DB,
    CHANNEL_GAIN_MAX_DB,
    _load_channel_gains,
    _SURROUND,
    _SURROUND_MEDIA,
    _SPATIAL_BASE,
    _streamer_mode_enabled,
    _hesuvi_conf_name,
    _hesuvi_output_node,
    _DEFAULT_HRIR_ID,
    _get_physical_out,
    _get_device_name,
    _CHANNEL_CHANNELS,
    _CHANNEL_POSITION,
    _CHANNEL_TARGET,
    _EXT_OUTPUT_POSITIONS,
    _read_external_output_setting,
    _output_setting_snapshot_path,
    _read_output_setting_snapshot,
    _MACRO_PARAMS,
    _SMART_PRESETS,
    _BAND_FREQ_RANGE,
    _BAND_Q_RANGE,
    _BAND_GAIN_RANGE,
    _clamp_finite,
    _node_block,
    _is_active,
    _link,
    _VIRTUAL_SINKS,
    _PLAYBACK_BLOCK_RE,
    _AUTO_SPATIAL_ENGAGE_S,
    _spatial_now,
    _HESUVI_OUTPUT_NAME,
    _HESUVI_OUTPUT_NAME_MEDIA,
    _CHAT_OUTPUT_NAME,
    _OUTPUT_EQ_OUTPUT_NAME,
    _CONF_TARGET_RE,
    _OUTPUT_FALLBACK_GRACE_S,
    _MICRO_CAPTURE_NAME,
    _get_micro_input_source_setting,
)


def _ladspa_plugin_ref(name_pattern: str, resolved: str | None = None) -> str | None:
    """Return the reference to write into a filter-chain ``plugin =`` directive
    for the first LADSPA .so matching *name_pattern*, or ``None`` if no plugin
    was found (adapted from PR #104's ``_resolve_ladspa_plugin``).

    *resolved* lets a caller pass an already-chosen absolute path (e.g. the
    version-aware DeepFilterNet pick) and still get the same container staging;
    when omitted the path is resolved by first glob match as before.

    Single source of truth for the search itself (LADSPA_PATH + ~/.ladspa +
    system dirs) lives in ``system_deps_checker._find_ladspa_plugin``, which
    already returns an absolute path — reused here.

    NOTE: under Distrobox/Flatpak the filter-chain service runs on the HOST
    while this scan sees the CONTAINER filesystem. A plugin found here may be
    absent on the host, making filter-chain SEGV when it tries to dlopen() it
    (issue #88). Writing the CONTAINER's absolute path into the config would
    make that worse (the host has no reason to have that exact path), so:

    - native (no container) → absolute path is safe, use it. This fixes
      LADSPA_PATH lookups failing inside a systemd user unit that doesn't
      inherit the shell's environment (e.g. Fedora's /usr/lib64/ladspa/).
    - container + path under ``~/.ladspa`` → HOME is bind-mounted into the
      container, so the host sees the same file at the same path — absolute
      path stays safe.
    - container + system-wide path (e.g. /usr/lib64/ladspa/…) → the host may
      not have that plugin at all (Bazzite/Fedora Atomic ships no swh-plugins,
      so plate_1423/sc4m/gate fail to dlopen on the HOST and take the whole
      filter-chain module — HeSuVi included — down with them, issue #100).
      A bare plugin name only worked when the host happened to have the plugin;
      it silently killed Spatial Audio when it didn't. Instead we STAGE the
      plugin into ``~/.ladspa`` (bind-mounted, same x86_64/glibc ABI) and hand
      the host an absolute path it can always load. Falls back to the bare name
      only if the copy fails, so we are never worse than before.
    """
    if resolved is None:
        from arctis_sound_manager.system_deps_checker import _find_ladspa_plugin
        resolved = _find_ladspa_plugin(name_pattern)
    if resolved is None:
        return None

    try:
        from arctis_sound_manager.bug_reporter import _detect_container_env
        _container = _detect_container_env()
    except Exception:
        _container = 'native'

    if _container == 'native':
        return resolved

    resolved_path = Path(resolved)
    try:
        resolved_path.relative_to(Path.home())
        return resolved  # under ~/.ladspa (or elsewhere in HOME) — shared with the host
    except ValueError:
        pass

    if not resolved_path.exists():
        # Not in our filesystem: _find_ladspa_plugin found it on the host,
        # which is where the filter-chain runs — nothing to stage (#181).
        return resolved

    # System-wide container path: not guaranteed to exist on the host. Stage a
    # copy into ~/.ladspa (shared with the host) and return that absolute path
    # so the host's filter-chain loads it directly instead of searching its own
    # dirs and failing (issue #100).
    import shutil
    try:
        dest_dir = Path.home() / ".ladspa"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / resolved_path.name
        if not dest.exists() or dest.stat().st_size != resolved_path.stat().st_size:
            shutil.copy(resolved_path, dest)
        _log.info(
            "Staged container LADSPA plugin %s into %s so the host filter-chain "
            "can load it (issue #100)", resolved_path.name, dest,
        )
        return str(dest)
    except OSError as exc:
        _log.warning(
            "Could not stage LADSPA plugin %s into ~/.ladspa (%s); falling back "
            "to the bare name — the host must provide the plugin itself.",
            resolved_path.name, exc,
        )
        return resolved_path.stem


def _ladspa_plugin_available(name_pattern: str) -> bool:
    """Return True if a LADSPA .so matching name_pattern is found in standard
    dirs. Back-compat boolean wrapper around :func:`_ladspa_plugin_ref`."""
    return _ladspa_plugin_ref(name_pattern) is not None


def _deepfilter_plugin_ref() -> str | None:
    """``plugin =`` reference for the DeepFilterNet LADSPA plugin, or None.

    Resolution is version-aware (newest installed wins — see
    :func:`system_deps_checker._find_best_deepfilter_ladspa`) and the result is
    staged for a container host exactly like any other plugin. This does NOT
    download anything: the GUI calls ``ensure_deepfilter_plugin()`` to fetch the
    pinned build when the user opts in and none is installed; by the time the
    conf is generated the plugin is already on disk.
    """
    from arctis_sound_manager.system_deps_checker import _find_best_deepfilter_ladspa
    return _ladspa_plugin_ref("libdeep_filter_ladspa*.so", resolved=_find_best_deepfilter_ladspa())


def _hesuvi_conf_has_speakers_drift(content: str, channel: str) -> bool:
    """True if the levels baked in the downmix or the surround-levels stage no
    longer match the mode / on-off switch (markers in the header line)."""
    header = next((ln for ln in content.splitlines()
                   if ln.startswith("# HeSuVi 7.1 Virtual Surround")), "")
    segments = {seg.strip() for seg in header.split("|")}
    return (("Speakers" in segments) != (_speaker_mode_gains(channel) is not None)
            or ("Levels" in segments) != (_passthrough_level_gains(channel) is not None))


_HESUVI_OFF_MARKER = "|  Spatial off"


def _hesuvi_conf_has_off_drift(content: str, channel: str) -> bool:
    """True if the conf's convolver presence disagrees with the Spatial toggle (#460)."""
    return (_HESUVI_OFF_MARKER in content) == _hesuvi_wanted(channel)


def _hesuvi_boost_db(channel: str) -> float:
    """Read the channel's saved Volume Boost, clamped to what the limiter's
    "Input gain (dB)" port accepts ([-20, 20], see generate_hesuvi_conf).

    Same source _save_eq_state()/_load_eq_state() write for the EQ conf's own
    ``boost`` node, so the HeSuVi chain's compensation can never disagree with
    what is actually baked into that channel's EQ (issue #237) — reading a
    separately-cached value here could otherwise go stale for the interval
    between an Apply and the next EQ regeneration.
    """
    state = _load_eq_state(channel)
    boost_db = float(state["boost_db"]) if state else 0.0
    return max(-12.0, min(12.0, boost_db))


# ── Constants ─────────────────────────────────────────────────────────────────


def _aux_enabled() -> bool:
    """Whether the optional Aux channel is switched on (#209).

    Read per call rather than cached: the user can turn it on while the daemon
    is running, and a stale answer here means either a HeSuVi convolver running
    for a channel nobody asked for, or a channel with no chain behind it.
    """
    try:
        from arctis_sound_manager.settings import GeneralSettings
        return bool(GeneralSettings.read_from_file().aux_enabled)
    except Exception:  # noqa: BLE001
        return False


def spatial_channels() -> tuple[str, ...]:
    """The channels that own an 8-channel HeSuVi chain right now."""
    return _SPATIAL_BASE + (("aux",) if _aux_enabled() else ())


def _hesuvi_wanted(channel: str) -> bool:
    """Whether *channel* needs its HeSuVi convolver loaded at all (#460).

    Spatial Audio explicitly switched OFF means nothing can ever be routed into
    the HRTF chain, yet an idle convolver still costs ~160 us per cycle (about
    10 % of a core for the three chains) because filter-chain keeps processing
    silence. Auto counts as wanted: it engages and disengages by itself, and
    restarting filter-chain on every engage is what crashed the convolver in
    #230, so its chain stays loaded.
    """
    return bool(_spatial_enabled(channel))


def _aux_conf_names() -> tuple[str, ...]:
    """Every conf of the Aux channel (its EQ, and the HeSuVi/downmix/levels one)."""
    return ("sonar-aux-eq.conf", _hesuvi_conf_name("aux"))


def remove_unused_aux_confs() -> bool:
    """Delete the Aux channel's confs while Aux is switched off (#460).

    Nothing ever removed them: switching Aux off only dropped the loopback, so
    the Aux EQ and HeSuVi chains kept running (silence, but a full convolver
    every cycle) until the user deleted the files by hand. True when a file was
    removed, i.e. the caller owes filter-chain one restart. Safe mode wins:
    the confs are deliberately moved aside there.
    """
    if _aux_enabled() or _filter_chain_safe_mode or _SAFE_MODE_MARKER.exists():
        return False
    removed = False
    for name in _aux_conf_names():
        path = _CONF_DIR / name
        try:
            if path.exists():
                path.unlink()
                _log.info("Aux is off: removed %s (#460)", name)
                removed = True
        except OSError as exc:
            _log.warning("remove_unused_aux_confs: %s: %s", name, exc)
    return removed


# Where the HeSuVi convolver reads its impulse response from. generate_hesuvi_conf
# writes this exact path into every convolver node.
_HRIR_DEST = Path.home() / ".local" / "share" / "pipewire" / "hrir_hesuvi" / "hrir.wav"


def _get_physical_out_game() -> str:
    """Stereo PCM used by game, media and HeSuVi (pro-output-1 on dual-PCM devices)."""
    from arctis_sound_manager import device_state as _ds
    return _ds.get_physical_out_game()


def _get_physical_out_chat() -> str:
    """Mono PCM used by chat and sidetone (pro-output-0 on dual-PCM devices)."""
    from arctis_sound_manager import device_state as _ds
    return _ds.get_physical_out_chat()


CHANNEL_OUTPUTS_FILE = Path.home() / ".config" / "arctis_manager" / "channel_output_devices.json"


def _load_channel_outputs() -> dict:
    try:
        data = json.loads(CHANNEL_OUTPUTS_FILE.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def channel_destination(channel: str, data: list | None = None) -> str:
    """Which device *channel* should end up on.

    The user's per-channel choice when they have made one, and the headset
    otherwise. Selecting a device has to mean "send this channel there", not
    "drag this channel's applications onto that sink" — the latter is what the
    home page used to do, and the routing-override replay dragged them straight
    back, so the choice appeared to do nothing at all.

    A saved device that is not in the graph (earbuds in their case, a dock
    unplugged) falls back to the headset rather than leaving the channel linked
    to nothing, and is picked up again by the watchdog as soon as it returns.
    """
    from arctis_sound_manager.pw_utils import pw_node_exists

    physical = (_get_physical_out_chat() if channel == "chat"
                else _get_physical_out_game())

    chosen = _load_channel_outputs().get(channel)
    if not chosen or chosen == physical:
        return physical
    if pw_node_exists(chosen, data):
        return chosen
    # The same device under another card profile (hdmi-stereo -> hdmi-surround71
    # renames the sink): the saved choice still means it.
    from arctis_sound_manager.pw_utils import _pw_dump, node_candidates, resolve_device_name
    renamed = resolve_device_name(
        chosen, node_candidates(data if data is not None else _pw_dump()))
    if renamed:
        return renamed

    _log.info("channel '%s': saved output '%s' is not present — using %s",
              channel, chosen, physical or "(no device)")
    return physical


def _get_physical_in() -> str:
    """Return the ALSA input node name for the currently connected device, or ''."""
    from arctis_sound_manager import device_state as _ds
    return _ds.get_physical_in()


def _device_attached() -> bool:
    from arctis_sound_manager import device_state as _ds
    return _ds.is_device_set()


def _sync_output_setting_snapshot() -> None:
    """Record the current ``external_output_device`` setting as the one the
    output conf was just (re)built for. Best-effort: a failure here only
    means the next tick pays one extra reconciliation pass, never a crash.
    """
    try:
        path = _output_setting_snapshot_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_read_external_output_setting())
    except OSError as exc:
        _log.warning("Could not record external-output setting snapshot: %s", exc)


def remembered_output_target() -> tuple[str, str]:
    """``(setting value, node.name)`` the Output conf on disk was built for."""
    conf = _CONF_DIR / "sonar-output-eq.conf"
    return (_read_output_setting_snapshot(),
            _target_already_written(conf) if conf.exists() else "")


def _resolve_external_output(target_override: str | None = None, *,
                             hardware_only: bool = False) -> tuple[str, int, str]:
    """Detect the external output sink (HDMI / DisplayPort / aux) at runtime.

    Queries PipeWire via pulsectl to get the actual channel count and position
    of the target sink, so the generated filter-chain conf matches the hardware
    (2.0 stereo, 5.1 surround, 7.1 surround, …).

    Returns (sink_name, channels, position_str).
    Falls back to ("", 2, "FL FR") when no suitable sink is found.

    With no *target_override*, the user's saved ``external_output_device``
    setting is consulted before falling back to auto-detection. Without that
    step the GUI and the daemon disagreed: the GUI passes the user's choice as
    an override, but ``ensure_sonar_eq_configs()`` calls this with none, so it
    would auto-detect a *different* sink, see a mismatch against the conf on
    disk and regenerate it — silently reverting the user's pick on every
    startup and every repair pass. It also made the headset unselectable in
    practice (issue #139), since auto-detection deliberately skips it.
    """
    if not target_override:
        target_override = _read_external_output_setting()
    try:
        import pulsectl
        from arctis_sound_manager.external_output import pick_external_sink
        from arctis_sound_manager import shared_pulse
        with shared_pulse.connection() as p:
            # Match node.name OR node.nick: the setting stores a nick (that is
            # the id the D-Bus options list hands out), while callers that
            # already resolved a sink pass a node.name — possibly one made
            # under another card profile, which pick_external_sink also follows.
            sinks = p.sink_list()
            if hardware_only:
                # Restore receives a node name over D-Bus. Never feed an
                # ASM channel back into itself or match another sink's nick.
                from arctis_sound_manager.pw_utils import is_external_output_sink
                sinks = [s for s in sinks if s.name == target_override
                         and is_external_output_sink(s, allow_headset=True)]
                if len(sinks) != 1:
                    return "", 2, "FL FR"
            chosen = pick_external_sink(sinks, target_override)
            if chosen is not None:
                ch = chosen.channel_count
                return chosen.name, ch, _EXT_OUTPUT_POSITIONS.get(ch, "FL FR")
    except Exception:
        pass
    return "", 2, "FL FR"


_CONF_DIR = Path.home() / ".config" / "pipewire" / "filter-chain.conf.d"

# ── Smart Volume presets (LADSPA SC4M compressor) ────────────────────────────
#
# Each mode defines base compressor parameters.  The *level* (0-100) scales
# the ratio from 1 (bypass) up to the mode's max ratio and adjusts the
# makeup gain proportionally.
#
# SC4M ports: RMS/peak, Attack (ms), Release (ms), Threshold (dB),
#             Ratio (1:n), Knee (dB), Makeup (dB)
#
# Thresholds are Sonar's loudness targets (RenderSettings.
# LoudnessTypeToLoudnessLevel: Soft -27, Balanced -18, Extreme -9 dB, sent as
# Compressor1ThresholdDB). Ratio, knee, attack and release stay ours: Sonar's
# live in its native DSP, which cannot be read.


# ── Low-level helpers ─────────────────────────────────────────────────────────


# ── HRIR choice ───────────────────────────────────────────────────────────────


# Backup dir for safe mode: a sibling of _CONF_DIR. PipeWire's filter-chain
# loader ignores it because it is not the *.conf.d directory it scans.
_CONF_DIR_DISABLED = _CONF_DIR.parent / "filter-chain.conf.d.disabled"

# Disk marker for safe-mode persistence across daemon restarts (Correctif 2,
# issue #88).  Written by _enter_filter_chain_safe_mode(), removed by
# reset_filter_chain_safe_mode().  PipeWire filter-chain crash-loops survive
# daemon restarts — without the marker, ASM would re-enable the crashing
# configs on the next session start.
_SAFE_MODE_MARKER = Path.home() / ".config" / "arctis_manager" / "filter_chain_safe_mode.json"

# Set once the safe-mode fallback has run, to stop any code path from recursing
# back into the crash-loop handler.  Initialised from the disk marker so the
# flag survives a daemon restart (the filter-chain crash-loop persists across
# restarts until the configs are removed).
# Reset explicitly via reset_filter_chain_safe_mode() on a deliberate user action.
_filter_chain_safe_mode: bool = _SAFE_MODE_MARKER.exists()


def reset_filter_chain_safe_mode() -> None:
    """Clear the safe-mode flag and remove the disk marker so the next
    _restart_filter_chain() re-enables EQ configs. Call this when the user
    deliberately re-enables EQ after a safe-mode warning."""
    global _filter_chain_safe_mode
    _filter_chain_safe_mode = False
    try:
        _SAFE_MODE_MARKER.unlink(missing_ok=True)
    except OSError as exc:
        _log.warning("reset_filter_chain_safe_mode: could not remove marker: %s", exc)


def is_filter_chain_safe_mode_armed() -> bool:
    """True when the on-disk safe-mode marker exists (issue #88).

    Cheap file stat the GUI can poll to surface a 'safe mode is on / re-enable
    EQ' banner, even though it runs in a different process from the daemon."""
    return _SAFE_MODE_MARKER.exists()


def _restore_disabled_configs() -> None:
    """Move the ASM configs safe mode set aside back into the active dir.

    Overwrites any stale copy already present and removes the (now-empty)
    disabled dir. Downstream regeneration refreshes their contents."""
    try:
        if not _CONF_DIR_DISABLED.exists():
            return
        _CONF_DIR.mkdir(parents=True, exist_ok=True)
        for name in _ASM_CONF_NAMES:
            src = _CONF_DIR_DISABLED / name
            if src.exists():
                try:
                    src.replace(_CONF_DIR / name)  # overwrites any stale copy
                except OSError as exc:
                    _log.warning("safe mode: could not restore %s: %s", name, exc)
        try:
            _CONF_DIR_DISABLED.rmdir()  # only succeeds once empty
        except OSError:
            pass
    except Exception as exc:
        _log.debug("safe mode: restore step failed: %s", exc)


def clear_safe_mode_and_restore() -> None:
    """User-initiated safe-mode reset: restore the disabled EQ configs, clear
    the latch, and restart the filter-chain so EQ audio returns.

    Unlike maybe_recover_from_safe_mode() this is unconditional (no version
    gate) — it's what the GUI 'Re-enable EQ' button triggers. The restart goes
    through _restart_filter_chain(), so if the graph genuinely still crashes it
    re-arms safe mode rather than crash-looping."""
    _restore_disabled_configs()
    reset_filter_chain_safe_mode()
    _restart_filter_chain()


def maybe_recover_from_safe_mode() -> bool:
    """Auto-clear safe mode when the environment changed since it was armed.

    Safe mode (issue #88) latches on a filter-chain SEGV crash-loop and then
    suppresses EQ config regeneration until cleared. Historically the only way
    out was deleting the marker by hand, so a user stayed in flat/no-EQ audio
    forever even after the crash cause was fixed by an ASM or PipeWire update.

    This clears the latch once when the recorded ASM or PipeWire version differs
    from the current one, restores the configs safe mode moved aside, and lets
    the normal init path regenerate + re-test them. If the filter-chain still
    crashes, ensure_filter_chain_healthy()/the watchdog simply re-arm — now
    stamped with the new versions, so a still-broken system won't thrash on
    every boot.

    Returns True if safe mode was cleared for a recovery attempt."""
    if not _filter_chain_safe_mode:
        return False

    try:
        import json as _json
        stored = _json.loads(_SAFE_MODE_MARKER.read_text())
    except Exception:
        stored = {}
    current = _current_env_versions()

    changed = any(
        stored.get(k) != current.get(k)
        for k in ("asm_version", "pipewire_version")
    )
    if not changed:
        _log.info(
            "safe mode armed, environment unchanged (asm=%s pipewire=%s) — "
            "staying in safe mode, not re-testing",
            current.get("asm_version"), current.get("pipewire_version"),
        )
        return False

    _log.warning(
        "safe mode: environment changed since arming (asm %s->%s, pipewire "
        "%s->%s) — auto-clearing to re-test the filter-chain; it will re-arm "
        "automatically if it still crashes",
        stored.get("asm_version"), current.get("asm_version"),
        stored.get("pipewire_version"), current.get("pipewire_version"),
    )

    # Restore the configs safe mode moved aside so the re-test runs the full
    # graph; regeneration downstream will refresh their contents.
    _restore_disabled_configs()
    reset_filter_chain_safe_mode()
    return True


def _enter_filter_chain_safe_mode() -> None:
    """Move ASM-generated configs out of filter-chain.conf.d/ and restart once.

    Called when the filter-chain is detected in a SEGV crash-loop after a
    restart. Only moves files in _ASM_CONF_NAMES; never touches unrelated/system
    configs. Idempotent and guarded against recursion via _filter_chain_safe_mode
    (set before any work begins)."""
    global _filter_chain_safe_mode
    if _filter_chain_safe_mode:
        return  # already in safe mode — never recurse
    _filter_chain_safe_mode = True

    # Persist safe-mode flag to disk so it survives a daemon restart (issue #88
    # Correctif 2): the filter-chain crash-loop is not reset by restarting ASM,
    # so without the marker check_and_fix_stale_configs / ensure_sonar_eq_configs
    # would re-enable the crashing configs on the next session.
    try:
        import datetime as _dt
        import json as _json
        _SAFE_MODE_MARKER.parent.mkdir(parents=True, exist_ok=True)
        _SAFE_MODE_MARKER.write_text(_json.dumps({
            "timestamp": _dt.datetime.now().isoformat(),
            "reason": "crash-loop detected after filter-chain restart",
            # Recorded so maybe_recover_from_safe_mode() only re-tests once the
            # ASM/PipeWire version changes, not on every boot (issue #88).
            **_current_env_versions(),
        }))
    except OSError as exc:
        _log.warning("safe_mode: could not write marker %s: %s", _SAFE_MODE_MARKER, exc)

    from arctis_sound_manager import service_control as sc

    moved: list[str] = []
    try:
        _CONF_DIR_DISABLED.mkdir(parents=True, exist_ok=True)
        for name in _ASM_CONF_NAMES:
            src = _CONF_DIR / name
            if src.exists():
                try:
                    src.rename(_CONF_DIR_DISABLED / name)
                    moved.append(name)
                except OSError as exc:
                    _log.warning("safe_mode: could not move %s: %s", name, exc)
    except OSError as exc:
        _log.warning("safe_mode: could not create backup dir %s: %s",
                     _CONF_DIR_DISABLED, exc)

    _log.warning(
        "filter-chain SAFE MODE: disabled ASM EQ configs because the filter-chain "
        "entered a SEGV crash-loop after restart. Moved %d config(s) to %s: %s. "
        "Audio will be flat but stable. Use 'Report a Bug' to capture diagnostics.",
        len(moved), _CONF_DIR_DISABLED, moved,
    )

    # Restart once more — with no ASM modules to load the filter-chain should
    # come up clean and give flat-but-stable audio instead of a permanent cut.
    sc.restart("filter-chain", timeout=15)


def _poll_filter_chain_stable() -> bool:
    """Poll filter-chain stability: 3 checks, 1 s apart.

    Returns True if ``sc.is_active("filter-chain")`` returns True at least once
    within the grace period.  A SEGV crash-loop keeps the service in
    auto-restart/failed state between systemd's rapid restarts, so is_active()
    stays False throughout.

    Extracted from ``_restart_filter_chain()`` so it can be reused by
    ``ensure_filter_chain_healthy()`` (Correctif 1, issue #88)."""
    import time
    from arctis_sound_manager import service_control as sc

    for _ in range(3):
        time.sleep(1.0)
        if sc.is_active("filter-chain"):
            return True
    return False


def _restart_filter_chain() -> None:
    """Restart the filter-chain service with crash-loop detection and fallback.

    After the restart, polls sc.is_active() via _poll_filter_chain_stable()
    over a short grace period. A SEGV crash-loop keeps the service in
    auto-restart/failed state, so is_active() returns False; on that signal we
    enter safe mode (see _enter_filter_chain_safe_mode). The fallback runs at
    most once per process and cannot recurse."""
    from arctis_sound_manager import service_control as sc

    if _filter_chain_safe_mode:
        _log.warning(
            "filter-chain restart skipped: safe mode active (EQ configs disabled "
            "after a prior crash-loop). Change a setting to re-enable.")
        return

    # Parking the graph before the SIGTERM (issue #100: PipeWire 1.6.7 segfaults
    # when filter-chain is killed mid-cycle) is now sc.restart's job for every
    # "filter-chain" caller (#233), not just this one — see service_control.restart.
    if not sc.can_manage():
        _log.info("filter-chain restart skipped: no init manager ASM can drive (#320)")
        return
    if not sc.restart("filter-chain", timeout=15):
        # Could not issue the restart: not evidence of a crash-loop.
        _log.warning("filter-chain restart command failed — not judging it a crash-loop")
        return

    if not _poll_filter_chain_stable():
        _log.warning(
            "filter-chain did not stay active after restart (crash-loop "
            "detected) — entering safe mode")
        _enter_filter_chain_safe_mode()


def filter_chain_graph_healthy(graph: list | None) -> bool:
    """True when *graph* (a ``pw-dump`` payload the caller already holds) shows
    every ASM filter-chain config on disk loaded as a live node.

    The init system need not be asked about a service whose nodes are in the
    graph: they only exist while the filter-chain process runs, and a crash
    loop makes them vanish. Conservative by construction: ``None`` (unreadable
    graph), no ASM config on disk, or any config whose node is absent or not
    in the table below all return False, i.e. "cannot tell, ask the init
    system", which is the behaviour before this check existed."""
    if not graph:
        return False
    from arctis_sound_manager.stream_mix import STREAM_MIX_INPUT_NODE
    expected: list[str] = []
    for name in _ASM_CONF_NAMES:
        if not (_CONF_DIR / name).exists():
            continue
        if name.startswith("sonar-") and name.endswith("-eq.conf"):
            expected.append(f"effect_input.{name[:-len('.conf')]}")
        elif name == "sink-virtual-surround-7.1-hesuvi.conf":
            expected.append("effect_input.virtual-surround-7.1-hesuvi")
        elif name == "sink-virtual-surround-7.1-hesuvi-media.conf":
            expected.append("effect_input.virtual-surround-7.1-hesuvi-media")
        elif name == "sonar-stream-mix.conf":
            expected.append(STREAM_MIX_INPUT_NODE)
        else:
            return False
    if not expected:
        return False
    present = {
        o.get("info", {}).get("props", {}).get("node.name")
        for o in graph if o.get("type", "").endswith("Node")
    }
    return all(n in present for n in expected)


def ensure_filter_chain_healthy(graph: list | None = None) -> bool:
    """Detect a crash-looping filter-chain at boot or device-attach time and arm
    the safe-mode fallback if needed (Correctif 1, issue #88; start-then-poll
    behaviour adapted from PR #104 for issue #88's Fedora reports).

    Checks (in order):
    0. If none of ``_ASM_CONF_NAMES`` exist on disk in ``_CONF_DIR``, ASM
       cannot be the cause of whatever state filter-chain is in — return True
       immediately without touching the service at all.
    1. ``sc.is_active("filter-chain")`` — if False, the service may simply not
       have started yet (a boot-ordering race, or it was disabled). Instead of
       treating that alone as a crash-loop, call ``sc.start("filter-chain")``
       and poll for stability via ``_poll_filter_chain_stable()``: if it comes
       up and stays up, return True without ever entering safe mode. If it
       stays down (or crashes again), that *is* a crash-loop — enter safe mode
       exactly as before. This avoids disabling the EQ on a merely-not-yet-
       started service while still catching a genuine crash-loop.
    2. ``NRestarts`` (systemd only) — if >= 3 the service has restarted at
       least 3 times, which strongly indicates a crash-loop.
    2b. On dinit (where ``NRestarts`` has no equivalent, SD-2), a
        ``_dinit_crash_loop_settled()`` fallback watches the service live for
        up to 12 s and treats it settling into STOPPED as dinit's own
        restart-limit having been hit — see that function's docstring for why
        this is init-appropriate rather than an invented output format.

    If unhealthy → calls ``_enter_filter_chain_safe_mode()`` which moves ASM
    configs aside and restarts filter-chain without them so audio is flat but
    stable rather than permanently cut.

    *graph*: the ``pw-dump`` payload of the caller's tick, when it has one (the
    watchdog escalations). If it shows every ASM filter-chain node loaded
    (:func:`filter_chain_graph_healthy`) the init system is not asked at all:
    this runs every ~30 s while a link hop stays unlinked for reasons that have
    nothing to do with the service (rule S1, idle means quiet). Boot/attach
    callers pass nothing and always query.

    Returns True when the filter-chain appears healthy (or there is nothing
    ASM could have broken).  Returns False when safe mode was entered or was
    already active.

    Callers must not call this in a tight loop — each call may block up to
    ``3 × 1 s`` for the poll and ``5 s`` for the NRestarts subprocess (or, on
    dinit, up to 12 s for the ``_dinit_crash_loop_settled()`` fallback)."""
    from arctis_sound_manager import service_control as sc

    if _filter_chain_safe_mode:
        return False  # already in safe mode — nothing more to do

    # If ASM never wrote any config, it cannot have caused a crash loop —
    # skip touching the service entirely.
    if not any((_CONF_DIR / name).exists() for name in _ASM_CONF_NAMES):
        return True

    if graph is not None and filter_chain_graph_healthy(graph):
        return True

    # No init manager ASM can drive (unknown init, OpenRC — #320): a service
    # that cannot be started is not a service that crashed. Judging it a
    # crash-loop moved the user's micro EQ configs aside for nothing.
    if not sc.can_manage():
        _log.info(
            "ensure_filter_chain_healthy: init manager %r cannot be driven by ASM — "
            "not judging filter-chain health (no safe mode)", sc.detect_init())
        return True

    # Primary check: is the service running right now?
    if not sc.is_active("filter-chain"):
        _log.warning(
            "ensure_filter_chain_healthy: filter-chain is not active at "
            "boot/attach — starting it and checking for stability before "
            "deciding on safe mode"
        )
        if not sc.start("filter-chain"):
            # The start command itself failed or could not be issued: that says
            # nothing about a crash-loop, so never infer one from it.
            _log.warning(
                "ensure_filter_chain_healthy: could not start filter-chain — "
                "not a crash-loop, leaving the EQ configs alone")
            return True
        if _poll_filter_chain_stable():
            return True
        _log.warning(
            "ensure_filter_chain_healthy: filter-chain did not stay active "
            "after start (crash-loop detected) — entering safe mode"
        )
        _enter_filter_chain_safe_mode()
        return False

    # Secondary check (systemd only): NRestarts — a high restart count means
    # the service has been repeatedly crashing even if it appears momentarily
    # active between systemd's rapid auto-restarts. Goes through service_control
    # so no raw systemctl spawn escapes the posix_spawn path (issue #123).
    n_restarts = sc.nrestarts("filter-chain")
    if n_restarts is not None:
        if n_restarts >= 3:
            _log.warning(
                "ensure_filter_chain_healthy: filter-chain NRestarts=%d "
                "(crash-loop detected) — entering safe mode",
                n_restarts,
            )
            _enter_filter_chain_safe_mode()
            return False
    elif sc.detect_init() == "dinit" and _dinit_crash_loop_settled("filter-chain"):
        # SD-2: dinit exposes no restart counter (see
        # _dinit_crash_loop_settled()'s docstring), so a service that looked
        # active on the primary check above is instead watched live for it
        # settling into STOPPED — dinit's own restart-limit having fired.
        _log.warning(
            "ensure_filter_chain_healthy: filter-chain settled into an "
            "inactive state after a live crash-loop observation window "
            "(dinit restart-limit reached) — entering safe mode"
        )
        _enter_filter_chain_safe_mode()
        return False

    return True


def ensure_hrir_materialized(hrir_id: str | None = None) -> bool:
    """Guarantee the HeSuVi HRIR WAV exists on disk so the convolver can load.

    generate_hesuvi_conf() always points every convolver node at
    :data:`_HRIR_DEST`. If that file is missing the convolver fails to load,
    the ``effect_input.virtual-surround-7.1-hesuvi`` node never appears in the
    graph, and enabling Spatial Audio routes game/media at a dead target =
    dead silence (issue #100). This copies the configured HRIR — or the
    bundled :data:`_DEFAULT_HRIR_ID` fallback — into place when it is absent.

    Idempotent: a no-op when a non-empty WAV already exists (so it is cheap to
    call on every device init / watchdog pass). Returns True if it wrote the
    file. Unlike :func:`apply_hrir_choice` it never overwrites an existing
    WAV, so it does not fight a user's explicit profile choice.
    """
    try:
        if _HRIR_DEST.exists() and _HRIR_DEST.stat().st_size > 0:
            return False
    except OSError:
        pass

    from arctis_sound_manager.hrir_catalog import package_hrir_path
    if hrir_id is None:
        try:
            from arctis_sound_manager.settings import GeneralSettings
            hrir_id = GeneralSettings.read_from_file().hrir_id
        except Exception:
            hrir_id = None

    src = package_hrir_path(hrir_id) if hrir_id else None
    if src is None:
        src = package_hrir_path(_DEFAULT_HRIR_ID)
    if src is None:
        _log.warning(
            "No bundled HRIR WAV available to materialise (wanted %s)",
            hrir_id or _DEFAULT_HRIR_ID,
        )
        return False

    import shutil
    try:
        _HRIR_DEST.parent.mkdir(parents=True, exist_ok=True)
        _HRIR_DEST.unlink(missing_ok=True)
        shutil.copy(src, _HRIR_DEST)
        _log.info("Materialised HRIR %s → %s", src.stem, _HRIR_DEST)
        return True
    except OSError as exc:
        _log.warning("Failed to materialise HRIR WAV: %s", exc)
        return False


def apply_hrir_choice(hrir_id: str | None) -> None:
    """Copy the chosen HRIR WAV to ~/.local/share/pipewire/hrir_hesuvi/hrir.wav
    and restart filter-chain so PipeWire picks up the new file.

    A restart is unavoidable here (Phase 4, issue #100/#88): the convolver
    nodes only read the HRIR WAV once, at load time. Everything else in
    Phase 3 exists specifically so this stays the ONLY remaining restart in
    the Spatial Audio feature set. The restart recreates the game/media EQ
    nodes with node.autoconnect=false and nothing linked into them yet, so
    ensure_spatial_eq_links() re-establishes the EQ→target link once the
    service is back up (idempotent, no-op if safe mode was entered instead).

    A falsy *hrir_id* falls back to the bundled default rather than leaving
    the WAV absent (which would silence Spatial Audio, issue #100)."""
    import shutil
    from arctis_sound_manager.hrir_catalog import package_hrir_path
    src = package_hrir_path(hrir_id) if hrir_id else package_hrir_path(_DEFAULT_HRIR_ID)
    if src is None:
        _log.warning("HRIR WAV not found for id: %s", hrir_id or _DEFAULT_HRIR_ID)
    else:
        _HRIR_DEST.parent.mkdir(parents=True, exist_ok=True)
        _HRIR_DEST.unlink(missing_ok=True)  # remove read-only copies (e.g. from Nix store)
        shutil.copy(src, _HRIR_DEST)
        _log.info("HRIR changed → %s", src.name)
    _restart_filter_chain()
    ensure_spatial_eq_links(spatial_channels())


def _is_neutral_band(band: EqBand) -> bool:
    """A band that is an exact identity: a gain-controlled filter at 0 dB (#460).

    Low/high-pass, notch and band-pass types filter at any gain and are never
    neutral — the same split the rack uses (_RACK_TYPES)."""
    return band.type in _RACK_TYPES and abs(float(band.gain)) < 0.01


def _conf_is_flat_bypass(path: Path) -> bool:
    """Whether *path* currently holds a biquad-free pass-through conf (#460)."""
    try:
        text = path.read_text()
    except OSError:
        return False
    return "label = copy" in text and "label = bq_" not in text


def eq_state_is_neutral(channel: str) -> bool:
    """Whether the saved EQ state of *channel* is an identity transform (#460)."""
    state = _load_eq_state(channel)
    if state is None:
        return False
    if (state["smart_volume"] or {}).get("enabled"):
        return False
    if any(abs(float(state[k])) >= 0.01
           for k in ("basses_db", "voix_db", "aigus_db", "boost_db")):
        return False
    return all(not _is_active(b) or _is_neutral_band(b) for b in state["bands"])


# ── Config generator — game / chat ────────────────────────────────────────────

def generate_sonar_eq_conf(
    channel: str,
    bands: list[EqBand],
    basses_db: float,
    voix_db: float,
    aigus_db: float,
    output_path: Path | None = None,
    spatial_audio: bool = True,
    media_spatial_audio: bool = True,
    boost_db: float = 0.0,
    smart_volume: dict | None = None,
    target_override: str | None = None,
    collapse_neutral: bool | None = None,
) -> str:
    """
    Build and optionally write a filter-chain .conf for a game/chat/media/output EQ channel.

    *collapse_neutral* (#460): whether enabled bands sitting at 0 dB count as
    "no bands" for the flat-bypass decision. ``True`` at natural regeneration
    points (daemon start, stale-config repair); ``False`` never collapses them;
    ``None`` (the GUI apply path) keeps whatever shape is already on disk — a
    channel already flat stays flat, a channel with a full rack keeps it, so a
    band dragged through 0 dB never swaps the graph shape (= never restarts).

    Game channel: 8ch 7.1, single filter nodes (PipeWire auto-duplicates per channel),
    no explicit inputs/outputs, targets HeSuVi virtual surround.
    Chat channel: 2ch stereo, L/R filter pairs, explicit inputs/outputs, targets ALSA.
    Media channel: 8ch 7.1, same node shape as game, targets HeSuVi virtual surround.
    Output channel: 8ch 7.1, single filter nodes, targets external sink (HDMI, etc.).

    Game/media channel count and static target no longer depend on
    *spatial_audio*/*media_spatial_audio* (Phase 3, issue #100/#88): both
    channels are now ALWAYS 8ch and their playback.props always carries the
    HeSuVi node name as a frozen hint, with ``node.autoconnect=false`` so
    WirePlumber never actually uses it to link. This keeps the generated conf
    byte-identical across a Spatial Audio toggle — which is what lets
    ``diff_filter_conf``/the "unchanged conf" guard in ``_ApplyWorker`` skip
    the filter-chain restart entirely for that toggle. The *actual* routing
    decision (HeSuVi vs. physical output) is made live by
    :func:`ensure_spatial_eq_links`, which moves ASM's own
    ``effect_output.sonar-<channel>-eq`` → {HeSuVi | physical} link — exactly
    the same "ASM owns this link" pattern ``pw_utils.ensure_loopback_link``
    already uses for the loopback→EQ links (issue #100). The two parameters
    are kept (unused for game/media routing) purely for source compatibility
    with existing call sites.
    """
    if channel not in ("game", "chat", "media", "aux", "output"):
        raise ValueError(
            f"channel must be 'game', 'chat', 'media', 'aux' or 'output', got {channel!r}")

    # Chat also owns its link (issue #242): it targets the native mono chat
    # PCM by default, and without node.autoconnect=false PipeWire locks the
    # node's negotiated format to that 1-channel target at load time — so a
    # later runtime relink to a user-chosen external stereo device only has
    # one source channel to connect, playing mono/left-only.
    # Output also owns its link (issue #246): without node.autoconnect=false,
    # a device that hasn't enumerated yet at daemon startup (a TV still
    # waking from standby) leaves WirePlumber's own default-sink policy free
    # to grab the freshly-created node and connect it to whatever is
    # currently the default sink — the headset — before ASM's watchdog
    # (ensure_physical_output_links) ever gets a say.
    owns_link = channel in spatial_channels() or channel in ("chat", "output")
    sink_name = f"effect_input.sonar-{channel}-eq"

    # Only a conf written to the channel's real path represents the live EQ;
    # callers passing an explicit output_path are diffing or testing, and must
    # not overwrite the state snapshot (CHA-7).
    writes_live_conf = output_path is None
    if output_path is None:
        output_path = _CONF_DIR / f"sonar-{channel}-eq.conf"

    if channel == "chat":
        # Only chat still targets the physical Arctis output directly from
        # this conf and therefore needs a connected device to resolve a
        # target. Game and media always target HeSuVi (frozen hint, see
        # docstring) regardless of device-attach state — HeSuVi's OWN conf is
        # what needs the device.
        target = target_override or (_get_physical_out_chat() if _device_attached() else "")
        if not target:
            target = _target_already_written(output_path)
        channels = _CHANNEL_CHANNELS[channel]
        position = _CHANNEL_POSITION[channel]
    elif channel == "output":
        target, channels, position = _resolve_external_output(target_override)
        # A configured sink that is merely absent — a monitor asleep over
        # DPMS, a TV between power states — must not have its target erased
        # from the conf. The conf is the daemon's only record of where the
        # channel returns to; rewriting it with node.target = "" while the
        # setting still names the monitor leaves the watchdog with nothing to
        # restore. Keep the target and layout already written, exactly as the
        # chat branch above does for a device this process cannot see.
        #
        # Only when a choice actually exists: an empty setting and no
        # override means the user has not picked an external output, and a
        # stale target must not survive that.
        preserved = False
        if not target and (target_override or _read_external_output_setting()):
            preserved_target = _target_already_written(output_path)
            if preserved_target:
                target = preserved_target
                layout = _conf_layout(output_path)
                if layout is not None:
                    channels, position = layout
                preserved = True
                _log.info(
                    "Output channel's configured sink is absent — keeping "
                    "%r in %s so the channel can return to it",
                    preserved_target, output_path.name,
                )
        # CHA-6: record which raw external_output_device setting produced
        # this target, so a later read can tell — cheaply, without a
        # pulsectl round-trip — whether the setting has since moved on
        # without this conf being rewritten to match. Only once resolution
        # actually found a sink (issue #246): a device that is still
        # settling in the graph right after a hotplug (a TV just switched
        # on) makes _resolve_external_output() come back empty, and syncing
        # the snapshot anyway would lock that failure in as "reconciled"
        # forever — the next read only compares the setting against this
        # snapshot and would never notice anything needs retrying. A
        # preserved target is not a successful resolution either, so it must
        # not update the snapshot.
        if target and not preserved:
            _sync_output_setting_snapshot()
    else:
        # game / media: always 8ch, always (nominally) targets HeSuVi.
        target = target_override or _CHANNEL_TARGET.get(channel, "")
        channels = _CHANNEL_CHANNELS[channel]
        position = _CHANNEL_POSITION[channel]

    boost_db = max(-12.0, min(12.0, boost_db))

    # Collect active filter nodes: preset bands (only enabled ones) + macro
    # sliders. Once the channel is not fully flat, the 3 macro nodes are
    # ALWAYS emitted — even at Gain=0.0 — instead of only when non-zero
    # (Phase 1, issue #100/#88): a bq_peaking node at Gain=0.0 is a true unity
    # passthrough, so this keeps the node count/order stable while the user
    # drags a macro slider across zero, which previously added/removed a node
    # and forced a filter-chain restart on every crossing. The bands get the
    # same treatment one phase later — they go into a fixed-size rack, see
    # _band_slot_rack. The fully-flat case (no bands, all macros/boost at 0)
    # still takes the cheap _bypass_conf "copy" path below — the one-time
    # transition in/out of that state is the only structural change left.
    active_bands: list[EqBand] = [b for b in bands if _is_active(b)]
    # #460: an idle chain still costs one biquad per slot per channel, even at
    # 0 dB. Bands that cannot change the signal (a gain-controlled type at
    # 0 dB) do not make the channel non-flat. Smart Volume is a compressor,
    # not an identity, so it always keeps the full chain.
    if collapse_neutral is None:
        collapse_neutral = _conf_is_flat_bypass(output_path)
    smart_on = bool(smart_volume and smart_volume.get("enabled"))
    if collapse_neutral and not smart_on:
        shaping_bands = [b for b in active_bands if not _is_neutral_band(b)]
    else:
        shaping_bands = active_bands
    macro_values = {"basses": basses_db, "voix": voix_db, "aigus": aigus_db}
    is_flat = (
        not shaping_bands
        and not smart_on
        and all(abs(v) < 0.01 for v in macro_values.values())
        and abs(boost_db) < 0.01
    )
    macro_bands: list[tuple[str, EqBand]] = []
    if not is_flat:
        for macro, db in macro_values.items():
            p = _MACRO_PARAMS[macro]
            macro_bands.append((macro, EqBand(
                freq=p["freq"], gain=db, q=p["q"], type="peakingEQ", enabled=True,
            )))

    band_slots = [] if is_flat else _band_slot_rack(active_bands)

    all_filters: list[tuple[str, EqBand]] = (
        [(f"bq{i}", b) for i, b in enumerate(band_slots)]
        + [(f"macro_{name}", b) for name, b in macro_bands]
    )

    # Passthrough / bypass if nothing to do
    if not all_filters:
        text = _bypass_conf(sink_name, target, channels, position, channel=channel,
                             owns_link=owns_link)
        _write_conf(output_path, text)
        if writes_live_conf:
            _save_eq_state(channel, bands, basses_db, voix_db, aigus_db,
                           boost_db, smart_volume)
        return text

    # Headroom for the curve's boosts. A band at +5 dB pushes any source
    # that already sits near full scale over it, and what the user then
    # hears depends on what comes next: the HeSuVi chain's limiter working
    # flat out (a garbled, pumping "the file is broken" — the same file is
    # fine on a phone), or the device clipping outright. Every equaliser
    # with a preamp does the same thing here: the whole curve is lowered by
    # its largest positive gain, so no band can raise anything above where
    # it came in. Applied at the boost stage, which is where the chain
    # already has a full-band gain; the user's own Boost still sits on top.
    node_boost_db = boost_db - eq_headroom_db(active_bands, macro_values)

    if channels != 2 or channel == "output":
        text = _active_conf_8ch(channel, sink_name, target, position,
                                all_filters, band_slots, macro_bands,
                                node_boost_db, smart_volume, channels=channels,
                                owns_link=owns_link)
    else:
        text = _active_conf_2ch(channel, sink_name, target, position,
                                all_filters, band_slots, macro_bands,
                                node_boost_db, smart_volume, owns_link=owns_link)

    _write_conf(output_path, text)
    if writes_live_conf:
        _save_eq_state(channel, bands, basses_db, voix_db, aigus_db,
                       boost_db, smart_volume)
    return text


def _active_conf_8ch(
    channel: str, sink_name: str, target: str, position: str,
    all_filters: list[tuple[str, EqBand]],
    band_slots: list[EqBand],
    macro_bands: list[tuple[str, EqBand]],
    boost_db: float,
    smart_volume: dict | None = None,
    channels: int = 8,
    owns_link: bool = False,
) -> str:
    """Multi-channel config: single filter nodes, PipeWire auto-duplicates per channel."""
    node_lines: list[str] = []
    link_lines: list[str] = []
    names = [n for n, _ in all_filters]
    last_name = names[-1]

    for (name, band), nm in zip(all_filters, names):
        label = _label(band)
        node_lines.append(_node_block(nm, label, band.freq, band.q, band.gain))

    for i in range(len(all_filters) - 1):
        link_lines.append(_link(names[i], names[i + 1]))

    # Boost: always present (Phase 1, issue #100/#88) — bq_highshelf at
    # Gain=0.0 is a true unity passthrough, so adjusting/toggling the boost
    # slider never changes the node count and never needs a filter-chain
    # restart on its own.
    node_lines.append(
        f"                    {{ type = builtin  name = boost  label = bq_highshelf\n"
        f"                      control = {{ Freq = 10.0  Q = 0.7071  Gain = {boost_db} }} }}"
    )
    link_lines.append(_link(last_name, "boost"))
    last_name = "boost"

    if smart_volume and smart_volume.get("enabled"):
        # Correctif 4 (issue #88): guard LADSPA node behind plugin availability
        # check. A missing sc4m_1916.so causes dlopen() SEGV in filter-chain.
        _sc4m_ref = _ladspa_plugin_ref("sc4m_1916.so")
        if not _sc4m_ref:
            _log.warning(
                "LADSPA plugin sc4m_1916 not found — skipping Smart Volume "
                "compressor node, feature degraded; install swh-plugins on the host"
            )
        else:
            mode = smart_volume.get("loudness", "balanced")
            level = smart_volume.get("level", 50)
            preset = _SMART_PRESETS.get(mode, _SMART_PRESETS["balanced"])
            node_lines.append(_sc4m_node("compressor", preset, level, _sc4m_ref))
            link_lines.append(_link_to_ladspa(last_name, "compressor"))

    nodes_text = "\n".join(node_lines)
    links_block = ""
    if link_lines:
        links_text = "\n".join(link_lines)
        links_block = f"""        links = [
{links_text}
        ]"""

    media_class = _media_class_for(channel)
    priority = "1" if channel == "output" else "1000"
    _target_line = (
        f'        node.target         = "{target}"\n'
        f'        target.object       = "{target}"\n'
    ) if target else ''
    # Phase 3 (issue #100/#88): game/media own their EQ→target link exactly
    # like the loopbacks do (issue #100) — node.autoconnect=false so
    # WirePlumber never links or moves it, and state.restore-target=false so
    # a stale restored target can't fight ensure_spatial_eq_links(). The
    # target line above is kept as a documentary/pre-link hint only (mirrors
    # loopback_manager.py's own comment on the same pattern).
    _autoconnect_line = (
        '        node.autoconnect     = false\n'
        '        state.restore-target = false\n'
    ) if owns_link else ''

    # All passive EQ chains (Game, Chat, Media, Aux) need
    # node.pause-on-idle = false so the downstream node stays running across
    # stream gaps; without it, WirePlumber suspends the sink after a few
    # seconds of silence and audio disappears until something else wakes it
    # (issue #223, issue #NNN).  The Output channel is the only exception:
    # it is Audio/Sink (not Internal) and carries a user fallback — applying
    # pause-on-idle there would prevent the headset from powering off.
    _pause_on_idle_line = (
        '        node.pause-on-idle  = false\n'
    ) if channel != "output" else ''

    return f"""\
# Auto-generated by Arctis Sound Manager — DO NOT EDIT
{_conf_version_header()}
# Channel: {channel}  |  Band slots: {len(band_slots)}  |  Macros: {len(macro_bands)}
context.modules = [
  {{ name = libpipewire-module-filter-chain
    flags = [ nofail ]
    args = {{
      node.description = "{_channel_node_description(channel)}"
      filter.graph = {{
        nodes = [
{nodes_text}
        ]
{links_block}
      }}
      capture.props = {{
        node.name         = "{sink_name}"
        media.class       = {media_class}
        priority.session  = {priority}
        audio.channels = {channels}
        audio.position = [ {position} ]
      }}
      playback.props = {{
        node.name           = "effect_output.sonar-{channel}-eq"
{_target_line}{_autoconnect_line}        node.dont-fallback  = true
        node.linger         = true
{_pause_on_idle_line}        audio.channels      = {channels}
        audio.position      = [ {position} ]
      }}
    }}
  }}
]
"""


def _active_conf_2ch(
    channel: str, sink_name: str, target: str, position: str,
    all_filters: list[tuple[str, EqBand]],
    band_slots: list[EqBand],
    macro_bands: list[tuple[str, EqBand]],
    boost_db: float,
    smart_volume: dict | None = None,
    owns_link: bool = False,
) -> str:
    """2ch config: L/R filter pairs with explicit inputs/outputs."""
    node_lines: list[str] = []
    link_lines: list[str] = []

    names_L = [f"{n}_L" for n, _ in all_filters]
    names_R = [f"{n}_R" for n, _ in all_filters]

    for (name, band), nL, nR in zip(all_filters, names_L, names_R):
        label = _label(band)
        node_lines.append(_node_block(nL, label, band.freq, band.q, band.gain))
        node_lines.append(_node_block(nR, label, band.freq, band.q, band.gain))

    for i in range(len(all_filters) - 1):
        link_lines.append(_link(names_L[i], names_L[i + 1]))
        link_lines.append(_link(names_R[i], names_R[i + 1]))

    # Boost: always present (Phase 1, issue #100/#88) — see _active_conf_8ch.
    node_lines.append(
        f"                    {{ type = builtin  name = boost_L  label = bq_highshelf\n"
        f"                      control = {{ Freq = 10.0  Q = 0.7071  Gain = {boost_db} }} }}"
    )
    node_lines.append(
        f"                    {{ type = builtin  name = boost_R  label = bq_highshelf\n"
        f"                      control = {{ Freq = 10.0  Q = 0.7071  Gain = {boost_db} }} }}"
    )
    link_lines.append(_link(names_L[-1], "boost_L"))
    link_lines.append(_link(names_R[-1], "boost_R"))
    last_L, last_R = "boost_L", "boost_R"

    # Correctif 4 (issue #88): track whether LADSPA comp nodes were actually
    # added — affects port name ("Output" vs "Out") used in outputs_text below.
    _smart_vol_ladspa = False
    if smart_volume and smart_volume.get("enabled"):
        # Guard: a missing sc4m_1916.so causes dlopen() SEGV in filter-chain.
        _sc4m_ref = _ladspa_plugin_ref("sc4m_1916.so")
        if not _sc4m_ref:
            _log.warning(
                "LADSPA plugin sc4m_1916 not found — skipping Smart Volume "
                "compressor nodes, feature degraded; install swh-plugins on the host"
            )
        else:
            mode = smart_volume.get("loudness", "balanced")
            level = smart_volume.get("level", 50)
            preset = _SMART_PRESETS.get(mode, _SMART_PRESETS["balanced"])
            node_lines.append(_sc4m_node("comp_L", preset, level, _sc4m_ref))
            node_lines.append(_sc4m_node("comp_R", preset, level, _sc4m_ref))
            link_lines.append(_link_to_ladspa(last_L, "comp_L"))
            link_lines.append(_link_to_ladspa(last_R, "comp_R"))
            last_L, last_R = "comp_L", "comp_R"
            _smart_vol_ladspa = True

    nodes_text   = "\n".join(node_lines)
    links_text   = "\n".join(link_lines)
    inputs_text  = f'"{names_L[0]}:In"  "{names_R[0]}:In"'
    # LADSPA nodes use "Output" port name, builtins use "Out".
    # Use _smart_vol_ladspa (not smart_volume.get("enabled")) so that a missing
    # plugin that was skipped does not produce a broken "Output" port reference.
    out_port = "Output" if _smart_vol_ladspa else "Out"
    outputs_text = f'"{last_L}:{out_port}"  "{last_R}:{out_port}"'
    _target_line = (
        f'        node.target         = "{target}"\n'
        f'        target.object       = "{target}"\n'
    ) if target else ''
    # See _active_conf_8ch's comment on this same pattern (issue #100/#88,
    # extended to chat by issue #242).
    _autoconnect_line = (
        '        node.autoconnect     = false\n'
        '        state.restore-target = false\n'
    ) if owns_link else ''

    # The Output channel is the one users route applications *to* from any
    # mixer, so its sink must be visible to PulseAudio clients; every other
    # channel is fed by ASM's own loopbacks and stays Internal. This matched
    # _active_conf_8ch and _bypass_conf, but was hardcoded to Internal here —
    # so a stereo Output channel with an active EQ vanished from every output
    # picker, and a saved routing pin to it could no longer be reapplied
    # ("Override target 'effect_input.sonar-output-eq' not found").
    media_class = _media_class_for(channel)

    # All passive EQ chains (Game, Chat, Media, Aux) need
    # node.pause-on-idle = false so the downstream node stays running across
    # stream gaps; without it, WirePlumber suspends the sink after a few
    # seconds of silence and audio disappears until something else wakes it
    # (issue #223, issue #NNN).  The Output channel is the only exception:
    # it is Audio/Sink (not Internal) and carries a user fallback — applying
    # pause-on-idle there would prevent the headset from powering off.
    _pause_on_idle_line = (
        '        node.pause-on-idle  = false\n'
    ) if channel != "output" else ''

    return f"""\
# Auto-generated by Arctis Sound Manager — DO NOT EDIT
{_conf_version_header()}
# Channel: {channel}  |  Band slots: {len(band_slots)}  |  Macros: {len(macro_bands)}
context.modules = [
  {{ name = libpipewire-module-filter-chain
    flags = [ nofail ]
    args = {{
      node.description = "{_channel_node_description(channel)}"
      filter.graph = {{
        nodes = [
{nodes_text}
        ]
        links = [
{links_text}
        ]
        inputs  = [ {inputs_text} ]
        outputs = [ {outputs_text} ]
      }}
      capture.props = {{
        node.name         = "{sink_name}"
        media.class       = {media_class}
        priority.session  = 1000
        audio.channels = 2
        audio.position = [ {position} ]
      }}
      playback.props = {{
        node.name           = "effect_output.sonar-{channel}-eq"
{_target_line}{_autoconnect_line}        node.dont-fallback  = true
        node.linger         = true
{_pause_on_idle_line}        audio.channels      = 2
        audio.position      = [ {position} ]
      }}
    }}
  }}
]
"""


# ── Config generator — micro ──────────────────────────────────────────────────


def generate_sonar_micro_conf(
    bands: list[EqBand],
    basses_db: float,
    voix_db: float,
    aigus_db: float,
    output_path: Path | None = None,
    boost_db: float = 0.0,
    noise_canceling: dict | None = None,
    noise_reduction: dict | None = None,
) -> str:
    """
    Build and optionally write a filter-chain .conf for the microphone EQ.

    Creates a virtual Audio/Source node backed by the physical mic input.
    Pattern: capture side is passive (faces hardware), playback side has
    media.class = Audio/Source (faces applications).

    Issue #127: the capture side runs with ``node.autoconnect = false`` and
    ``state.restore-target = false`` — the same "ASM owns this link" pattern
    already applied to the loopback/EQ output links (issue #100), but on the
    *input* side this time. Without it, every filter-chain restart triggered
    by a micro EQ edit recreates ``effect_input.sonar-micro-eq`` and
    WirePlumber does not reliably honor ``target.object``: it can link the
    capture to whatever it considers the current default/restored source
    (another connected mic) instead of the Arctis. ``target.object`` is kept
    as a documentary hint only; :func:`ensure_micro_capture_link` is what
    actually (re)establishes and enforces the link.
    """
    # Only a conf written to the real path represents the live mic EQ;
    # callers passing an explicit output_path are diffing or testing, and
    # must not overwrite the state snapshot (CHA-7, micro).
    writes_live_conf = output_path is None
    if output_path is None:
        output_path = _CONF_DIR / "sonar-micro-eq.conf"

    # Same "this process cannot see the device" fallback the chat channel
    # needs — see _target_already_written. Harmless here where it is missed
    # (the capture side runs autoconnect=false and ensure_micro_capture_link
    # owns the link, issue #127), but there is no reason to throw the hint
    # away every time the GUI rewrites this conf.
    capture_target = _get_physical_in() if _device_attached() else ""
    if not capture_target:
        capture_target = _target_already_written(output_path)
    if not capture_target:
        _log.info(
            "micro EQ config: no device and no target on disk, writing with "
            "empty target — the capture link is established on device arrival."
        )

    boost_db = max(-12.0, min(12.0, boost_db))

    active_bands = [b for b in bands if _is_active(b)]
    macro_values = {"basses": basses_db, "voix": voix_db, "aigus": aigus_db}

    nc = noise_canceling or {}
    nr = noise_reduction or {}
    bg = nr.get("bgReduction", {})
    impact = nr.get("impactReduction", {})
    ng = nr.get("noiseGate", {})
    comp = nr.get("compressor", {})
    has_processing = (nc.get("enabled", False)
                      or bg.get("enabled", False)
                      or impact.get("enabled", False)
                      or ng.get("enabled", False)
                      or comp.get("enabled", False))

    # Phase 1 (issue #100/#88): once the mic channel is not fully flat, the 3
    # macro nodes are ALWAYS emitted (Gain=0.0 is a true bq_peaking unity
    # passthrough) instead of only when non-zero — see generate_sonar_eq_conf
    # for the full rationale. This also removes the need for the old 0 dB
    # "pass" placeholder node: the macros already guarantee all_filters is
    # non-empty whenever has_processing alone makes the channel non-flat.
    is_flat = (
        not active_bands
        and all(abs(v) < 0.01 for v in macro_values.values())
        and abs(boost_db) < 0.01
        and not has_processing
    )
    macro_bands: list[tuple[str, EqBand]] = []
    if not is_flat:
        for macro, db in macro_values.items():
            p = _MACRO_PARAMS[macro]
            macro_bands.append((macro, EqBand(
                freq=p["freq"], gain=db, q=p["q"], type="peakingEQ", enabled=True,
            )))

    band_slots = [] if is_flat else _band_slot_rack(active_bands)

    all_filters = (
        [(f"bq{i}", b) for i, b in enumerate(band_slots)]
        + [(f"macro_{name}", b) for name, b in macro_bands]
    )

    if is_flat:
        text = _bypass_micro_conf()
        _write_conf(output_path, text)
        if writes_live_conf:
            _save_micro_state(bands, basses_db, voix_db, aigus_db, boost_db, nc, nr)
        return text

    node_lines: list[str] = []
    link_lines: list[str] = []

    # all_filters is guaranteed non-empty here: is_flat is False, and it is
    # only False when active_bands is non-empty or the macros were forced in.
    names = [n for n, _ in all_filters]

    for (name, band), nm in zip(all_filters, names):
        label = _label(band)
        node_lines.append(_node_block(nm, label, band.freq, band.q, band.gain))

    for i in range(len(all_filters) - 1):
        link_lines.append(_link(names[i], names[i + 1]))

    # Boost: always present (Phase 1) — see generate_sonar_eq_conf.
    node_lines.append(
        f"                    {{ type = builtin  name = boost  label = bq_highshelf\n"
        f"                      control = {{ Freq = 10.0  Q = 0.7071  Gain = {boost_db} }} }}"
    )
    link_lines.append(_link(names[-1], "boost"))
    last_node = "boost"

    # Track whether last_node is LADSPA (uses Input/Output ports) or builtin (In/Out)
    last_is_ladspa = False

    def _smart_link(new_name: str, new_is_ladspa: bool) -> str:
        """Pick the right link helper based on source/dest node types.

        Reads ``last_node`` / ``last_is_ladspa`` from the enclosing scope; it
        never rebinds them, so no ``nonlocal`` declaration is needed. Consults
        ``_LADSPA_AUDIO_PORTS`` for either side so a plugin with non-generic
        port names (DeepFilterNet) still gets a valid link — see its comment.
        """
        out_port = _LADSPA_AUDIO_PORTS.get(last_node, (None, "Output"))[1] if last_is_ladspa else "Out"
        in_port = _LADSPA_AUDIO_PORTS.get(new_name, ("Input", None))[0] if new_is_ladspa else "In"
        return f'                    {{ output = "{last_node}:{out_port}"  input = "{new_name}:{in_port}" }}'

    # ── Background noise reduction (high-pass: cuts low-frequency rumble) ──
    if bg.get("enabled", False):
        # value 0→1 maps cutoff 30→350 Hz
        bg_val = max(0.0, min(1.0, bg.get("value", 0.0)))
        hp_freq = 30.0 + bg_val * 320.0
        node_lines.append(
            f"                    {{ type = builtin  name = nr_bg  label = bq_highpass\n"
            f"                      control = {{ Freq = {hp_freq:.1f}  Q = 0.7071  Gain = 0.0 }} }}"
        )
        link_lines.append(_smart_link("nr_bg", False))
        last_node = "nr_bg"
        last_is_ladspa = False

    # ── Impact noise reduction (high-shelf cut: softens transients) ──
    if impact.get("enabled", False):
        # value 0→1 maps gain 0→-12 dB at 4 kHz
        impact_val = max(0.0, min(1.0, impact.get("value", 0.0)))
        impact_gain = -impact_val * 12.0
        if abs(impact_gain) >= 0.01:
            node_lines.append(
                f"                    {{ type = builtin  name = nr_impact  label = bq_highshelf\n"
                f"                      control = {{ Freq = 4000.0  Q = 0.7071  Gain = {impact_gain:.1f} }} }}"
            )
            link_lines.append(_smart_link("nr_impact", False))
            last_node = "nr_impact"
            last_is_ladspa = False

    # ── Noise gate (LADSPA swh-plugins gate_1410) ──
    # Correctif 4 (issue #88): guard LADSPA node. A missing gate_1410.so causes
    # dlopen() SEGV in filter-chain; omit node gracefully if plugin not found.
    if ng.get("enabled", False):
        _gate_ref = _ladspa_plugin_ref("gate_1410.so")
        if not _gate_ref:
            _log.warning(
                "LADSPA plugin gate_1410 not found — skipping noise gate node, "
                "feature degraded; install swh-plugins on the host"
            )
        else:
            threshold = max(-60.0, min(-10.0, ng.get("value", -40.0)))
            node_lines.append(
                f"                    {{ type = ladspa  name = ngate  plugin = {_gate_ref}  label = gate\n"
                f"                      control = {{ \"Threshold (dB)\" = {threshold:.1f}"
                f"  \"Attack (ms)\" = 5.0  \"Hold (ms)\" = 50.0  \"Decay (ms)\" = 100.0"
                f"  \"Range (dB)\" = -90.0"
                f"  \"Output select (-1 = key listen, 0 = gate, 1 = bypass)\" = 0"
                f" }} }}"
            )
            link_lines.append(_smart_link("ngate", True))
            last_node = "ngate"
            last_is_ladspa = True

    # ── Noise cancellation — RNNoise or DeepFilterNet (user-selectable) ──
    # Correctif 4 (issue #88): guard the LADSPA node. A missing .so causes
    # dlopen() SEGV in filter-chain, so omit the node gracefully when absent.
    if nc.get("enabled", False):
        engine = nc.get("engine", "rnnoise")
        if engine == "deepfilternet":
            _dfn_ref = _deepfilter_plugin_ref()
            if not _dfn_ref:
                _log.warning(
                    "DeepFilterNet LADSPA plugin not found — skipping noise "
                    "cancellation node; install it or switch back to RNNoise "
                    "(the GUI can download the prebuilt plugin on opt-in)"
                )
            else:
                # nc.value 0..1 → DeepFilter "Attenuation Limit (dB)" 0..100
                # (higher = stronger suppression). Its other controls keep their
                # descriptor defaults, and the model is baked into the .so, so
                # there is no separate file to manage.
                atten_limit = max(0.0, min(100.0, nc.get("value", 0.9) * 100.0))
                node_lines.append(
                    f"                    {{ type = ladspa  name = dfn\n"
                    f"                      plugin = {_dfn_ref}  label = deep_filter_mono\n"
                    f"                      control = {{ \"Attenuation Limit (dB)\" = {atten_limit:.1f} }} }}"
                )
                link_lines.append(_smart_link("dfn", True))
                last_node = "dfn"
                last_is_ladspa = True
        else:
            _rnnoise_ref = _ladspa_plugin_ref("librnnoise_ladspa.so")
            if not _rnnoise_ref:
                _log.warning(
                    "LADSPA plugin librnnoise_ladspa not found — skipping noise "
                    "cancellation node, feature degraded; install "
                    "noise-suppression-for-voice on the host"
                )
            else:
                vad_threshold = max(0.0, min(100.0, nc.get("value", 0.5) * 100))
                node_lines.append(
                    f"                    {{ type = ladspa  name = rnnoise\n"
                    f"                      plugin = {_rnnoise_ref}  label = noise_suppressor_mono\n"
                    f"                      control = {{ \"VAD Threshold (%)\" = {vad_threshold:.1f} }} }}"
                )
                link_lines.append(_smart_link("rnnoise", True))
                last_node = "rnnoise"
                last_is_ladspa = True

    # ── Compressor / volume stabilizer (LADSPA sc4m_1916) ──
    # Correctif 4 (issue #88): guard LADSPA node. A missing sc4m_1916.so causes
    # dlopen() SEGV in filter-chain; omit node gracefully if plugin not found.
    if comp.get("enabled", False):
        _comp_ref = _ladspa_plugin_ref("sc4m_1916.so")
        if not _comp_ref:
            _log.warning(
                "LADSPA plugin sc4m_1916 not found — skipping micro compressor "
                "node, feature degraded; install swh-plugins on the host"
            )
        else:
            # value 0→1 maps compression intensity
            comp_val = max(0.0, min(1.0, comp.get("value", 0.0)))
            comp_threshold = -10.0 - comp_val * 20.0   # -10 → -30 dB
            comp_ratio = 2.0 + comp_val * 6.0           # 2:1 → 8:1
            comp_makeup = comp_val * 10.0                # 0 → 10 dB
            node_lines.append(
                f"                    {{ type = ladspa  name = comp  plugin = {_comp_ref}  label = sc4m\n"
                f"                      control = {{ \"RMS/peak\" = 0.5"
                f"  \"Attack time (ms)\" = 10.0  \"Release time (ms)\" = 150.0"
                f"  \"Threshold level (dB)\" = {comp_threshold:.1f}"
                f"  \"Ratio (1:n)\" = {comp_ratio:.1f}"
                f"  \"Knee radius (dB)\" = 6.0"
                f"  \"Makeup gain (dB)\" = {comp_makeup:.1f}"
                f" }} }}"
            )
            link_lines.append(_smart_link("comp", True))
            last_node = "comp"
            last_is_ladspa = True

    nodes_text  = "\n".join(node_lines)
    links_text  = "\n".join(link_lines)

    # LADSPA nodes use port name "Output" (DeepFilterNet: "Audio Out"), builtin
    # nodes use "Out" — see _LADSPA_AUDIO_PORTS.
    last_out_port = _LADSPA_AUDIO_PORTS.get(last_node, (None, "Output"))[1] if last_is_ladspa else "Out"

    text = f"""\
# Auto-generated by Arctis Sound Manager — DO NOT EDIT
{_conf_version_header()}
# Channel: micro  |  Band slots: {len(band_slots)}  |  Macros: {len(macro_bands)}
context.modules = [
  {{ name = libpipewire-module-filter-chain
    flags = [ nofail ]
    args = {{
      node.description = "Sonar Micro EQ"
      filter.graph = {{
        nodes = [
{nodes_text}
        ]
        links = [
{links_text}
        ]
        inputs  = [ "{names[0]}:In" ]
        outputs = [ "{last_node}:{last_out_port}" ]
      }}
      capture.props = {{
        node.name      = "effect_input.sonar-micro-eq"
        node.passive   = true
        node.autoconnect     = false
        state.restore-target = false
        target.object  = "{capture_target}"
        audio.rate     = 48000
        audio.channels = 1
        audio.position = [ MONO ]
      }}
      playback.props = {{
        node.name             = "effect_output.sonar-micro-eq"
        media.class           = Audio/Source
        audio.rate            = 48000
        audio.channels        = 1
        audio.position        = [ MONO ]
        node.latency          = 1024/48000
        node.lock-quantum     = true
        priority.session      = 1010
      }}
    }}
  }}
]
"""
    _write_conf(output_path, text)
    if writes_live_conf:
        _save_micro_state(bands, basses_db, voix_db, aigus_db, boost_db, nc, nr)
    return text


# ── Bypass / passthrough ──────────────────────────────────────────────────────


def _bypass_micro_conf() -> str:
    return f"""\
# Auto-generated by Arctis Sound Manager — micro passthrough (all gains = 0)
{_conf_version_header()}
context.modules = [
  {{ name = libpipewire-module-filter-chain
    flags = [ nofail ]
    args = {{
      node.description = "Sonar Micro EQ (bypass)"
      filter.graph = {{
        nodes = [
                    {{ type = builtin  name = copy  label = copy }}
        ]
        inputs  = [ "copy:In" ]
        outputs = [ "copy:Out" ]
      }}
      capture.props = {{
        node.name      = "effect_input.sonar-micro-eq"
        node.passive   = true
        node.autoconnect     = false
        state.restore-target = false
        target.object  = "{_get_physical_in()}"
        audio.rate     = 48000
        audio.channels = 1
        audio.position = [ MONO ]
      }}
      playback.props = {{
        node.name             = "effect_output.sonar-micro-eq"
        media.class           = Audio/Source
        audio.rate            = 48000
        audio.channels        = 1
        audio.position        = [ MONO ]
        node.latency          = 1024/48000
        node.lock-quantum     = true
        priority.session      = 1010
      }}
    }}
  }}
]
"""


# ── Virtual sinks generation ─────────────────────────────────────────────────

_SINKS_CONF_DIR = Path.home() / ".config" / "pipewire" / "pipewire.conf.d"


def generate_virtual_sinks_conf(sonar: bool) -> str:
    """DEPRECATED: loopbacks are now managed dynamically by the daemon.

    This function no longer generates a static PipeWire config.  Instead it
    removes the legacy ``10-arctis-virtual-sinks.conf`` file if it still exists
    (one-shot migration: the next PipeWire restart will unload the old static
    modules, and the daemon creates dynamic loopbacks via ``LoopbackManager``).

    The signature ``(sonar: bool) -> str`` is kept unchanged to avoid breaking
    existing callers (equalizer_page, sonar_toggle_widget, sonar_page,
    profile_manager) — they will all become no-ops transparently.

    Returns an empty string (no config text produced).
    """
    _log.warning(
        "generate_virtual_sinks_conf() is deprecated: loopbacks are now "
        "managed dynamically by the daemon.  Removing static file if present."
    )
    static_path = _SINKS_CONF_DIR / "10-arctis-virtual-sinks.conf"
    if static_path.exists():
        try:
            static_path.unlink()
            _log.info("Removed legacy static loopback config: %s", static_path)
        except OSError as exc:
            _log.warning("Could not remove legacy static loopback config %s: %s", static_path, exc)
    return ""


# ── File I/O ──────────────────────────────────────────────────────────────────

def _write_conf(path: Path, text: str) -> None:
    """Write *text* to *path* atomically (CHA-7).

    A bare ``write_text()`` here used to leave a truncated conf on disk if
    the process died mid-write — the reproduction was a filter-chain
    restart landing between the truncation and the next write, at which
    point PipeWire loaded a fragment instead of the full chain. Serializes
    to a sibling tempfile, fsyncs, then renames over the target — the same
    tmp+fsync+rename pattern already used by
    ``GeneralSettings.write_to_file`` (settings.py) and
    ``stream_guard.save_config``, kept local to this module rather than
    factored into a shared helper (settings.py's own atomic-write work is
    happening in parallel).

    ``/dev/null`` is special-cased: callers (mainly tests) pass it as a
    throwaway ``output_path`` to get the generated text back without
    touching disk. There is nothing to make atomic there, and a sibling
    tempfile under ``/dev`` would need root — so just write straight
    through, exactly like the pre-CHA-7 behaviour.
    """
    if str(path) == os.devnull:
        path.write_text(text)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        tmp.replace(path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


# ── Lossless EQ-conf rebuild (CHA-7) ──────────────────────────────────────────
#
# ensure_sonar_eq_configs()/check_and_fix_stale_configs() used to have exactly
# one regeneration primitive for a missing/corrupt/stale sonar-<channel>-eq.conf:
# _bypass_conf(), a flat passthrough. That is correct the first time a channel
# is ever configured (nothing to lose), but every trigger below it — a missing
# file, a truncated one, a wrong channel count, a wrong target — fires on the
# exact same path even when the conf on disk carried a real, user-tuned EQ
# curve, silently discarding every band, macro and boost node.
#
# gui/sonar_page.py's _ApplyWorker now leaves a JSON snapshot of the EQ state
# that actually produced a channel's conf (_save_eq_state) every time Apply
# reaches the filter-chain. _load_eq_state() below reads it back so a repair
# can rebuild the real conf through generate_sonar_eq_conf() instead of
# flattening it — a bypass is now the fallback for "nothing was ever applied
# yet", not the only option.


def _save_eq_state(channel: str, bands: list[EqBand],
                   basses_db: float, voix_db: float, aigus_db: float,
                   boost_db: float, smart_volume: dict | None) -> None:
    """Snapshot the EQ state that just produced *channel*'s conf.

    Written here, from the one function every conf producer goes through,
    rather than from the GUI's Apply worker: an install that upgrades and
    never reopens the Sonar page would otherwise have no snapshot at all,
    and the first repair would still flatten its EQ (CHA-7). The daemon
    regenerates confs on its own, so the snapshot exists from the first
    watchdog tick onwards.

    Atomic (tmp+fsync+rename), for the same reason the conf write is: a
    truncated snapshot is a snapshot that fails to load, and a snapshot that
    fails to load is a bypass. Never raises — losing the snapshot must not
    take the conf write down with it.
    """
    path = _eq_state_path(channel)
    data = {
        "bands": [
            {"freq": b.freq, "gain": b.gain, "q": b.q,
             "type": b.type, "enabled": b.enabled}
            for b in bands
        ],
        "basses_db": basses_db,
        "voix_db": voix_db,
        "aigus_db": aigus_db,
        "boost_db": boost_db,
        "smart_volume": smart_volume,
    }
    tmp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(path)
    except OSError as e:
        _log.warning("Could not save EQ state for channel=%s: %s", channel, e)
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _regenerate_eq_conf(
    channel: str, conf_path: Path, sink_name: str, target: str,
    channels: int, position: str, owns_link: bool, log, reason: str,
) -> None:
    """Repair *conf_path*, preferring a lossless rebuild over a bypass (CHA-7).

    Always backs up whatever is currently on disk first (even if it is the
    very truncation/corruption that triggered the repair — still worth
    keeping). Then tries the last-applied EQ state saved by the GUI; only
    when that is unavailable does it fall back to the flat bypass this
    function replaces, and the log line says so explicitly — "regenerating"
    alone used to give no indication the EQ was actually being discarded.
    """
    # Read the old conf BEFORE anything overwrites it: with no saved state it
    # is the only record of the user's curve (an outdated conf with no
    # sonar_eq_state_<channel>.json used to be kept as-is, or flattened).
    try:
        old_content = conf_path.read_text()
    except OSError:
        old_content = ""

    backup = _backup_conf(conf_path)
    if backup is not None:
        log.info("%s backed up to %s before regenerating (%s)",
                  conf_path.name, backup.name, reason)

    state = _load_eq_state(channel)
    recovered = False
    if state is None and old_content:
        state = _recover_eq_state_from_conf(old_content)
        recovered = state is not None
    if state is not None:
        if recovered:
            log.warning(
                "%s: no saved EQ state — recovering the curve from the conf "
                "itself (%d bands, macros basses=%+.1f voix=%+.1f aigus=%+.1f)",
                conf_path.name, len(state["bands"]), state["basses_db"],
                state["voix_db"], state["aigus_db"],
            )
        generate_sonar_eq_conf(
            channel, state["bands"],
            state["basses_db"], state["voix_db"], state["aigus_db"],
            output_path=conf_path,
            boost_db=state["boost_db"],
            smart_volume=state["smart_volume"],
            target_override=target,
            collapse_neutral=True,
        )
        if recovered:
            # Persist the recovered curve so later repairs have it too.
            _save_eq_state(channel, state["bands"], state["basses_db"],
                           state["voix_db"], state["aigus_db"],
                           state["boost_db"], state["smart_volume"])
        log.warning(
            "%s regenerated (%s) — rebuilt from the last saved EQ state, "
            "bands/macros/boost preserved",
            conf_path.name, reason,
        )
    else:
        _write_conf(
            conf_path,
            _bypass_conf(sink_name, target, channels, position,
                         channel=channel, owns_link=owns_link),
        )
        log.warning(
            "%s regenerated (%s) as a flat bypass — no saved EQ state was "
            "found, so any bands/macros/boost on this channel were reset "
            "to flat",
            conf_path.name, reason,
        )
        # See the matching guard in generate_sonar_eq_conf() (issue #246):
        # an empty target means resolution failed this attempt, not that the
        # channel has genuinely no external sink configured — only sync on
        # success, so a mismatch keeps being retried until it actually is.
        if channel == "output" and target:
            _sync_output_setting_snapshot()


# ── Lossless micro-conf rebuild (CHA-7, the debt left for the mic channel) ────
#
# The four EQ channels above got a lossless rebuild; the mic channel kept
# calling _bypass_micro_conf() on every repair trigger — a missing file, the
# old Audio/Source/Virtual media.class, `label = gain` — discarding the
# user's bands, macros, boost AND their noise-cancelling / noise-reduction
# settings (background rumble cut, impact softening, gate, compressor),
# which have no equivalent in the EQ-channel state at all.
#
# generate_sonar_micro_conf() now snapshots the state that actually produced
# its conf (_save_micro_state), the same way generate_sonar_eq_conf() does
# for _save_eq_state — written from the one function every producer goes
# through (the GUI's _ApplyWorker AND _ApplyAllWorker both funnel through
# it), not from the GUI layer itself, so an install that upgrades and never
# reopens the Sonar page's Micro tab still gets a snapshot from the first
# time anything regenerates this conf onwards.


def _save_micro_state(bands: list[EqBand],
                      basses_db: float, voix_db: float, aigus_db: float,
                      boost_db: float,
                      noise_canceling: dict, noise_reduction: dict) -> None:
    """Snapshot the state that just produced the micro conf (CHA-7, micro).

    *noise_canceling* and *noise_reduction* are stored verbatim as the two
    dicts generate_sonar_micro_conf() itself already reads defensively
    (``.get(key, default)`` throughout, for both the sub-dict and its
    fields) — no separate schema is invented for them; a rebuild replays
    exactly what was last applied.

    Atomic (tmp+fsync+rename), for the same reason the conf write is: a
    truncated snapshot is a snapshot that fails to load, and a snapshot
    that fails to load is a bypass. Never raises.
    """
    path = _micro_state_path()
    data = {
        "bands": [
            {"freq": b.freq, "gain": b.gain, "q": b.q,
             "type": b.type, "enabled": b.enabled}
            for b in bands
        ],
        "basses_db": basses_db,
        "voix_db": voix_db,
        "aigus_db": aigus_db,
        "boost_db": boost_db,
        "noise_canceling": noise_canceling or {},
        "noise_reduction": noise_reduction or {},
    }
    tmp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(path)
    except OSError as e:
        _log.warning("Could not save micro EQ state: %s", e)
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _regenerate_micro_conf(conf_path: Path, log, reason: str) -> None:
    """Repair *conf_path*, preferring a lossless rebuild over a bypass
    (CHA-7, micro).

    Mirrors _regenerate_eq_conf for the micro channel: always backs up
    whatever is on disk first, then tries the last-applied micro state
    (bands, macros, boost, noise cancelling and the four noise-reduction
    sub-processors); only when no such snapshot exists does it fall back to
    the flat bypass this function replaces.
    """
    backup = _backup_conf(conf_path)
    if backup is not None:
        log.info("%s backed up to %s before regenerating (%s)",
                  conf_path.name, backup.name, reason)

    state = _load_micro_state()
    if state is not None:
        generate_sonar_micro_conf(
            state["bands"], state["basses_db"], state["voix_db"], state["aigus_db"],
            output_path=conf_path,
            boost_db=state["boost_db"],
            noise_canceling=state["noise_canceling"],
            noise_reduction=state["noise_reduction"],
        )
        log.warning(
            "%s regenerated (%s) — rebuilt from the last saved micro state, "
            "bands/macros/boost/noise-reduction preserved",
            conf_path.name, reason,
        )
    else:
        _write_conf(conf_path, _bypass_micro_conf())
        log.warning(
            "%s regenerated (%s) as a flat bypass — no saved micro state "
            "was found, so any bands/macros/boost/noise-reduction on this "
            "channel were reset to flat",
            conf_path.name, reason,
        )


def _ensure_media_pause_on_idle(path: Path) -> bool:
    """Add ``node.pause-on-idle = false`` to passive channel confs (issue #223).

    Every passive EQ and HeSuVi chain (Game, Chat, Media, Aux) needs this
    property; without it, WirePlumber suspends the chain after a few seconds
    of silence and audio disappears until something else wakes it.

    Returns True if the file was changed.

    This repair is in-place because:
    - HeSuVi confs are rebuilt losslessly from JSON on version bump,
      so they don't need this repair.
    - EQ confs (sonar-*-eq.conf) are NOT regenerated by a version bump alone
      — they only regenerate on user EQ edit.  So existing installs need this
      in-place fix to carry the fix forward without flattening EQ.
    """
    # Applies to all passive EQ + HeSuVi channel confs (not output, which
    # is Audio/Sink with a user fallback and must be allowed to suspend).
    pause_idle_confs = {
        "sonar-game-eq.conf",
        "sonar-media-eq.conf",
        "sonar-chat-eq.conf",
        "sink-virtual-surround-7.1-hesuvi.conf",
        "sink-virtual-surround-7.1-hesuvi-media.conf",
    }
    if path.name not in pause_idle_confs:
        return False

    try:
        content = path.read_text()
    except OSError:
        return False

    match = _PLAYBACK_BLOCK_RE.search(content)
    if match is None:
        return False
    if "node.pause-on-idle" in match.group(1):
        return False  # already has it

    # Work entirely within the matched playback.props block so the insertion
    # lands in the right place even if capture.props also grows a node.passive
    block = match.group(1)

    # Find node.passive inside the block (it always follows node.linger)
    passive = re.search(r"^(\s*)node\.passive(\s*)=", block, re.MULTILINE)
    if passive is None:
        return False  # should not happen if passive is present
    indent, spacing = passive.group(1), passive.group(2)

    # Align the "=" on the same column as node.passive, measured within the
    # line itself (not absolute file coordinates). The string
    # "node.pause-on-idle" is 6 chars longer than "node.passive"; if the
    # column is too narrow we fall back to a single space.
    eq_col = passive.end(2) - passive.start(1)  # column of "=" within the line
    key = "node.pause-on-idle"
    if len(indent) + len(key) > eq_col:
        line = f"{indent}{key} = false"
    else:
        pad = eq_col - len(indent) - len(key)
        line = f"{indent}{key}{' ' * pad}= false"

    # Insert right after the node.passive line within the block, then translate
    # to file coordinates using match.start(1).
    eol = block.find("\n", passive.start())
    if eol == -1:
        return False
    file_offset = match.start(1) + eol + 1
    _write_conf(path, content[:file_offset] + line + "\n" + content[file_offset:])
    return True


# ── Live-apply diff (Phase 2, issue #100/#88) ────────────────────────────────
#
# _node_block() always emits a builtin bq_* node as exactly two lines:
#   { type = builtin  name = <name>  label = <label>
#     control = { Freq = <f>  Q = <q>  Gain = <g> } }
# This format is fully under our control, so a plain line-by-line diff of two
# generated conf texts can reliably tell "only Freq/Q/Gain literals changed"
# (safe to live-apply via pw-cli set-param) apart from any other difference —
# a node added/removed/reordered/retyped, a LADSPA node's params changed, a
# target/channel-count/link change, … — all of which require a full restart.


def _purge_duplicate_pipewire_confs(bad_dir: Path, log) -> list[str]:
    """Remove filter configs from ``pipewire.conf.d/`` that duplicate ours.

    Both directories are read, by different processes: ``filter-chain.conf.d/``
    by ``filter-chain.service``, ``pipewire.conf.d/`` by the pipewire daemon
    itself. The same filter declared in both loads twice, and two nodes then
    answer to one ``node.name`` — at which point every route ASM sets by name
    (``target.object = effect_input.sonar-media-eq``) is ambiguous. The loopback
    that cannot resolve it links to nothing and, with
    ``node.dont-fallback = true``, nothing falls back either: the channel's
    meters move while the headset stays silent.

    That was issue #14 (a static HeSuVi conf left in ``pipewire.conf.d/`` by an
    old install.sh) and it came back as #205 with the whole EQ chain doubled.
    The reason it came back is that the repair was a hand-written list of four
    filenames: ``sonar-output-eq.conf`` and the ``-media`` HeSuVi variant were
    added to the generator later and nobody added them here. So this derives the
    set instead of listing it, and stays correct for filters not written yet.

    Two ways a file earns removal:

    - **A name we generate.** Same filename in ``filter-chain.conf.d/`` means a
      copy of ours, wherever it came from. This is what catches #14: the static
      HeSuVi template carries no ASM header at all (it opens with "# Convolver
      sink"), so a marker check alone would walk straight past the original bug.
    - **Our marker.** ``# Auto-generated by Arctis Sound Manager`` identifies a
      leftover of ours even with no counterpart left to compare against.

    Anything else is left alone and only reported. A conf in there that is not
    ours is the user's, and a duplicate node is not a good enough reason to
    delete someone's file — #205's reporter had a spatializer of his own in that
    directory and was surprised to learn it was not part of ASM.

    Returns the filenames removed, so the caller can restart PipeWire: the
    daemon has already loaded these modules and only a restart unloads them.
    """
    if not bad_dir.is_dir():
        return []

    ours = {p.name for p in _CONF_DIR.glob("*.conf")} if _CONF_DIR.is_dir() else set()
    removed: list[str] = []

    for path in sorted(bad_dir.glob("*.conf")):
        try:
            head = path.read_text(errors="replace")[:512]
        except OSError:
            continue

        if path.name in ours:
            why = "duplicates filter-chain.conf.d/" + path.name
        elif "Auto-generated by Arctis Sound Manager" in head or _CONF_VERSION_RE.search(head):
            why = "ASM-generated leftover"
        else:
            if "libpipewire-module-filter-chain" in head:
                log.warning(
                    "%s loads a filter-chain in the pipewire daemon. It is not "
                    "ours, so it is left as is — but if it declares a node.name "
                    "ASM also uses, that name is ambiguous and the channel "
                    "through it will be silent.", path,
                )
            continue

        try:
            path.unlink()
        except OSError as exc:
            log.warning("Could not remove %s: %s", path, exc)
            continue
        log.warning("Removed duplicate config from pipewire.conf.d: %s (%s)", path, why)
        removed.append(path.name)

    return removed


def check_and_fix_stale_configs() -> tuple[bool, bool]:
    """Detect and fix stale Sonar configs.

    Checks for:
    1. Any filter conf in ``pipewire.conf.d/`` duplicating one of ours (see
       :func:`_purge_duplicate_pipewire_confs`): the daemon loads that directory
       on top of what filter-chain.service loads, two nodes answer to one name,
       and the channel routed by that name goes silent (#14, then #205).
    2. Configs using the broken ``label = gain`` builtin (PipeWire 1.6.x).
    3. (folded into 1 — it used to be a separate hand-listed set of filenames,
       which is exactly how ``sonar-output-eq.conf`` and the ``-media`` HeSuVi
       variant were missed until #205.)
    4. 2ch game EQ when spatial audio is ON (must be 8ch for HeSuVi).
    5. Virtual sink targets out of sync with current EQ mode.
    6. HeSuVi config with stale ``node.target`` (wrong physical output).
    7. Micro config with empty ``target.object`` written before device attach —
       PipeWire would otherwise bind to the first available source (e.g. a game
       controller mic) instead of the Arctis headset.
    8. HeSuVi config whose ``# ASM-CONF-VERSION`` marker is missing or older
       than ``_CONF_VERSION`` (see :func:`_conf_is_outdated`) — i.e. the file
       predates a change to the *shape* of what this module generates. This is
       what makes a fix like v1.2.5's HeSuVi output limiter actually reach
       users who already had a ``sink-virtual-surround-7.1-hesuvi.conf`` on
       disk from an older release: without it, none of checks 1-7 above ever
       matched that file and it was silently never regenerated across the
       upgrade. Deliberately limited to the HeSuVi conf — see the "Scope" note
       on ``_CONF_VERSION`` for why the EQ/micro confs are excluded.
    9. Micro config missing entirely. ``ensure_sonar_eq_configs()`` guarantees
       game/media/chat/output but not micro, and no package or install script
       ships it, so on an install where the user never pressed "Apply" in the
       micro EQ tab ``effect_output.sonar-micro-eq`` simply never existed —
       yet the daemon makes it the default source at startup. This is the
       only guarantor that file has, and it runs whatever ``.eq_mode`` says.
       Repaired via :func:`_regenerate_micro_conf`, which — like
       :func:`_regenerate_eq_conf` for the other four channels (CHA-7) —
       prefers rebuilding from the last saved micro state (bands, macros,
       boost, noise cancelling and the four noise-reduction sub-processors)
       and only falls back to a flat bypass when nothing was ever saved.
    Check 10 (issue #180: repairing confs missing ``node.passive``) was
    removed — node.passive is no longer written anywhere. See memory
    project_asm_passive_suspend_saga for why: it made every channel's audio
    depend on another channel actively playing to keep the shared downstream
    chain awake, which was the root cause behind #223 and a major
    contributor to #230. #180 (headset auto-off while ASM runs) is reopened
    as the accepted trade-off.

    Returns ``(fixed, needs_pipewire_restart)``.  *fixed* is True if any config
    was regenerated or cleaned.  *needs_pipewire_restart* is True when anything
    was removed from ``pipewire.conf.d/``; the caller must restart the main
    PipeWire process, because the daemon loaded those modules at startup and
    deleting the file does not unload the duplicate node it created.
    """
    import logging
    log = logging.getLogger(__name__)

    # Correctif 2 (issue #88): safe mode is active — the ASM configs were
    # intentionally moved aside to break a filter-chain SEGV crash-loop.
    # Regenerating them now would re-arm the crash.  Skip all repairs until the
    # user explicitly resets safe mode via reset_filter_chain_safe_mode().
    if _filter_chain_safe_mode or _SAFE_MODE_MARKER.exists():
        log.info(
            "check_and_fix_stale_configs: safe mode active — skipping config "
            "regeneration (filter_chain_safe_mode marker present)"
        )
        return False, False

    fixed = False
    needs_pw_restart = False
    bad_dir = _CONF_DIR.parent / "pipewire.conf.d"

    # ── Migration: remove static HeSuVi from pipewire.conf.d ─────────────────
    # Old install.sh put sink-virtual-surround-7.1-hesuvi.conf in pipewire.conf.d
    # so main PipeWire loads it.  The daemon also generates a dynamic version in
    # filter-chain.conf.d, creating TWO nodes with the same name.  WirePlumber
    # can then route sonar-game-eq to the wrong one → silent Game channel.
    # Fix: remove the static copy so only the filter-chain version exists.
    purged = _purge_duplicate_pipewire_confs(bad_dir, log)
    if purged:
        fixed = True
        # Every removal needs the restart, not just HeSuVi's: the daemon loaded
        # each of these modules at startup and the duplicate node stays in the
        # graph until it is restarted. Deleting the file alone changed nothing
        # until the next reboot.
        needs_pw_restart = True
        # HeSuVi is the one whose dynamic counterpart may not exist yet — the
        # static copy was all some installs ever had. Write it before the
        # restart so the chain comes back without a gap.
        if "sink-virtual-surround-7.1-hesuvi.conf" in purged:
            if not (_CONF_DIR / "sink-virtual-surround-7.1-hesuvi.conf").exists():
                generate_hesuvi_conf()
                generate_hesuvi_conf(channel="media")

    for name in ("sonar-game-eq.conf", "sonar-media-eq.conf", "sonar-chat-eq.conf"):
        # Fix broken 'label = gain' or wrong channel count in correct location
        path = _CONF_DIR / name
        if path.exists():
            content = path.read_text()
            regen_reason: str | None = None

            if "label = gain" in content:
                log.warning("Stale config (%s uses 'label = gain'), regenerating", name)
                regen_reason = "'label = gain'"

            # Phase 3 (issue #100/#88): game and media are now ALWAYS 8ch,
            # independent of the Spatial Audio toggle (the live routing
            # decision is made by ensure_spatial_eq_links(), not by channel
            # count). A 2ch game/media conf is therefore always stale.
            if name in ("sonar-game-eq.conf", "sonar-media-eq.conf") and "audio.channels = 2" in content:
                log.warning("Stale config (%s uses 2ch, should be 8ch), regenerating", name)
                regen_reason = "2ch, should be 8ch"

            # #460: a full rack whose saved state is an identity transform
            # (every band at 0 dB, macros/boost 0, Smart Volume off) burns
            # DSP for nothing while idle. Collapse it to the pass-through
            # here — a natural regeneration point, never mid-drag. One-way:
            # once collapsed the conf has no biquads, so this stops matching
            # (no flip-flop); only a non-neutral Apply grows it back.
            if (regen_reason is None and not _conf_is_flat_bypass(path)
                    and eq_state_is_neutral(name.replace("sonar-", "").replace("-eq.conf", ""))):
                log.info("%s is an identity EQ — loading the pass-through "
                         "conf instead of idle biquads (#460)", name)
                regen_reason = "identity EQ (flat bypass)"

            # An outdated conf with NO saved state is the one case that
            # must be repaired: it was kept "to avoid flattening the EQ",
            # but a pre-v1.2.24 shape has no ports and silences the channel.
            # _regenerate_eq_conf recovers the curve from the conf itself.
            if (regen_reason is None and _conf_is_outdated(content)
                    and _load_eq_state(name.replace("sonar-", "").replace("-eq.conf", "")) is None):
                log.warning("%s predates conf version %d and has no saved EQ "
                            "state — regenerating from its own curve", name, _CONF_VERSION)
                regen_reason = "outdated conf, no saved state"

            # NOTE: _conf_is_outdated() is deliberately NOT a regeneration
            # trigger here — see the "Scope" note on _CONF_VERSION. The regen
            # below now prefers rebuilding from the last saved EQ state
            # (CHA-7); it only falls back to a flat bypass when no such
            # state exists, so triggering it here does not usually flatten
            # a user's EQ, but the bypass fallback still can — and a bump
            # alone still isn't a reason to force it on every existing conf.
            if regen_reason is not None:
                channel = name.replace("sonar-", "").replace("-eq.conf", "")
                sink_name = f"effect_input.sonar-{channel}-eq"
                target = {
                    "game":   _SURROUND,
                    "media":  _SURROUND,
                    "chat":   _get_physical_out_chat(),
                    "output": "",
                }.get(channel, _get_physical_out_game())
                channels = _CHANNEL_CHANNELS.get(channel, 2)
                position = _CHANNEL_POSITION.get(channel, "FL FR")
                _regenerate_eq_conf(
                    channel, path, sink_name, target, channels, position,
                    owns_link=channel in spatial_channels() or channel == "chat", log=log,
                    reason=regen_reason,
                )
                fixed = True

    # Fix micro configs using old Audio/Source/Virtual or Audio/Sink pattern
    micro_path = _CONF_DIR / "sonar-micro-eq.conf"
    if not micro_path.exists():
        # Nobody else guarantees this file. ensure_sonar_eq_configs() covers
        # game/media/chat/output but never micro, the packages and install
        # scripts do not ship it, and the only writer is the GUI's micro EQ
        # "Apply" — which a user in Custom EQ mode has no reason to ever press.
        # Meanwhile the daemon unconditionally makes
        # ``effect_output.sonar-micro-eq`` the default source at startup, so
        # without the conf that node does not exist: the mic vanishes from the
        # selectable inputs and micro_input_source / micro_autoswitch /
        # ensure_micro_capture_link() all become inert.
        #
        # CHA-7 (micro): _regenerate_micro_conf() prefers rebuilding from the
        # last saved micro state (bands/macros/boost/noise-reduction) over a
        # flat bypass — a bypass is now only what it falls back to when no
        # such state was ever saved, the same as the EQ channels above.
        _regenerate_micro_conf(micro_path, log, reason="conf missing")
        fixed = True
    else:
        content = micro_path.read_text()
        # As with the EQ confs above, an outdated ASM-CONF-VERSION is NOT a
        # trigger here: the regen falls back to a bypass (flat) micro conf
        # only when nothing was ever saved, so triggering it does not
        # usually flatten the user's mic processing — but the fallback
        # still can, and a bump alone still isn't a reason to force it.
        if (
            "Audio/Source/Virtual" in content
            or "Audio/Sink" in content
            or "label = gain" in content
            or '"dfn:Input"' in content
            or '"dfn:Output"' in content
        ):
            # The last two: pre-#240 confs wired the DeepFilterNet node with
            # the generic LADSPA port names ("Input"/"Output") instead of its
            # actual "Audio In"/"Audio Out" — filter-chain built no working
            # audio path and the mic went silent with the node still
            # "running". Force a regen so already-affected users get the
            # fixed port names without having to touch the micro EQ tab.
            _regenerate_micro_conf(
                micro_path, log,
                reason="wrong media.class, label=gain, or DeepFilterNet port names (#240)",
            )
            fixed = True
        elif 'target.object  = ""' in content:
            physical_in = _get_physical_in()
            if physical_in:
                log.warning(
                    "Micro config has empty target.object but device is now attached (%s) — patching",
                    physical_in,
                )
                _write_conf(micro_path, content.replace(
                    'target.object  = ""',
                    f'target.object  = "{physical_in}"',
                ))
                fixed = True

    # Migration: remove static 10-arctis-virtual-sinks.conf if still present.
    #
    # Loopbacks are now managed dynamically by the daemon via LoopbackManager
    # (pw-loopback child processes).  The old static config loaded by the main
    # PipeWire daemon via pipewire.conf.d/ cannot be unloaded at runtime
    # ("Access denied" from pactl).  Removing the file and restarting PipeWire
    # once (one-shot migration) tears down the static loopbacks; the daemon
    # will immediately re-create them dynamically.
    state_file = Path.home() / ".config" / "arctis_manager" / ".eq_mode"
    sonar = state_file.exists() and state_file.read_text().strip() == "sonar"
    sinks_path = _SINKS_CONF_DIR / "10-arctis-virtual-sinks.conf"
    if sinks_path.exists():
        log.warning(
            "Legacy static loopback config found at %s — removing for "
            "migration to dynamic loopbacks.  A one-shot PipeWire restart "
            "will unload the old static modules.", sinks_path
        )
        try:
            sinks_path.unlink()
            fixed = True
            needs_pw_restart = True
        except OSError as exc:
            log.error("Failed to remove legacy static loopback config %s: %s", sinks_path, exc)

    # Ensure HeSuVi is present and targets the current physical output (Phase 3,
    # issue #100/#88: HeSuVi is now generated unconditionally, independent of
    # the Spatial Audio toggle, so it is always ready for
    # ensure_spatial_eq_links() to move the EQ→target link onto it live, with
    # no filter-chain restart, the moment the user turns Spatial Audio back
    # on. It stays idle — no incoming link, no CPU cost worth mentioning —
    # whenever nothing feeds it. Also catches configs written with the old
    # hardcoded _PHYSICAL_OUT constant before v1.0.23.
    if sonar:
        # Guarantee the HRIR WAV exists before (re)generating the HeSuVi conf,
        # otherwise the convolver references a missing file and the surround
        # node never loads = silent Spatial Audio (issue #100). Idempotent, so
        # existing users who already have the conf but never picked an HRIR
        # get the WAV materialised here too. When it actually writes the WAV the
        # convolver needs a filter-chain restart to pick it up (it only reads
        # the file at load), so flag `fixed` to trigger one.
        if ensure_hrir_materialized():
            fixed = True
        # Regenerate each channel's HeSuVi chain (issue #169). Game keeps the
        # historical un-suffixed conf; Media has its own …-hesuvi-media.conf.
        # Each is sourced from its own sonar_spatial_audio*.json, so the two
        # channels carry independent Immersion/Distance. This loop is also what
        # makes the sliders LIVE: a slider move only rewrites the JSON (in the
        # GUI process, where generate_hesuvi_conf can't write — no device is
        # registered there), so the daemon detects the drift here, regenerates,
        # and the caller restarts the filter-chain (see `fixed`).
        _dev = _device_attached()
        # Aux off: its chains must not be loaded (#460). Folded into `fixed`,
        # so the restart the caller already does covers it.
        if remove_unused_aux_confs():
            fixed = True
        for _hz_channel in spatial_channels():
            immersion_pct, distance_pct = _load_spatial_pct(_hz_channel)
            hesuvi_path = _CONF_DIR / _hesuvi_conf_name(_hz_channel)
            if not hesuvi_path.exists():
                if not _dev:
                    # generate_hesuvi_conf() would skip the write and return ""
                    # — checking here avoids repeatedly reporting "fixed" while
                    # no device is attached.
                    log.debug("HeSuVi %s config missing but no device attached yet — skipping", _hz_channel)
                    continue
                log.warning("HeSuVi %s config missing — generating (Phase 3: always present)", _hz_channel)
                generate_hesuvi_conf(
                    immersion_pct=immersion_pct, distance_pct=distance_pct, channel=_hz_channel,
                )
                fixed = True
                continue

            hesuvi_content = hesuvi_path.read_text()
            _reason = None
            if f'node.target        = "{_get_physical_out_game()}"' not in hesuvi_content:
                _reason = "stale node.target"
            elif _conf_has_bare_ladspa(hesuvi_content):
                # A plate plugin written by bare name (pre-#100 container
                # fallback) fails to load on a distrobox host without
                # swh-plugins, so the whole HeSuVi module — and its surround
                # node — never comes up. Regenerate so it picks up the staged
                # ~/.ladspa absolute path (or drops the plate if unavailable).
                _reason = "bare-name LADSPA plugin (issue #100)"
            elif _conf_is_outdated(hesuvi_content):
                # Covers config-shape changes shipped in a later ASM version
                # that this file predates — e.g. v1.2.5 added an output limiter
                # node, v1.2.x (#169) split Media into its own chain. Regenerating
                # with the saved Immersion/Distance keeps the user's settings.
                _reason = f"predates ASM-CONF-VERSION {_CONF_VERSION}"
            elif _hesuvi_conf_has_spatial_drift(hesuvi_content, immersion_pct, distance_pct):
                # The user moved an Immersion/Distance slider: the JSON changed
                # but the conf on disk still bakes the old percentages. This is
                # the trigger that finally makes the sliders do something (#169).
                _reason = "Immersion/Distance changed (issue #169)"
            elif _hesuvi_conf_has_boost_drift(hesuvi_content, _hesuvi_boost_db(_hz_channel)):
                # The user changed Volume Boost while this channel's HeSuVi
                # chain wasn't live to pick it up (e.g. headset unplugged) —
                # catches it the same way a slider-move drift does (issue #237).
                _reason = "Volume Boost changed (issue #237)"
            elif _hesuvi_conf_has_gain_drift(hesuvi_content, _load_channel_gains(_hz_channel)):
                _reason = "per-channel gain changed"
            elif _hesuvi_conf_has_speakers_drift(hesuvi_content, _hz_channel):
                _reason = "speakers mode changed"
            elif _hesuvi_conf_has_off_drift(hesuvi_content, _hz_channel):
                # Spatial Audio switched off/on while the daemon was down: the
                # conf must lose/regain its convolver (#460).
                _reason = "Spatial Audio off/on changed (#460)"

            if _reason is None:
                continue  # conf is current — no needless regen/restart.
            if not _dev:
                log.debug(
                    "HeSuVi %s needs regen (%s) but no device attached — deferring",
                    _hz_channel, _reason,
                )
                continue
            log.warning("HeSuVi %s config: %s — regenerating", _hz_channel, _reason)
            generate_hesuvi_conf(
                immersion_pct=immersion_pct, distance_pct=distance_pct, channel=_hz_channel,
            )
            fixed = True

    # Ensure sonar EQ nodes exist when in Sonar mode
    if sonar and ensure_sonar_eq_configs():
        fixed = True

    # Streamer mode's conf follows the streamer_mode setting, not the EQ mode:
    # created if it is on and the file is missing, removed if it is off and the
    # file lingers (a toggle made while the daemon was down). Folded into
    # `fixed` so the one filter-chain restart the caller already does covers it.
    if sync_stream_mix_conf():
        fixed = True

    # Correctif 10 (issue #180: output chains missing node.passive) removed —
    # node.passive is no longer written anywhere (see loopback_manager.py and
    # the playback.props templates above): it made every channel depend on
    # another channel's audio to stay awake, which is the root cause behind
    # #223 (a channel goes silent until something else plays) and a major
    # contributor to #230 (filter-chain SIGSEGV from the resulting suspend/
    # resume graph churn). #180 (headset auto-off while ASM runs) is reopened
    # as the accepted trade-off — see memory project_asm_passive_suspend_saga.

    # ── Issue #223 / passive-chain suspension: pause-on-idle = false ─────────
    # Every passive EQ and HeSuVi chain (Game, Chat, Media, Aux) needs
    # node.pause-on-idle = false; without it, WirePlumber suspends the chain
    # after a few seconds of silence and audio disappears until something else
    # wakes it.  This in-place repair adds the property to existing confs
    # without regenerating (which would flatten EQ or lose saved settings).
    _all_pause_confs = (
        "sonar-game-eq.conf",
        "sonar-media-eq.conf",
        "sonar-chat-eq.conf",
        "sink-virtual-surround-7.1-hesuvi.conf",
        "sink-virtual-surround-7.1-hesuvi-media.conf",
    )
    for _conf_name in _all_pause_confs:
        if _ensure_media_pause_on_idle(_CONF_DIR / _conf_name):
            log.warning(
                "%s had no node.pause-on-idle — patched in place so the "
                "chain stays running across stream gaps (issue #223)",
                _conf_name,
            )
            fixed = True

    return fixed, needs_pw_restart


def sync_stream_mix_conf(enabled: bool | None = None) -> bool:
    """Make ``sonar-stream-mix.conf``'s presence match ``streamer_mode``.

    Unlike the EQ/HeSuVi confs this file belongs to a user toggle, not to the
    Sonar/simple mode: it is created when the setting is on and missing, and
    removed when the setting is off and present, whichever EQ mode is active
    (the graph is the same 27-in/2-out in both). An existing conf is left
    alone — rewriting it for nothing would turn every start-up into a
    filter-chain restart.

    Returns True only when the file was created or removed, i.e. when the
    caller owes the filter-chain exactly one restart. Safe mode wins: while the
    ASM confs are deliberately moved aside, nothing is written back.
    """
    if enabled is None:
        enabled = _streamer_mode_enabled()
    if _filter_chain_safe_mode or _SAFE_MODE_MARKER.exists():
        return False
    path = _CONF_DIR / _STREAM_MIX_CONF_NAME
    try:
        if enabled and not path.exists():
            generate_stream_mix_conf()
            _log.info("streamer mode on: wrote %s", path.name)
            return True
        if not enabled and path.exists():
            path.unlink()
            _log.info("streamer mode off: removed %s", path.name)
            return True
    except OSError as exc:
        _log.warning("sync_stream_mix_conf: %s", exc)
    return False


def regenerate_hesuvi_if_changed(live_apply: bool = False) -> bool:
    """Rewrite each HeSuVi chain from its saved JSON and report if anything changed.

    Runs in the DAEMON (device attached) so :func:`generate_hesuvi_conf` can
    actually write — the GUI process has no device registered, so the same call
    there no-ops (issue #169). That is exactly why moving an Immersion/Distance
    slider needs this daemon-side round-trip to take effect: the slider only
    rewrites sonar_spatial_audio*.json; this regenerates the on-disk conf(s)
    from it.

    For each of Game and Media it regenerates the conf and compares the result
    to what was on disk. A returned value that differs — a moved slider, a stale
    ``node.target``, a bare-name LADSPA reference, an outdated conf shape, or a
    missing file — is reported as changed. When it returns True the caller must
    restart the ``filter-chain`` service so PipeWire reloads the new conf.

    Returns False (nothing to do) when no device is attached.
    """
    if not device_state.is_device_set():
        return False
    # A slider move can't require a new HRIR, but keep this idempotent with the
    # daemon-init path so a first-ever generation here still has its WAV staged.
    ensure_hrir_materialized()
    changed = False
    for channel in spatial_channels():
        immersion_pct, distance_pct = _load_spatial_pct(channel)
        path = _CONF_DIR / _hesuvi_conf_name(channel)
        old = path.read_text() if path.exists() else None
        new = generate_hesuvi_conf(
            immersion_pct=immersion_pct, distance_pct=distance_pct, channel=channel,
        )
        # generate_hesuvi_conf returns "" only when no device is attached, which
        # the guard above already excludes; treat any real diff as a change.
        if not new or new == (old or ""):
            continue
        if live_apply and old is not None and _live_apply_hesuvi(channel, old, new):
            continue
        changed = True
    return changed


def apply_spatial_audio_change() -> bool:
    """Make an Immersion/Distance slider move take effect on the live pipeline (#169).

    Regenerates the per-channel HeSuVi confs from the saved JSON and, only when
    a conf actually changed, restarts the filter-chain — through
    :func:`_restart_filter_chain`, which quiesces the graph first (the #100 SEGV
    guard) and arms safe mode if the restart crash-loops (#88) — then re-owns the
    EQ→{HeSuVi,physical} and HeSuVi→physical links the restart tore down.

    Runs in the DAEMON (device attached); a no-op change (e.g. a pure Spatial
    Audio toggle, which leaves Immersion/Distance untouched) regenerates an
    identical conf and returns False without ever touching the service.

    Value-only changes (Immersion, speaker levels, the Distance reverb's wet
    mix) are set on the running chain with ``pw-cli set-param`` and never
    restart it; see :func:`diff_hesuvi_controls`.

    Returns True when it restarted the filter-chain, False otherwise.
    """
    # Gain stages (Immersion, speaker levels) and the reverb's wet mix go to
    # the running chain directly; only a change of shape restarts it.
    if not regenerate_hesuvi_if_changed(live_apply=True):
        return False
    _restart_filter_chain()
    # Same recovery as apply_hrir_choice()'s restart: re-establish ASM-owned
    # links immediately for a responsive slider; the loopback watchdog also
    # heals these on its next tick if a node is still coming up.
    ensure_spatial_eq_links(spatial_channels())
    ensure_physical_output_links()
    return True


def ensure_sonar_eq_configs() -> bool:
    """Generate or fix bypass EQ configs for game and chat channels.

    Validates that ``effect_input.sonar-game-eq`` and ``effect_input.sonar-chat-eq``
    exist as PipeWire nodes with the correct channel count and target sink.
    Regenerates any config that is missing OR has stale content (wrong channel
    count, wrong target) — not just absent files. An outdated
    ``# ASM-CONF-VERSION`` marker is *not* a trigger here: this function writes
    bypass confs, so it would flatten a configured EQ (see the "Scope" note on
    ``_CONF_VERSION``).

    Returns True if any config was generated or regenerated.
    """
    import logging
    log = logging.getLogger(__name__)

    # Correctif 2 (issue #88): safe mode is active — the ASM configs were
    # intentionally moved aside to break a filter-chain SEGV crash-loop.
    # Regenerating them here would re-arm the crash.  Skip until the user
    # explicitly resets safe mode via reset_filter_chain_safe_mode().
    if _filter_chain_safe_mode or _SAFE_MODE_MARKER.exists():
        log.info(
            "ensure_sonar_eq_configs: safe mode active — skipping config "
            "regeneration"
        )
        return False

    generated = False

    # Phase 3 (issue #100/#88): game and media are always 8ch, always
    # (nominally) targeting HeSuVi — independent of the Spatial Audio toggle.
    # The live routing decision is made by ensure_spatial_eq_links(), not by
    # this static conf (see generate_sonar_eq_conf's docstring).
    expected: dict[str, dict] = {
        "game": {
            "channels": _CHANNEL_CHANNELS["game"],
            "position": _CHANNEL_POSITION["game"],
            "target":   _SURROUND,
        },
        "media": {
            "channels": _CHANNEL_CHANNELS["media"],
            "position": _CHANNEL_POSITION["media"],
            "target":   _SURROUND,
        },
        "chat": {
            "channels": _CHANNEL_CHANNELS["chat"],
            "position": _CHANNEL_POSITION["chat"],
            "target":   _get_physical_out_chat(),
        },
    }
    # Aux is Media's twin — same channel count, same position, same spatial
    # stage — and only present while it is switched on. Without an entry here
    # nothing guarantees sonar-aux-eq.conf, so the loopback would point at a
    # node that never loads and the channel would be silent (#209); the same
    # gap the micro EQ had.
    if _aux_enabled():
        expected["aux"] = {
            "channels": _CHANNEL_CHANNELS["aux"],
            "position": _CHANNEL_POSITION["aux"],
            "target":   _SURROUND,
        }

    # Output is a passthrough to the external sink at its native channel count
    # (2.0–7.1). Include it so its node is (re)created if missing — its config
    # is otherwise only written when the user opens the Output EQ tab (#111).
    _out_target, _out_channels, _out_position = _resolve_external_output()
    # A configured sink that is merely absent (TV or monitor switched off at
    # boot) resolves to ("", 2): the generator keeps the target and layout
    # already written in that case (generate_sonar_eq_conf), so expect exactly
    # that. Comparing against the 2-channel fallback flagged a 7.1 conf as
    # "wrong channel count" on every start with the TV off, rewrote the same
    # file and restarted the filter-chain for nothing.
    if not _out_target and _read_external_output_setting():
        _out_conf = _CONF_DIR / "sonar-output-eq.conf"
        _kept = _target_already_written(_out_conf) if _out_conf.exists() else ""
        _kept_layout = _conf_layout(_out_conf) if _kept else None
        if _kept and _kept_layout is not None:
            _out_target = _kept
            _out_channels, _out_position = _kept_layout
    expected["output"] = {
        "channels": _out_channels,
        "position": _out_position,
        "target":   _out_target,
    }

    for channel in (*spatial_channels(), "chat", "output"):
        conf_path = _CONF_DIR / f"sonar-{channel}-eq.conf"
        sink_name = f"effect_input.sonar-{channel}-eq"
        exp = expected[channel]
        regen_reason: str | None = None

        if not conf_path.exists():
            log.warning(
                "sonar-%s-eq.conf missing — regenerating so %s node exists",
                channel, sink_name,
            )
            regen_reason = "conf missing"
        else:
            content = conf_path.read_text()
            ch_str  = f"audio.channels = {exp['channels']}"
            tgt_str = f'node.target         = "{exp["target"]}"'
            if ch_str not in content:
                log.warning(
                    "sonar-%s-eq.conf has wrong channel count (expected %d) — regenerating",
                    channel, exp["channels"],
                )
                regen_reason = "wrong channel count"
            elif exp["target"] and tgt_str not in content:
                # A conf with NO target at all is repairable without touching
                # anything else, and that is worth doing: regenerating writes
                # a bypass, which would silently flatten the user's EQ for
                # this channel. Only a conf naming the *wrong* target — the
                # device genuinely moved — falls through to that.
                patched = _restore_missing_target(content, channel, exp["target"])
                if patched is not None:
                    log.warning(
                        "sonar-%s-eq.conf lost its target — putting %r back, "
                        "keeping the EQ", channel, exp["target"],
                    )
                    _write_conf(conf_path, patched)
                    if channel == "output":
                        _sync_output_setting_snapshot()
                    generated = True
                    continue
                log.warning(
                    "sonar-%s-eq.conf has wrong target (expected %r) — regenerating",
                    channel, exp["target"],
                )
                regen_reason = "wrong target"
            elif _conf_is_outdated(content):
                # An older shape. The curve is rebuilt from the saved state,
                # or failing that from the conf's own biquad nodes; only an
                # unparseable conf becomes a flat bypass. Leaving a
                # pre-v1.2.24 conf alone (no inputs/outputs, mono chain for
                # 8 channels) is not "keeping the EQ": its output node has no
                # ports and the channel is silent.
                log.info("sonar-%s-eq.conf predates conf version %d — regenerating "
                         "(saved curve, else recovered from the conf)",
                         channel, _CONF_VERSION)
                regen_reason = "outdated conf version"

        if regen_reason is not None:
            # channel= is not optional: _bypass_conf/_regenerate_eq_conf
            # derive media.class and priority.session from it. Omitting it
            # wrote the Output conf as Audio/Sink/Internal priority 1000
            # instead of Audio/Sink priority 1, so the Output channel
            # disappeared from the selectable outputs — while
            # check_and_fix_stale_configs()'s regen of the same file wrote
            # it correctly. Two writers, one file, one of them wrong.
            _regenerate_eq_conf(
                channel, conf_path, sink_name, exp["target"],
                exp["channels"], exp["position"],
                owns_link=channel in spatial_channels() or channel == "chat", log=log,
                reason=regen_reason,
            )
            generated = True

    return generated


# ── Phase 3 — Spatial Audio toggle without a filter-chain restart (#100/#88) ──

def _spatial_auto(channel: str) -> bool:
    """Whether *channel*'s Spatial Audio only applies to surround sources.

    Off by default, which is Sonar's behaviour: virtual surround on whatever
    plays, stereo included. Same file as :func:`_spatial_enabled`.
    """
    suffix = "" if channel == "game" else f"_{channel}"
    path = Path.home() / ".config" / "arctis_manager" / f"sonar_spatial_audio{suffix}.json"
    try:
        import json as _json
        return bool((_json.loads(path.read_text()) if path.exists() else {}).get("auto", False))
    except Exception:
        return False


def _spatial_mode(channel: str) -> str:
    """``"headphones"`` (HeSuVi's HRTF render) or ``"speakers"`` (no HRTF:
    the 7.1 folded to stereo by the downmix), as Sonar's formFactor."""
    suffix = "" if channel == "game" else f"_{channel}"
    path = Path.home() / ".config" / "arctis_manager" / f"sonar_spatial_audio{suffix}.json"
    try:
        import json as _json
        mode = (_json.loads(path.read_text()) if path.exists() else {}).get("mode")
    except Exception:
        mode = None
    return "speakers" if mode == "speakers" else "headphones"


def _speaker_mode_gains(channel: str) -> dict[str, float] | None:
    """The speaker levels the downmix applies: only with Spatial on in
    speakers mode. None otherwise (the downmix then stays a plain fold)."""
    if _spatial_mode(channel) != "speakers" or not _spatial_enabled(channel):
        return None
    gains = _load_channel_gains(channel)
    return gains if any(abs(v) >= 0.05 for v in gains.values()) else None


def _passthrough_level_gains(channel: str) -> dict[str, float] | None:
    """The speaker levels for a multichannel output (which gets the 7.1 as it
    is, in either mode): only with Spatial on and some level not at 0 dB."""
    if not _spatial_enabled(channel):
        return None
    gains = _load_channel_gains(channel)
    return gains if any(abs(v) >= 0.05 for v in gains.values()) else None


def _spatial_enabled(channel: str) -> bool:
    """Read whether Spatial Audio is currently enabled for *channel*.

    *channel* is ``"game"`` or ``"media"``, matching the two independent
    Spatial Audio toggles in the GUI (``gui/sonar_page.py``'s
    ``SpatialAudioWidget``). Mirrors that module's own file-naming convention
    (``sonar_spatial_audio.json`` for game, ``sonar_spatial_audio_media.json``
    for media) so both sides of the toggle read the exact same state.

    Best-effort: any missing file or parse error is treated as enabled,
    matching the on-by-default behaviour used throughout this module and in
    ``gui/sonar_page.py``.
    """
    suffix = "" if channel == "game" else f"_{channel}"
    path = Path.home() / ".config" / "arctis_manager" / f"sonar_spatial_audio{suffix}.json"
    try:
        import json as _json
        data = _json.loads(path.read_text()) if path.exists() else {}
        return data.get("enabled", True)
    except Exception:
        return True


# per channel: {"on": bool, "since": monotonic timestamp or None}
_auto_spatial_state: dict[str, dict] = {}


def _auto_spatial_engaged(channel: str, surround_source: bool) -> bool:
    """Return the debounced Auto Spatial Audio state for *channel*.

    Auto turns on only after *surround_source* has been true for
    :data:`_AUTO_SPATIAL_ENGAGE_S`; a source that goes stereo before then
    cancels the pending engage. Stereo releases immediately, matching the
    pre-existing behaviour. The first evaluation adopts the current source,
    so a daemon start on a genuine 5.1 stream does not wait.

    State is per channel and per process; the daemon's five-second watchdog
    is the clock in normal operation.
    """
    now = _spatial_now()
    state = _auto_spatial_state.get(channel)
    if state is None:
        _auto_spatial_state[channel] = {
            "on": bool(surround_source),
            "since": now if surround_source else None,
        }
        return bool(surround_source)

    if not surround_source:
        state["on"] = False
        state["since"] = None
        return False
    if state["on"]:
        return True
    if state["since"] is None:
        state["since"] = now
        return False
    if now - state["since"] >= _AUTO_SPATIAL_ENGAGE_S:
        state["on"] = True
        state["since"] = None
        return True
    return False


def ensure_spatial_eq_links(
    channels: tuple[str, ...] | None = None,
    data: list | None = None,
    skip_targets: set[str] | None = None,
) -> dict[str, bool]:
    """Move each EQ's live output link to match its Spatial Audio toggle.

    ``effect_output.sonar-<channel>-eq`` (game/media only) runs with
    ``node.autoconnect=false`` — exactly the same "ASM owns this link"
    pattern ``pw_utils.ensure_loopback_link`` already uses for the
    loopback→EQ links (issue #100). WirePlumber therefore never links or
    moves this node; toggling Spatial Audio is nothing more than moving that
    one link between the HeSuVi virtual-surround sink (ON) and the physical
    output (OFF) — a plain ``pw-link`` operation, with **no** filter-chain
    restart. This is what sidesteps the SIGTERM-during-DSP race that SEGVs
    filter-chain on PipeWire 1.6.7 (#100/#88): the service itself is never
    touched by a Spatial Audio toggle once its EQ node is up.

    The EQ node stays 8ch and its playback.props always carries the HeSuVi
    node name as a static (but inert, since autoconnect is off) hint — see
    :func:`generate_sonar_eq_conf`'s docstring — so calling this after any
    conf regeneration, restart, or plain watchdog tick is always safe and
    idempotent: it either confirms the existing link is already correct or
    moves it, and never restarts anything itself.

    Feasibility note (Phase 3 hardware validation, issue #100/#88): the OFF
    path links an **8ch** EQ output to the **2ch** physical output. This is
    done with ``ensure_loopback_link``, which creates explicit *channel-matched
    pw-link* connections (FL→FL, FR→FR) — it does NOT route through an
    adapter that channel-mixes 8→2. That distinction is what keeps OFF-mode
    stereo bit-clean and avoids any regression versus the old 2ch-EQ OFF path:
    PipeWire's 2→8 upmix (which fills the EQ's 8 channels from the 2ch
    loopback) never alters the passthrough front channels — FL/FR always carry
    the original L/R at unity — and any synthesised centre/surround content it
    adds to FC/LFE/RL/RR/SL/SR is simply *dropped* here (those source channels
    have no matching port on the 2ch target), rather than folded back in by a
    downmix matrix. So the round-trip in OFF is loopback-2ch → EQ-FL/FR →
    physical-FL/FR, i.e. clean stereo. (An adapter 8→2 downmix of the
    psd-upmixed signal WOULD colour the sound — center/surround re-summed —
    which is exactly why we link channel-matched, not through a downmixer.)

    Auto mode (``_spatial_auto``) requires the source to persist for
    :data:`_AUTO_SPATIAL_ENGAGE_S` before it turns on — see
    :func:`_auto_spatial_engaged`. Stereo releases immediately; manual mode
    is unchanged.

    Parameters
    ----------
    channels:
        Which EQ channels to (re)link. Only channels in
        :func:`spatial_channels` are meaningful (``"game"``/``"media"``,
        plus ``"aux"`` when enabled) — anything else is silently ignored.
    data:
        Optional pre-fetched ``pw-dump`` payload, so a caller that already
        fetched one this tick (e.g. the daemon's loopback watchdog) does not
        pay for a second ``pw-dump`` subprocess.
    skip_targets:
        Node names to leave alone rather than link into (#180): when Spatial
        is off a channel targets the physical output directly, and during a
        voluntary idle cutdown (:func:`~arctis_sound_manager.pw_utils.
        unlink_last_hop_into`) re-linking it here would immediately undo that
        cut. A channel whose resolved target is in this set is simply
        excluded from the result — not reported as failed — the same way an
        unknown target already is, so the watchdog's fail-tick counter never
        escalates over a link ASM removed on purpose.

    Returns
    -------
    dict[str, bool]
        ``{channel: linked}``. ``False`` most commonly means the EQ node or
        its target is not yet up (filter-chain starting/restarting, or no
        device attached) — treat as "retry later", not an error.
    """
    from arctis_sound_manager.pw_utils import (ensure_loopback_link, pw_node_exists,
                                               sink_has_multichannel_stream)

    # None means "whatever carries a spatial chain right now", which is what
    # every caller wanted — spelling it as a default argument would freeze the
    # answer at import time, before the user has switched Aux on.
    if channels is None:
        channels = spatial_channels()

    results: dict[str, bool] = {}
    for channel in channels:
        if channel not in spatial_channels():
            continue
        enabled = _spatial_enabled(channel)
        if enabled and _spatial_mode(channel) == "speakers":
            # Speakers mode: no HRTF. The downmix folds the 7.1 to stereo
            # (with the speaker levels), a multichannel output gets it as is.
            enabled = False
        if enabled and _spatial_auto(channel):
            # Virtual surround for 5.1/7.1 sources only: stereo (music, a game
            # already rendering for headphones) plays as it is. The source is
            # re-evaluated every watchdog tick, but it must persist for
            # _AUTO_SPATIAL_ENGAGE_S before spatial turns on, so a challenge
            # page's short 8-channel probe cannot flip the channel.
            enabled = _auto_spatial_engaged(
                channel,
                sink_has_multichannel_stream(
                    f"Arctis_{channel.capitalize()}", data),
            )
        else:
            # Manual or disabled: no automatic source decision is in flight.
            _auto_spatial_state.pop(channel, None)
        # Each channel links to its OWN HeSuVi chain (issue #169): Game keeps the
        # historical un-suffixed node, Media routes to effect_input.…-hesuvi-media,
        # so their independent Immersion/Distance never bleed into each other.
        # _hesuvi_input_node() already derives this from the channel name, and
        # spelling it as a two-way choice sent Aux into Media's chain — which
        # is exactly the bleed between channels #169 set out to stop.
        surround_node = _hesuvi_input_node(channel)
        destination = channel_destination(channel, data)
        target, enabled = _spatial_eq_target(channel, enabled, destination, data)
        if enabled and not pw_node_exists(surround_node, data):
            # HeSuVi is not in the graph. If its HRIR WAV is missing the
            # convolver can never load and the node will never appear —
            # targeting it here would be permanent silence, so fall back to
            # the physical output so the user still hears their game/media
            # (issue #100). If the WAV *is* present this is only a transient
            # (filter-chain restarting): keep targeting HeSuVi and let the
            # next watchdog tick relink, rather than flap onto physical.
            if not _HRIR_DEST.exists():
                phys = channel_destination(channel, data)
                if phys:
                    _log.warning(
                        "Spatial ON but HeSuVi is not loaded and no HRIR is present; "
                        "routing %s to the physical output (pick an HRIR profile to "
                        "enable surround) — issue #100",
                        channel,
                    )
                    target = phys
        if not target:
            # No device attached yet — nothing to link to.
            results[channel] = False
            continue
        if skip_targets and target in skip_targets:
            continue
        playback_name = f"effect_output.sonar-{channel}-eq"
        results[channel] = ensure_loopback_link(playback_name, target, data=data)
    return results


def _spatial_eq_target(
    channel: str, spatial: bool, destination: str, data: list | None,
) -> tuple[str, bool]:
    """Where *channel*'s 7.1 EQ output goes, and whether that is HeSuVi.

    - a multichannel destination (5.1/7.1 receiver, TV) gets the channels as
      they are, Spatial Audio or not: a headphone render is wrong on speakers,
      and that device can place them itself;
    - otherwise Spatial Audio on goes through HeSuVi;
    - otherwise the stereo downmix, so a 7.1 source does not lose its centre
      and surrounds — the direct link only carries FL/FR. Straight to the
      destination while the downmix is not up (filter-chain restarting), like
      HeSuVi's own fallback: FL/FR still play.
    """
    from arctis_sound_manager.pw_utils import node_input_channel_count, pw_node_exists

    channels = node_input_channel_count(destination, data) if destination else None
    if channels is not None and channels > 2:
        # The output places the channels itself; the speaker levels still
        # apply, through their own 8ch stage when one is set and it is up.
        levels = _levels_input_node(channel)
        if _passthrough_level_gains(channel) and pw_node_exists(levels, data):
            return levels, False
        return destination, False
    if spatial:
        return _hesuvi_input_node(channel), True
    downmix = _downmix_input_node(channel)
    if destination and pw_node_exists(downmix, data):
        return downmix, False
    return destination, False


def _node_in_graph(data: list | None, node_name: str) -> bool:
    """True if *node_name* is present in a ``pw-dump`` payload.

    Returns True when *data* is ``None`` (no snapshot to check against): the
    caller then falls back to attempting the link, which is the behaviour that
    predates this check.
    """
    if data is None:
        return True
    for obj in data:
        if not obj.get("type", "").endswith("Node"):
            continue
        if obj.get("info", {}).get("props", {}).get("node.name") == node_name:
            return True
    return False


def restore_automatic_output(device: str) -> None:
    """Keep automatic mode on its last live sink after a failed device switch.

    A new HDMI monitor can be first in the auto-detection order by now.
    Restore the actual device in the EQ config too, so the next watchdog
    pass won't immediately move the link again.
    """
    from arctis_sound_manager.pw_utils import retarget_output
    from arctis_sound_manager.external_output import load_output_passthrough

    if _read_external_output_setting() or load_output_passthrough():
        return
    target, channels, position = _resolve_external_output(device, hardware_only=True)
    if not target or _read_external_output_setting():
        return
    path = _CONF_DIR / "sonar-output-eq.conf"
    if _target_already_written(path) != target:
        _regenerate_eq_conf(
            "output", path, "effect_input.sonar-output-eq", target, channels, position,
            owns_link=True, log=_log, reason="restore automatic output after failed switch",
        )
    else:
        _sync_output_setting_snapshot()
    if _read_external_output_setting():
        # A newer setting arrived during a rebuild. Force reconciliation
        # rather than recording that setting against the old target.
        _output_setting_snapshot_path().unlink(missing_ok=True)
    elif not retarget_output(target):
        _log.warning("Could not restore the previous automatic output %s", target)


def _get_configured_external_output() -> str:
    """Return the external sink the Output channel should currently target.

    CHA-6: this used to just read the target baked into ``sonar-output-eq.conf``
    — cheap, and correct only as long as something rewrites that conf every
    time the ``external_output_device`` setting changes. Nothing does: not a
    ``SetSetting`` over D-Bus, a hand-edit, a config restore, a settings sync
    nor a package upgrade. The two had already diverged once on real use (the
    setting said the headset, the conf said the TV) with no user action and
    no message — the conf just quietly won until an unrelated repair pass
    regenerated it.

    The setting is now the single owner. :func:`_read_output_setting_snapshot`
    records which raw setting value the on-disk conf was actually built for,
    so comparing it against the CURRENT setting is a cheap YAML read — no
    pulsectl — and catches every write path at once, including the ones this
    module cannot intercept directly (a D-Bus ``SetSetting`` call lands in
    ``settings.py``, outside this module). Only on a genuine mismatch does
    this pay for the one pulsectl round-trip needed to resolve the setting
    and reconcile the conf; the log line names both sides so the jump is
    never silent again. Every following tick is back to the cheap path once
    the snapshot is refreshed.

    Returns an empty string when there is nothing to target (no external
    sink configured), which callers treat as "skip this hop".
    """
    conf_path = _CONF_DIR / "sonar-output-eq.conf"
    try:
        content = conf_path.read_text()
    except OSError:
        content = None

    conf_target = ""
    if content is not None:
        match = _CONF_TARGET_RE.search(content)
        conf_target = match.group(1) if match else ""

    current_setting = _read_external_output_setting()
    snapshot = _read_output_setting_snapshot()
    if current_setting == snapshot:
        return conf_target

    _log.warning(
        "external_output_device setting (%r) has diverged from the "
        "external output baked into sonar-output-eq.conf (%r, recorded for "
        "setting %r) — reconciling toward the setting (CHA-6)",
        current_setting, conf_target, snapshot,
    )
    resolved_target, channels, position = _resolve_external_output()
    # This reconciliation path only ever regenerates the Output channel's own
    # conf (hardcoded "output" above), so it owns its link exactly like the
    # primary generate_sonar_eq_conf() call site now does (issue #246).
    _regenerate_eq_conf(
        "output", conf_path, "effect_input.sonar-output-eq",
        resolved_target, channels, position, owns_link=True, log=_log,
        reason="external_output_device setting changed",
    )
    return resolved_target


_output_fallback_active: str | None = None


# Monotonic timestamp of the first tick where the configured external sink
# was found configured-but-absent from the graph, or None while it is
# present or has never been seen absent yet. Reset to None the moment the
# sink reappears (see the "present" branch in ensure_physical_output_links)
# so the grace window always restarts fresh from the first real absence,
# rather than being stretched indefinitely by intermittent presence.
# Deliberately separate from _output_fallback_active above, which only
# dedupes the log line — this drives whether the fallback link is attempted
# at all.
_output_absent_since: float | None = None


def _note_output_fallback(absent_target: str | None) -> None:
    """Log the Output channel's fallback once per transition, not per tick.

    The watchdog runs every 5 s; an unplugged monitor would otherwise fill the
    journal with the same line for as long as it stays off, which is how a real
    fault becomes invisible.
    """
    global _output_fallback_active
    if absent_target == _output_fallback_active:
        return
    _output_fallback_active = absent_target
    if absent_target:
        _log.warning(
            "Output channel: configured sink '%s' is not in the graph — "
            "sending it to the headset meanwhile; the setting is unchanged and "
            "the channel returns there as soon as it comes back",
            absent_target,
        )
    else:
        _log.info("Output channel: configured sink is back — routing restored")


def ensure_physical_output_links(
    data: list | None = None, skip_targets: set[str] | None = None,
) -> dict[str, bool]:
    """Ensure the LAST hop into the physical Arctis output(s) is linked.

    Issue observed twice on hardware: the headset powers off and back on, the
    kernel/ALSA/PipeWire destroy and recreate the physical output node under a
    NEW node id, and the two nodes that carry sound the rest of the way to the
    speakers — :data:`_CHAT_OUTPUT_NAME` and :data:`_HESUVI_OUTPUT_NAME` —
    stay linked to nothing. Both nodes hard-code a ``node.target``/
    ``target.object`` hint at the physical output when their filter-chain
    config is written (see :func:`generate_sonar_eq_conf`'s chat path and
    :func:`generate_hesuvi_conf`), but that hint is only ever acted on by
    WirePlumber once, at node-creation time — it does not get re-applied when
    the *destination* node is later destroyed and recreated with a new id.
    Nothing else in the watchdog was watching this last hop:
    :func:`ensure_loopback_link` (via the loopback watchdog pass) only covers
    loopback→EQ, and :func:`ensure_spatial_eq_links` only covers game/media
    EQ→{HeSuVi,physical}. This closes that gap, exactly the same "ASM owns
    this link" pattern (issue #100) applied to the final hop:

    - ``effect_output.sonar-chat-eq`` → the physical CHAT output (mono PCM
      on dual-PCM devices, :func:`_get_physical_out_chat`).
    - ``effect_output.virtual-surround-7.1-hesuvi`` → the physical GAME
      output (stereo PCM, :func:`_get_physical_out_game`). This is the
      unconditional HeSuVi→physical hop; it does NOT touch the game/media
      EQ→{HeSuVi,physical} link that :func:`ensure_spatial_eq_links` already
      owns, so the two compose without either duplicating the other's work.
    - ``effect_output.sonar-output-eq`` → the configured EXTERNAL sink
      (HDMI/TV/speakers, :func:`_get_configured_external_output`). This hop
      had no owner whatsoever until it was added here.

    Thin wrapper around :func:`~arctis_sound_manager.pw_utils.ensure_loopback_link`
    — same idempotent semantics (no-op when already correct, stray links torn
    down, channel-name matching with the AUX0/AUX1 positional fallback for
    pro-audio devices from issue #129) applied to this last hop instead of the
    loopback→EQ or EQ→HeSuVi hops it already covers.

    When a physical target is unknown (headset off — ``device_state`` empty)
    the corresponding channel is skipped entirely: not attempted, not logged.
    It self-heals on the tick after the headset reappears, once
    ``device_state`` is populated again and the physical node re-enters the
    graph.

    Parameters
    ----------
    data:
        Optional pre-fetched ``pw-dump`` payload, so a caller that already
        fetched one this tick (the daemon's loopback watchdog) does not pay
        for a second ``pw-dump`` subprocess.
    skip_targets:
        Node names to leave alone rather than link into (#180): during a
        voluntary idle cutdown (:func:`~arctis_sound_manager.pw_utils.
        unlink_last_hop_into`) that cut the physical output's last hop on
        purpose, re-linking it back here on the very next tick would undo it.
        Any of chat/hesuvi/hesuvi_media/output whose resolved target is in
        this set is simply excluded from the result, not reported as failed
        — the fallback ``output`` path (line below) resolves to the physical
        game output too and is covered by the same check.

    Returns
    -------
    dict[str, bool]
        ``{"chat": bool, "hesuvi": bool, "hesuvi_media": bool, "output": bool}``
        — only hops whose target is currently known (device attached / external
        sink configured) are included at all.
    """
    import time

    from arctis_sound_manager.pw_utils import ensure_loopback_link, pw_node_exists

    global _output_absent_since

    skip_targets = skip_targets or set()
    results: dict[str, bool] = {}

    chat_target = channel_destination("chat", data)
    if chat_target and chat_target not in skip_targets:
        results["chat"] = ensure_loopback_link(_CHAT_OUTPUT_NAME, chat_target, data=data)

    # Each channel's HeSuVi stage reaches that channel's OWN device: #169 gave
    # Media its own chain, and channel_destination decides where that chain
    # comes out. Sharing one destination is what made Media's device menu inert
    # and dragged it along with Game.
    # Derived, not listed: Aux was missing from the pair above, so picking a
    # device for it changed the saved setting and relinked nothing — the exact
    # inertness described for Media two comments up (#209).
    for _ch, _hes_node in ((c, _hesuvi_output_node(c)) for c in spatial_channels()):
        _dest = channel_destination(_ch, data)
        if not _dest or _dest in skip_targets:
            continue
        # "hesuvi" stays the game key so existing callers keep working; media
        # is additive. ensure_loopback_link already reports False when the node
        # is absent (media's stage only exists once it has been generated), so
        # no separate existence check is needed here.
        # Not for a channel whose HeSuVi is intentionally not loaded (Spatial
        # off, #460): a missing node there is the expected state, and reporting
        # it as a failed hop would have the watchdog restart filter-chain
        # for ever (#233).
        _key = "hesuvi" if _ch == "game" else "hesuvi_media"
        if _hesuvi_wanted(_ch):
            results[_key] = ensure_loopback_link(_hes_node, _dest, data=data)
        # The stereo downmix lives in the same conf and reaches the same
        # device. Not reported: idle unless Spatial is off on a stereo device,
        # and absent until the conf has been regenerated with it.
        if pw_node_exists(_downmix_output_node(_ch), data):
            ensure_loopback_link(_downmix_output_node(_ch), _dest, data=data)
        if pw_node_exists(_levels_output_node(_ch), data):
            ensure_loopback_link(_levels_output_node(_ch), _dest, data=data)

    # The Output channel's last hop (EQ → external sink: HDMI, TV, speakers)
    # was owned by nobody at all. Unlike chat/game/media it is not covered by
    # ensure_spatial_eq_links either, so once quiesce_filter_chain() tore its
    # link down on a filter-chain restart — or the external sink was destroyed
    # and recreated by a display hotplug — nothing ever put it back. Any app
    # routed to the Output channel then played into a dead end: no sound, no
    # error. Same idempotent treatment as the two hops above.
    output_target = _get_configured_external_output()
    from arctis_sound_manager.external_output import (
        destroy_links_from, load_output_passthrough, passthrough_state,
        reset_stuck_sinks)
    pt_state = (passthrough_state(data, output_target)
                if data is not None and output_target else "none")
    if output_target and load_output_passthrough() and _node_in_graph(data, output_target):
        # Passthrough: the apps of this channel sit on the device itself (the
        # router moved them), so this hop must not exist — a link from the EQ
        # would also be a second writer into a sink that may be carrying a
        # bitstream. Not a hop, so not a result: nothing here can fail, and
        # the watchdog's fail-tick escalation never sees it.
        _note_output_fallback(None)
        _output_absent_since = None
        if data is not None:
            destroy_links_from(data, _OUTPUT_EQ_OUTPUT_NAME)
    elif output_target and pt_state == "active":
        # A bitstream session on the device (mpv --audio-spdif, a player's
        # passthrough) with passthrough off: the sink has one unnamed IEC958
        # port, so the link below could only ever fail — and a few failed
        # ticks restart the filter-chain over audio that is playing fine.
        pass
    elif output_target and pt_state == "stuck":
        # Left in passthrough mode by a session that has ended: restore its
        # ports and let the next tick link normally.
        reset_stuck_sinks(data, {output_target})
    elif output_target and output_target in skip_targets:
        # #180: the user can point the Output channel AT the headset itself
        # (external_output_device == the headset), in which case this
        # "external" target IS one of the physical outputs an idle cutdown
        # just released — re-linking it here would undo that on the very
        # next tick. Only this specific case is skipped; a genuinely
        # external destination is never in skip_targets and keeps being
        # maintained exactly as before, since its power state is not what
        # this cutdown is about.
        pass
    elif output_target and _node_in_graph(data, output_target):
        # Only counted as a hop at all when the external sink is actually in
        # the graph. A configured-but-absent target is the normal state of a
        # TV or monitor that is switched off: reporting it as a failure would
        # have the watchdog retry with a fresh pw-dump every tick and escalate
        # on a situation that is not a fault at all.
        _note_output_fallback(None)
        _output_absent_since = None
        results["output"] = ensure_loopback_link(
            _OUTPUT_EQ_OUTPUT_NAME, output_target, data=data
        )
    elif output_target:
        # The configured sink is gone — the monitor is off, the Bluetooth
        # speaker walked away, the dock was unplugged, OR it simply hasn't
        # enumerated yet (right after boot, a TV waking from standby). Those
        # two cases are indistinguishable on the very first tick, so give the
        # sink _OUTPUT_FALLBACK_GRACE_S to show up before ever considering the
        # headset a stand-in (#246): Output stays silent/unlinked during the
        # grace window rather than transiently blasting through the headset
        # and switching a few seconds later once the real device settles.
        # Combined with Output owning its EQ link (generate_sonar_eq_conf's
        # owns_link) there is no WirePlumber autoconnect to fall back on
        # either, so "do nothing this tick" really does mean silence.
        #
        # Once the grace period elapses, the pre-existing SD-1 safety net
        # below still applies for a genuinely absent device: skipping the hop
        # forever left everything routed to Output playing into a dead end,
        # silently and indefinitely, whenever the tray GUI was not running to
        # do the fallback itself. Game/Chat/Media never had that gap:
        # channel_destination() falls back to the headset the moment the saved
        # device is absent, re-evaluated on every tick.
        #
        # The setting is deliberately NOT rewritten: the user's choice stays
        # the user's, so the channel returns to the external sink on its own as
        # soon as it comes back. This is a link-level fallback, not a decision.
        now = time.monotonic()
        if _output_absent_since is None:
            _output_absent_since = now
        elif now - _output_absent_since >= _OUTPUT_FALLBACK_GRACE_S:
            fallback = _get_physical_out_game()
            if fallback and fallback not in skip_targets and _node_in_graph(data, fallback):
                _note_output_fallback(output_target)
                results["output"] = ensure_loopback_link(
                    _OUTPUT_EQ_OUTPUT_NAME, fallback, data=data
                )

    # Any other external device a channel is sent to can be left in passthrough
    # mode the same way (Game/Media pointed at the TV).
    if data is not None:
        extra = {channel_destination(c, data) for c in spatial_channels()}
        extra -= {_get_physical_out_game(), _get_physical_out_chat(), "", output_target}
        if extra:
            reset_stuck_sinks(data, extra)

    return results


def release_physical_output_links(data: list | None = None) -> int:
    """Cut the last hop into the headset's own physical output(s) (#180).

    Mirror of :func:`ensure_physical_output_links`, in the other direction:
    called once the whole graph has been idle long enough
    (:mod:`idle_detect`) to voluntarily let the physical ALSA sink go quiet,
    so its own suspend timeout — and the headset's hardware auto-off timer
    behind it — can engage. Everything upstream (loopbacks, EQ, HeSuVi) keeps
    running; :func:`ensure_spatial_eq_links` and
    :func:`ensure_physical_output_links` restore this hop exactly the way
    they already self-heal it, so nothing here needs to remember what was cut.

    Deliberately only the headset's own outputs
    (:func:`_get_physical_out_game`, :func:`_get_physical_out_chat`) — never
    a configured external destination (HDMI/TV/Bluetooth speaker): that
    device's power state is not ASM's to manage, and cutting it would silence
    audio nothing asked to have silenced.

    Returns the number of links destroyed.
    """
    from arctis_sound_manager.pw_utils import unlink_last_hop_into

    targets = {_get_physical_out_game(), _get_physical_out_chat()}
    return unlink_last_hop_into(targets, data=data)


def resolve_micro_input_source() -> str:
    """Return the source ``node.name`` that should feed the Sonar Micro EQ.

    Resolves the three shapes ``micro_input_source`` can take into a single
    answer: ``"__auto__"`` becomes the attached Arctis microphone, a concrete
    node name is returned as-is, and ``"__manual__"`` — along with auto mode
    with no headset attached — returns ``""``, meaning "ASM is not feeding the
    micro EQ". Callers that act on the mic chain (the capture-link enforcement
    below, the daemon claiming the default input) ask here first, so they can
    only ever agree about who owns the mic.
    """
    setting = _get_micro_input_source_setting()
    if setting == "__manual__":
        return ""
    if setting == "__auto__":
        return _get_physical_in()
    return setting


def ensure_micro_capture_link(data: list | None = None) -> bool:
    """Ensure the Sonar Micro EQ's capture is fed by the configured source.

    Issue #127: ``effect_input.sonar-micro-eq`` runs with
    ``node.autoconnect = false`` / ``state.restore-target = false`` (see
    :func:`generate_sonar_micro_conf`'s docstring), so WirePlumber never
    links or moves it — ASM must own this link, exactly like
    :func:`ensure_spatial_eq_links` already does for the EQ output side.
    Every micro EQ apply (config regen + filter-chain restart) recreates the
    capture node with nothing linked into it, and the watchdog calls this on
    every tick so a link stolen by a competing mic between applies is caught
    and repaired automatically.

    Issue #131: this used to unconditionally force the Arctis microphone,
    which fought any manual qpwgraph routing to a different mic. The source
    is now driven by the ``micro_input_source`` general setting:

    - ``"__auto__"`` (default, or unset/empty) — Arctis microphone, exactly
      the #127 behaviour, via :func:`_get_physical_in`.
    - ``"__manual__"`` — enforcement is skipped entirely (no link created,
      no stray link torn down), so a manual routing sticks.
    - anything else — treated as the ``node.name`` of the source to pin the
      capture to. If that source isn't in the graph yet, ``ensure_capture_link``
      returns False and the watchdog retries on the next tick.

    Thin wrapper around :func:`~arctis_sound_manager.pw_utils.ensure_capture_link`
    that resolves the configured mic input; see that function's docstring for
    why the stray-link teardown is scoped to the capture node's input side
    rather than the source's output side (the physical mic may legitimately
    feed other consumers — a recorder, OBS, …).

    Parameters
    ----------
    data:
        Optional pre-fetched ``pw-dump`` payload, so a caller that already
        fetched one this tick (e.g. the daemon's loopback watchdog) does not
        pay for a second ``pw-dump`` subprocess.

    Returns
    -------
    bool
        True when linked. False when in manual mode, no device is attached
        yet (nothing to link to — retry later), or the capture/source node
        is not yet in the graph (filter-chain starting/restarting).
    """
    from arctis_sound_manager.pw_utils import ensure_capture_link

    # "" covers both "user has taken manual control (qpwgraph, …), don't touch
    # the link" and "auto mode with no device attached" — either way there is
    # nothing to enforce, and the watchdog retries on the next tick.
    source = resolve_micro_input_source()
    if not source:
        return False
    return ensure_capture_link(source, _MICRO_CAPTURE_NAME, data=data)


# ── Config generator — HeSuVi 7.1 virtual surround ──────────────────────────


# ── Config generator — Streamer mode mix ─────────────────────────────────────


def generate_stream_mix_conf(output_path: Path | None = None) -> str:
    """Generate the Streamer mode filter-chain: five sources in, one stereo out.

    A ``pw-loopback`` with 8 capture channels and 2 playback channels does not
    downmix, it copies channel by channel, so the dialogue (FC) of a 7.1 game
    would be lost. Hence a filter-chain with builtin mixers: Game, Media and
    Aux each fold to stereo through the same ITU-R BS.775 submixers as
    :func:`_downmix_module` (LFE dropped), Chat goes straight in and the mono
    Mic is fanned out to both sides. ``mixL`` / ``mixR`` then sum the five
    with ``Gain 1..5`` = game, chat, media, aux, mic — the volume and mute of
    each, pushed live by :func:`~arctis_sound_manager.stream_mix.apply_stream_mix`.

    The capture side is ``Audio/Sink/Internal`` for the same reason the EQ
    nodes are: it is plumbing, not somewhere an application should pick. The
    playback side is an ``Audio/Source`` with ``node.autoconnect = false`` so
    WirePlumber never wires it to a sink; recorders link to a source
    themselves. ASM owns the inbound links (:func:`ensure_stream_mix_links`).
    """
    from arctis_sound_manager.stream_mix import (
        STREAM_CHANNELS, STREAM_MIX_INPUT_NODE, STREAM_MIX_OUTPUT_NODE,
        load_stream_mix, stream_gain,
    )

    if output_path is None:
        output_path = _CONF_DIR / _STREAM_MIX_CONF_NAME

    state = load_stream_mix()
    initial = {ch: stream_gain(state[ch]["volume"], state[ch]["muted"])
               for ch in STREAM_CHANNELS}

    I = "          "  # noqa: E741 — indentation constant
    nodes: list[str] = []
    links: list[str] = []

    def _copy(name: str) -> None:
        nodes.append(f"{I}{{ type = builtin  label = copy  name = {name} }}")

    # Game / Media / Aux: 8 copies -> fixed ITU submixers per side.
    for ch, prefix in (("game", "g"), ("media", "m"), ("aux", "a")):
        for pos in _HESUVI_CHANNELS:
            _copy(f"{prefix}{pos}")
        for side, sources in _DOWNMIX_GAINS.items():
            gains = "  ".join(f'"Gain {i}" = {g}' for i, (_, g) in enumerate(sources, start=1))
            nodes.append(f"{I}{{ type = builtin  label = mixer  name = {prefix}mix{side}  control = {{ {gains} }} }}")
            links += [f'{I}{{ output = "{prefix}{pos}:Out"  input = "{prefix}mix{side}:In {i}" }}'
                      for i, (pos, _) in enumerate(sources, start=1)]

    # Chat: stereo, straight to its side.
    for side in ("L", "R"):
        _copy(f"chat{side}")
    # Mic: one mono copy fanned out to both sides.
    _copy("mic")

    # Final mixers: slot order is the public contract (stream_mix.STREAM_CHANNELS).
    for side in ("L", "R"):
        gains = "  ".join(f'"Gain {slot}" = {initial[ch]:.6f}'
                          for slot, ch in enumerate(STREAM_CHANNELS, start=1))
        nodes.append(f"{I}{{ type = builtin  label = mixer  name = mix{side}  control = {{ {gains} }} }}")
        feeds = {"game": f"gmix{side}", "chat": f"chat{side}", "media": f"mmix{side}",
                 "aux": f"amix{side}", "mic": "mic"}
        links += [f'{I}{{ output = "{feeds[ch]}:Out"  input = "mix{side}:In {slot}" }}'
                  for slot, ch in enumerate(STREAM_CHANNELS, start=1)]

    # AUX0..AUX26 order: the n-th input of the graph is the n-th capture port.
    by_source = {
        "game":  [f'"g{p}:In"' for p in _HESUVI_CHANNELS],
        "chat":  ['"chatL:In"', '"chatR:In"'],
        "media": [f'"m{p}:In"' for p in _HESUVI_CHANNELS],
        "aux":   [f'"a{p}:In"' for p in _HESUVI_CHANNELS],
        "mic":   ['"mic:In"'],
    }
    inputs = [i for ch, _, _ in _STREAM_MIX_LAYOUT for i in by_source[ch]]
    assert len(inputs) == _STREAM_MIX_INPUTS

    device = device_state.get_channel_label() if _device_attached() else ""
    description = f"{device} Stream Mix" if device else "Arctis Stream Mix"
    positions = " ".join(f"AUX{n}" for n in range(_STREAM_MIX_INPUTS))

    nodes_text = "\n".join(nodes)
    links_text = "\n".join(links)
    inputs_text = " ".join(inputs)

    text = f"""\
# Auto-generated by Arctis Sound Manager — DO NOT EDIT
{_conf_version_header()}
# Streamer mode mix: Game, Chat, Media, Aux, Mic -> stereo Audio/Source
context.modules = [
  {{ name = libpipewire-module-filter-chain
    flags = [ nofail ]
    args = {{
      node.description = "{description}"
      media.name       = "{description}"
      filter.graph = {{
        nodes = [
{nodes_text}
        ]
        links = [
{links_text}
        ]
        inputs  = [ {inputs_text} ]
        outputs = [ "mixL:Out" "mixR:Out" ]
      }}
      capture.props = {{
        node.name          = "{STREAM_MIX_INPUT_NODE}"
        media.class        = Audio/Sink/Internal
        node.autoconnect   = false
        node.pause-on-idle = false
        node.linger        = true
        audio.channels     = {_STREAM_MIX_INPUTS}
        audio.position     = [ {positions} ]
      }}
      playback.props = {{
        node.name          = "{STREAM_MIX_OUTPUT_NODE}"
        node.description   = "{description}"
        media.class        = Audio/Source
        node.autoconnect   = false
        node.pause-on-idle = false
        node.linger        = true
        audio.channels     = 2
        audio.position     = [ FL FR ]
      }}
    }}
  }}
]
"""
    _write_conf(output_path, text)
    return text


def generate_hesuvi_conf(
    immersion_pct: int = 50,
    distance_pct: int = 50,
    output_path: Path | None = None,
    channel: str = "game",
) -> str:
    """Generate a dynamic HeSuVi 7.1 virtual surround PipeWire filter-chain config.

    Parameters
    ----------
    immersion_pct:
        0-100, maps linearly to 0.0-12.0 dB gain applied uniformly to all
        8 channels *before* the HRTF convolution via bq_highshelf nodes.
    distance_pct:
        0-100, maps linearly to 0.0-1.0 wet mix for the LADSPA plate reverb
        applied *after* the stereo mixers.
    output_path:
        Where to write the config.  Defaults to
        ``_CONF_DIR / _hesuvi_conf_name(channel)``.
    channel:
        ``"game"`` (default) writes the historical, un-suffixed chain
        (``effect_input/output.virtual-surround-7.1-hesuvi``,
        ``sink-virtual-surround-7.1-hesuvi.conf``) so an existing Game chain is
        byte-identical. ``"media"`` writes a parallel ``…-hesuvi-media`` chain
        so the two channels carry independent Immersion/Distance (issue #169).
        Both chains target the same physical GAME output.

    Volume Boost (issue #237): read internally via :func:`_hesuvi_boost_db`
    rather than taken as a parameter, from the same per-channel EQ state
    :func:`generate_sonar_eq_conf` already writes — so this chain's shape
    never depends on the Spatial Audio toggle itself, only on that state. See
    the "Output limiter" node comment below for why it needs compensating.

    Returns
    -------
    str
        The generated config text (also written to *output_path*).
    """
    if not _device_attached():
        _log.warning("Skipping HeSuVi config generation: no Arctis device attached.")
        return ""

    _hes_dest = channel_destination(channel)
    if output_path is None:
        output_path = _CONF_DIR / _hesuvi_conf_name(channel)
    if channel == "game":
        # Remove any static copy from pipewire.conf.d to avoid duplicate node name conflict.
        # install.sh places the static HeSuVi config there; ASM's dynamic version (here)
        # supersedes it when Sonar mode is active. Having both causes the game channel to
        # go silent because PipeWire and filter-chain both try to register the same node name.
        # Only the Game chain ever had a static counterpart — Media is ASM-only.
        _pw_static = _SINKS_CONF_DIR / "sink-virtual-surround-7.1-hesuvi.conf"
        if _pw_static.exists():
            _log.warning(
                "Removing duplicate HeSuVi config from pipewire.conf.d "
                "(superseded by filter-chain.conf.d version)"
            )
            _pw_static.unlink()

    immersion_pct = max(0, min(100, immersion_pct))
    distance_pct = max(0, min(100, distance_pct))

    immersion_db = immersion_pct / 100.0 * 12.0
    distance_wet = distance_pct / 100.0
    # Volume Boost (issue #237): the channel's own EQ conf already bakes this
    # into its "boost" node (see generate_sonar_eq_conf), upstream of this
    # whole HeSuVi chain. Read here only to compensate the limiter below —
    # this chain's *shape* stays independent of the Spatial Audio toggle.
    boost_db = _hesuvi_boost_db(channel)
    # Per-virtual-speaker gain (Sonar-style), read like Boost from the saved
    # state so callers never pass it. 0 dB everywhere = historical conf.
    channel_gains = _load_channel_gains(channel)

    if not _hesuvi_wanted(channel):
        # Spatial Audio explicitly off (#460): no convolver, or filter-chain
        # would keep convolving silence. The stereo downmix and the surround
        # levels live in this same conf and are what the EQ links into while
        # Spatial is off, so they stay; only the HRTF module is left out. The
        # header keeps the Immersion/Distance/Boost/gains segments so the
        # drift checks read the same fields, plus the marker that tells an
        # off conf from an on one (_hesuvi_conf_has_off_drift).
        _boost_seg = f"  |  Boost: {boost_db:.1f} dB" if boost_db > 0.01 else ""
        text = f"""\
# Auto-generated by Arctis Sound Manager — DO NOT EDIT
{_conf_version_header()}
# HeSuVi 7.1 Virtual Surround  |  Immersion: {immersion_pct}%  |  Distance: {distance_pct}%{_boost_seg}{_hesuvi_gains_segment(channel_gains)}  {_HESUVI_OFF_MARKER}
context.modules = [
{_downmix_module(channel, _hes_dest, None)}{_levels_module(channel, _hes_dest, None)}]
"""
        _write_conf(output_path, text)
        return text

    # ── Nodes ────────────────────────────────────────────────────────────
    node_lines: list[str] = []
    I = "                    "  # noqa: E741 — indentation constant

    # 1. Copy nodes
    node_lines.append(f"{I}# duplicate inputs")
    for ch in _HESUVI_CHANNELS:
        node_lines.append(f'{I}{{ type = builtin  label = copy  name = copy{ch} }}')

    # 2. Gain nodes (Immersion + per-channel gain — bq_highshelf between copy
    #    and convolvers). A 10 Hz high shelf is a broadband gain for audio.
    node_lines.append(f"{I}# immersion gain")
    for ch in _HESUVI_CHANNELS:
        ch_db = immersion_db + channel_gains[ch]
        node_lines.append(
            f'{I}{{ type = builtin  name = gain{ch}  label = bq_highshelf'
            f'  control = {{ Freq = 10  Q = 0.7071  Gain = {ch_db:.1f} }} }}'
        )

    # 3. Convolver nodes
    hrir_path = _HRIR_DEST  # ensure_hrir_materialized() guarantees this exists
    node_lines.append(f"{I}# apply hrir — HeSuVi 14-channel WAV")
    for conv_name, ch_idx in _HESUVI_CONVOLVERS:
        node_lines.append(
            f'{I}{{ type = builtin  label = convolver  name = {conv_name}'
            f'  config = {{ filename = "{hrir_path}" channel = {ch_idx:2d} }} }}'
        )

    # 4. Mixer nodes
    node_lines.append(f"{I}# stereo output mixers")
    node_lines.append(f"{I}{{ type = builtin  label = mixer  name = mixL }}")
    node_lines.append(f"{I}{{ type = builtin  label = mixer  name = mixR }}")

    # 5. Plate reverb nodes (Distance) — only if distance_pct > 0 and swh-plugins available
    _plate_ref = _ladspa_plugin_ref("plate_1423.so") if distance_pct > 0 else None
    use_plate = _plate_ref is not None
    if use_plate:
        node_lines.append(f"{I}# distance reverb (LADSPA plate — requires swh-plugins)")
        node_lines.append(
            f'{I}{{ type = ladspa  name = plate_L  plugin = {_plate_ref}  label = plate'
            f'  control = {{ "Reverb time" = 2.5  "Damping" = 0.5  "Dry/wet mix" = {distance_wet:.2f} }} }}'
        )
        node_lines.append(
            f'{I}{{ type = ladspa  name = plate_R  plugin = {_plate_ref}  label = plate'
            f'  control = {{ "Reverb time" = 2.5  "Damping" = 0.5  "Dry/wet mix" = {distance_wet:.2f} }} }}'
        )

    # 6. Output limiter (independent of Distance) — prevents hot HRIRs
    #    (e.g. Nahimic 3) from clipping on loud passages. The Immersion slider
    #    adds up to +12 dB broadband *before* the HRTF convolution, and each
    #    stereo mixer sums four convolvers, so peaks can exceed 0 dBFS with no
    #    headroom stage. A fast-lookahead limiter tames only those peaks while
    #    leaving quieter content untouched. Requires swh-plugins (same package
    #    as the plate reverb above); if absent, the chain is emitted without it
    #    — graceful fallback, exactly like the reverb. _ladspa_plugin_ref stages
    #    the plugin into ~/.ladspa so it also loads on the host under Distrobox
    #    (issue #100).
    #
    #    Issue #237: this limiter's 0.1s release makes it a de-facto permanent
    #    compressor on Immersion-heavy content, not just an occasional
    #    clipping guard — it reabsorbs Volume Boost's upstream gain about as
    #    fast as the EQ's "boost" node (see generate_sonar_eq_conf) adds it,
    #    silently capping every channel with Spatial Audio on at this fixed
    #    -1 dBFS ceiling regardless of how far the user raises Boost. Fix:
    #    the limiter's "Input gain (dB)" cancels Boost out (so it engages on
    #    exactly the same programme it always has — the anti-clip protection
    #    is unchanged), and a pair of boostL/boostR nodes re-applies that same
    #    gain *after* the ceiling, so Boost has the same audible effect here
    #    that it already has with Spatial Audio off. Emitted only when
    #    boost_db is actually non-zero, so every existing install's Game/Media
    #    chain — Boost defaults to 0 — stays byte-identical.
    _limiter_ref = _ladspa_plugin_ref("fast_lookahead_limiter_1913.so")
    use_limiter = _limiter_ref is not None
    use_boost_makeup = use_limiter and boost_db > 0.01
    if use_limiter:
        # -0.0 (Python formats -boost_db as "-0.0" when boost_db is exactly
        # 0.0) would break byte-identity with every conf already on disk —
        # only negate once make-up is actually in play.
        _limiter_input_gain = -boost_db if use_boost_makeup else 0.0
        node_lines.append(f"{I}# output limiter (LADSPA fast lookahead — requires swh-plugins)")
        node_lines.append(
            f'{I}{{ type = ladspa  name = limiter  plugin = {_limiter_ref}  label = fastLookaheadLimiter'
            f'  control = {{ "Input gain (dB)" = {_limiter_input_gain:.1f}  "Limit (dB)" = -1.0  "Release time (s)" = 0.1 }} }}'
        )
    if use_boost_makeup:
        node_lines.append(f"{I}# Volume Boost make-up gain, reapplied after the limiter (issue #237)")
        node_lines.append(
            f'{I}{{ type = builtin  name = boostL  label = bq_highshelf'
            f'  control = {{ Freq = 10.0  Q = 0.7071  Gain = {boost_db:.1f} }} }}'
        )
        node_lines.append(
            f'{I}{{ type = builtin  name = boostR  label = bq_highshelf'
            f'  control = {{ Freq = 10.0  Q = 0.7071  Gain = {boost_db:.1f} }} }}'
        )

    # ── Links ────────────────────────────────────────────────────────────
    link_lines: list[str] = []
    L = "                    "  # indentation constant

    # copy → gain links
    link_lines.append(f"{L}# copy → gain")
    for ch in _HESUVI_CHANNELS:
        link_lines.append(f'{L}{{ output = "copy{ch}:Out"  input = "gain{ch}:In" }}')

    # gain → convolver links
    link_lines.append(f"{L}# gain → convolvers")
    for ch, conv_list in _HESUVI_COPY_CONV_LINKS:
        for conv in conv_list:
            link_lines.append(
                f'{L}{{ output = "gain{ch}:Out"  input = "{conv}:In" }}'
            )

    # convolver → mixer links
    link_lines.append(f"{L}# convolvers → mixers")
    for conv_name, mixer, idx in _HESUVI_CONV_MIX_LINKS:
        link_lines.append(
            f'{L}{{ output = "{conv_name}:Out"  input = "{mixer}:In {idx}" }}'
        )

    if use_plate:
        # mixer → plate reverb links
        link_lines.append(f"{L}# mixers → plate reverb")
        link_lines.append(f'{L}{{ output = "mixL:Out"  input = "plate_L:Input" }}')
        link_lines.append(f'{L}{{ output = "mixR:Out"  input = "plate_R:Input" }}')

    # Final stereo pair feeding the sink: plate reverb outputs when reverb is
    # active, otherwise the raw stereo mixers.
    pre_out_l, pre_out_r = (
        ("plate_L:Left output", "plate_R:Right output")
        if use_plate else
        ("mixL:Out", "mixR:Out")
    )

    if use_limiter:
        link_lines.append(f"{L}# -> output limiter")
        link_lines.append(f'{L}{{ output = "{pre_out_l}"  input = "limiter:Input 1" }}')
        link_lines.append(f'{L}{{ output = "{pre_out_r}"  input = "limiter:Input 2" }}')
        out_l, out_r = "limiter:Output 1", "limiter:Output 2"
    else:
        out_l, out_r = pre_out_l, pre_out_r

    if use_boost_makeup:
        link_lines.append(f"{L}# limiter -> Volume Boost make-up gain")
        link_lines.append(f'{L}{{ output = "{out_l}"  input = "boostL:In" }}')
        link_lines.append(f'{L}{{ output = "{out_r}"  input = "boostR:In" }}')
        out_l, out_r = "boostL:Out", "boostR:Out"

    nodes_text = "\n".join(node_lines)
    links_text = "\n".join(link_lines)
    outputs_line = f'        outputs = [ "{out_l}" "{out_r}" ]'

    # Per-channel identity (issue #169). Game keeps the historical names so its
    # chain is byte-identical to pre-#169 installs; Media gets the -media suffix.
    _in_node = _hesuvi_input_node(channel)
    _out_node = _hesuvi_output_node(channel)
    _sink_desc = (
        "Virtual Surround Sink"
        if channel == "game"
        else f"Virtual Surround Sink ({channel.capitalize()})"
    )

    # All passive HeSuVi chains (Game, Media, Aux) need node.pause-on-idle =
    # false so the convolver stays warm across stream gaps; without it,
    # WirePlumber suspends the chain after a few seconds of silence and audio
    # disappears until something else wakes it (issue #223, issue #NNN).  Game
    # was not included in the original #223 fix because the report only
    # covered track-change pops in Media, but the underlying suspension logic
    # applies equally to every passive chain (see also the EQ generator).
    _pause_on_idle_line = (
        '        node.pause-on-idle = false\n'
    ) if channel != "output" else ''

    # Tracks boost_db itself, not use_boost_makeup: even without a limiter
    # (no swh-plugins) the header must still reflect the current boost, or
    # _hesuvi_conf_has_boost_drift would see permanent drift and regenerate
    # this conf on every reconciliation tick for no reason — there are no
    # make-up nodes to add in that case, just nothing to compensate for.
    # Absent segment reads as "baked with boost 0", matching every conf on
    # disk before this fix (issue #237).
    _boost_header_segment = f"  |  Boost: {boost_db:.1f} dB" if boost_db > 0.01 else ""
    # Speakers mode carries the speaker levels in the downmix; the marker lets
    # the drift check see a mode or on/off change that moved them.
    _dm_gains = _speaker_mode_gains(channel)
    _speakers_segment = "  |  Speakers" if _dm_gains else ""
    _lvl_gains = _passthrough_level_gains(channel)
    if _lvl_gains:
        _speakers_segment += "  |  Levels"

    text = f"""\
# Auto-generated by Arctis Sound Manager — DO NOT EDIT
{_conf_version_header()}
# HeSuVi 7.1 Virtual Surround  |  Immersion: {immersion_pct}%  |  Distance: {distance_pct}%{_boost_header_segment}{_hesuvi_gains_segment(channel_gains)}{_speakers_segment}
context.modules = [
  {{ name = libpipewire-module-filter-chain
    flags = [ nofail ]
    args = {{
      node.description = "{_sink_desc}"
      media.name       = "{_sink_desc}"
      filter.graph = {{
        nodes = [
{nodes_text}
        ]
        links = [
{links_text}
        ]
        inputs  = [ "copyFL:In" "copyFR:In" "copyFC:In" "copyLFE:In" "copyRL:In" "copyRR:In" "copySL:In" "copySR:In" ]
{outputs_line}
      }}
      capture.props = {{
        node.name      = "{_in_node}"
        media.class    = Audio/Sink/Internal
        audio.channels = 8
        audio.position = [ FL FR FC LFE RL RR SL SR ]
      }}
      playback.props = {{
        node.name          = "{_out_node}"
        node.target        = "{_hes_dest}"
        target.object      = "{_hes_dest}"
        node.dont-fallback = true
        node.linger        = true
{_pause_on_idle_line}        audio.channels     = 2
        audio.position     = [ FL FR ]
      }}
    }}
  }}
{_downmix_module(channel, _hes_dest, _dm_gains)}{_levels_module(channel, _hes_dest, _lvl_gains)}]
"""

    _write_conf(output_path, text)
    return text
