# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later
"""What a remote control needs from ASM, without its window.

The Steam Deck's Game Mode has no tray and no desktop window, so the Decky
plugin drives ASM through ``asm-cli``; so can a keyboard shortcut, Waybar or a
Stream Deck. Everything here used to be reachable only from the GUI: applying
a Sonar EQ preset, sending an app to a channel, repairing the audio.

Nothing is imported from Qt at module level. Applying a preset reuses the
GUI's own worker (the one code path that knows how to apply an EQ without a
filter-chain restart when it can), run synchronously in the caller's thread.
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

# Sonar channels that carry an EQ preset, in the order the mixer shows them.
PRESET_CHANNELS = ("game", "chat", "media", "aux", "micro", "output")


class RemoteError(Exception):
    """Something the caller asked for that cannot be done (bad name, wrong mode)."""


# ── EQ presets ───────────────────────────────────────────────────────────────

def _eq_mode() -> str:
    from pathlib import Path
    f = Path.home() / ".config" / "arctis_manager" / ".eq_mode"
    try:
        return f.read_text().strip() or "custom"
    except OSError:
        return "custom"


def presets_state() -> dict:
    """``{"mode": "sonar"|"custom", "channels": {channel: {"active", "favorites"}}}``.

    Favorites are what the tray menu offers (the user's own short list); the
    full catalogue runs to hundreds of names per channel, useless on a
    handheld's quick menu.
    """
    from arctis_sound_manager.gui.sonar_page import _active_preset_name, _load_favorites
    channels = {}
    for ch in PRESET_CHANNELS:
        channels[ch] = {
            "active": _active_preset_name(ch),
            "favorites": [n for n in _load_favorites(ch) if n],
        }
    return {"mode": _eq_mode(), "channels": channels}


def apply_preset(channel: str, name: str) -> None:
    """Apply Sonar preset *name* on *channel*, as picking it in the tray does.

    Blocks until it is applied (a second or two when the filter-chain must
    restart). Raises RemoteError for an unknown channel or preset, or when the
    equalizer is not in Sonar mode.
    """
    if channel not in PRESET_CHANNELS:
        raise RemoteError(f"unknown channel {channel!r} — pick one of: {', '.join(PRESET_CHANNELS)}")
    if _eq_mode() != "sonar":
        raise RemoteError("the equalizer is not in Sonar mode — switch it in ASM first")

    from arctis_sound_manager.gui.sonar_page import (
        _ApplyWorker,
        _list_presets,
        _load_macro,
        _parse_preset,
        _set_active_preset,
        apply_preset_spatial_tuning,
    )
    path = _list_presets(channel).get(name)
    if path is None:
        raise RemoteError(f"no preset named {name!r} for channel {channel!r}")
    bands = _parse_preset(path)
    macro = _load_macro(channel)
    _set_active_preset(channel, name)

    try:
        if apply_preset_spatial_tuning(channel, name):
            _call_daemon_spatial()
    except Exception as exc:  # noqa: BLE001 — the EQ still applies without it
        logger.warning("Spatial tuning for preset %r not applied: %s", name, exc)

    worker = _ApplyWorker(channel, bands, macro.get("basses", 0.0),
                          macro.get("voix", 0.0), macro.get("aigus", 0.0))
    results: list[bool] = []
    from PySide6.QtCore import Qt
    worker.done.connect(results.append, Qt.ConnectionType.DirectConnection)
    worker.run()            # in this thread: no event loop to hand it to
    if not (results and results[0]):
        raise RemoteError(f"preset {name!r} could not be applied on {channel!r} (see the logs)")


def _call_daemon_spatial() -> None:
    import asyncio

    from arctis_sound_manager.gui.dbus_wrapper import DbusWrapper
    asyncio.run(DbusWrapper._apply_spatial_audio_async())


# ── App routing ──────────────────────────────────────────────────────────────

def _channel_of(sink_name: str, channels: dict[str, str]) -> str | None:
    for ch, node in channels.items():
        if sink_name == node:
            return ch
    return None


def _is_own_stream(props: dict) -> bool:
    """ASM's own loopbacks and filter streams: not apps a user routes."""
    node = props.get("node.name", "") or ""
    return (not props.get("application.name")
            or node.startswith(("Arctis_", "effect_", "asm"))
            or props.get("application.name") in ("pw-loopback", "Arctis Sound Manager"))


def list_streams() -> list[dict]:
    """The apps playing now: ``{"app", "key", "channel", "saved"}`` each.

    *key* is what routing_overrides.json is keyed on (app_override_key);
    *channel* is the ASM channel the stream sits on, None when it is
    elsewhere; *saved* is the channel the router enforces for it, if any.
    One entry per app, however many streams it has open.
    """
    import pulsectl

    from arctis_sound_manager.channel_control import CHANNELS
    from arctis_sound_manager.pw_utils import app_override_key
    from arctis_sound_manager.scripts.video_router import load_overrides

    overrides = load_overrides()
    out: dict[str, dict] = {}
    with pulsectl.Pulse("asm-remote") as pulse:
        sink_names = {s.index: s.name for s in pulse.sink_list()}
        for si in pulse.sink_input_list():
            props = si.proplist
            if _is_own_stream(props):
                continue
            app = props.get("application.name", "")
            key = app_override_key(app, props.get("application.process.binary", ""))
            if key in out:
                continue
            saved = overrides.get(key, overrides.get(app))
            out[key] = {
                "app": app,
                "key": key,
                "channel": _channel_of(sink_names.get(si.sink, ""), CHANNELS),
                "saved": _channel_of(saved, CHANNELS) if isinstance(saved, str) else None,
            }
    return list(out.values())


def route(app: str, channel: str) -> int:
    """Send *app* (its name or its override key) to *channel* and remember it,
    as dragging it onto that card does. Returns how many streams moved now;
    0 is fine — the router applies the saved choice when the app plays."""
    import pulsectl

    from arctis_sound_manager.channel_control import CHANNELS
    from arctis_sound_manager.gamepad import asks_for_gamepad
    from arctis_sound_manager.pw_utils import app_override_key
    from arctis_sound_manager.scripts.video_router import load_overrides, save_overrides

    target_name = CHANNELS.get(channel)
    if target_name is None:
        raise RemoteError(f"unknown channel {channel!r} — pick one of: {', '.join(CHANNELS)}")

    moved = 0
    key = app
    with pulsectl.Pulse("asm-remote") as pulse:
        sinks = pulse.sink_list()
        target = next((s for s in sinks if s.name == target_name), None)
        for si in pulse.sink_input_list():
            props = si.proplist
            if _is_own_stream(props) or asks_for_gamepad(props, sinks):
                continue
            name = props.get("application.name", "")
            si_key = app_override_key(name, props.get("application.process.binary", ""))
            if app not in (name, si_key):
                continue
            key = si_key
            if target is not None and si.sink != target.index:
                pulse.sink_input_move(si.index, target.index)
                moved += 1
    overrides = load_overrides()
    overrides[key] = target_name
    save_overrides(overrides)
    return moved


# ── Audio repair ─────────────────────────────────────────────────────────────

def repair_audio() -> dict:
    """Ask the daemon to restart filter-chain then WirePlumber (never PipeWire),
    as the health strip's Repair button does. ``{"ok", "steps", "error"}``."""
    from arctis_sound_manager.gui.dbus_wrapper import call_status_method
    result = call_status_method("RepairAudio", timeout=40.0)
    if result is None:
        return {"ok": False, "steps": [], "error": "the ASM daemon is not answering"}
    return result


# ── Profiles ─────────────────────────────────────────────────────────────────

def profiles_state() -> dict:
    """``{"active", "profiles": [names], "output": {"key", "label"} | None,
    "auto": output_profiles config}``."""
    from arctis_sound_manager import output_profiles as op
    from arctis_sound_manager.profile_manager import Profile, active_profile_name
    out = op.current_output()
    return {
        "active": active_profile_name(),
        "profiles": [p.name for p in Profile.list_all()],
        "output": {"key": out[0], "label": out[1]} if out else None,
        "auto": op.load_config(),
    }


def automatic_subset(profile, *, include_volumes: bool, game_running: bool):
    """What an automatic (output change) apply restores: no per-channel
    output devices, no DAC/OLED, no visible cards; volumes only if wanted;
    and not the Game channel's preset while a game's own preset holds it."""
    from dataclasses import replace
    presets = dict(profile.presets)
    macros = dict(profile.macros)
    if game_running:
        presets.pop("game", None)
        macros.pop("game", None)
    return replace(profile, presets=presets, macros=macros,
                   volumes=dict(profile.volumes) if include_volumes else {},
                   output_devices={}, dac={}, channels={})


def apply_profile(name: str, *, auto: bool = False) -> None:
    """Apply profile *name* as clicking it does, EQ included. *auto*: the
    lighter apply of an output change (see :func:`automatic_subset`)."""
    from arctis_sound_manager import profile_manager as pm
    profile = next((p for p in pm.Profile.list_all() if p.name == name), None)
    if profile is None:
        raise RemoteError(f"no profile named {name!r}")
    if auto:
        from arctis_sound_manager import game_preset_runner, game_presets
        from arctis_sound_manager import output_profiles as op
        game_running = game_presets.is_enabled() and bool(game_preset_runner.read_state().get("game"))
        profile = automatic_subset(profile, include_volumes=op.load_config()["include_volumes"],
                                   game_running=game_running)
    mode_before = pm._current_eq_mode()
    pm.apply_profile(profile)
    from arctis_sound_manager.gui.dbus_wrapper import DbusWrapper
    if pm._current_eq_mode() != mode_before:
        DbusWrapper.recreate_loopbacks_sync()
    if pm._current_eq_mode() == "sonar":
        # The window's own path: one filter-chain restart for every channel.
        from arctis_sound_manager.gui.sonar_page import _ApplyAllWorker
        _ApplyAllWorker().run()
