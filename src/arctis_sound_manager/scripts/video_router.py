#!/usr/bin/env python3
# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""
Apply manual routing overrides for audio streams.
Respects manual overrides written by the GUI (routing_overrides.json).
Detects manual moves done in KDE and saves them as persistent overrides.
"""
import asyncio
import json
import logging
import os
import sys
import threading
import time
from pathlib import Path

import pulsectl

from arctis_sound_manager import audio_reconfig, gamepad, singleton
from arctis_sound_manager.constants import (DBUS_BUS_NAME,
                                            DBUS_STATUS_INTERFACE_NAME,
                                            DBUS_STATUS_OBJECT_PATH)
from arctis_sound_manager.power_status import HeadsetPower, extract_power_status
from arctis_sound_manager.external_output import (OUTPUT_EQ_SINK,
                                                  load_output_passthrough,
                                                  passthrough_sink_name)
from arctis_sound_manager.pw_utils import (app_override_key, get_native_streams,
                                           is_asm_internal_stream, move_native_stream,
                                           release_freed_heap, resolve_device_name,
                                           sink_candidates)

from arctis_sound_manager.log_setup import configure_logging
from arctis_sound_manager.watch.counters import note_event
configure_logging(default=logging.INFO, fmt="[%(levelname)s] %(message)s")
log = logging.getLogger("video_router")

# Wake up on PulseAudio events; fall back to periodic check for native PW streams
EVENT_TIMEOUT    = 5.0   # seconds to wait for a PA event before forced re-check
EVENT_DEBOUNCE   = 0.15  # seconds to let rapid event bursts settle
NATIVE_INTERVAL  = 5.0   # seconds between pw-dump calls (expensive subprocess)
OVERRIDES_FILE = Path.home() / ".config" / "arctis_manager" / "routing_overrides.json"

# Arctis virtual sinks the router repatriates from when the headset is off,
# and treats interchangeably wherever "is this app on an Arctis channel?" is
# asked. Arctis_Media used to be missing here (only Game/Chat were listed),
# which made repatriation asymmetric between channels.
ARCTIS_VIRTUAL_SINKS = {"Arctis_Game", "Arctis_Chat", "Arctis_Media", "effect_input.sonar"}

def _is_asm_channel(sink_name: str) -> bool:
    """True when *sink_name* is one of ASM's channels, not the hardware.

    Sitting on the headset's own sink is not the same as sitting on a
    channel. A stream there gets no EQ, no per-channel volume, no ChatMix
    and never appears in the mixer, because it never enters ASM's graph at
    all. It is also where a stream lands by default whenever the system
    default sink is the headset itself, so it carries no intent: it is
    where audio goes when nobody has decided anything.

    The two are easy to conflate because the hardware sink is named
    ``alsa_output.usb-SteelSeries_Arctis_Nova_Pro_Wireless-00.analog-stereo``
    — it contains ``Arctis_``, so a fragment test written to mean "is this
    app on one of our channels?" answers yes for the bare device. That is
    what left applications stranded on the hardware, outside every channel
    and absent from the mixer (reported on Discord by autune). The
    distinction already existed as :func:`_is_physical_arctis`; this is the
    same rule, stated from the other side.
    """
    if not sink_name or _is_physical_arctis(sink_name):
        return False
    return (any(k in sink_name for k in ARCTIS_VIRTUAL_SINKS)
            or sink_name.startswith("effect_input."))

# D-Bus query for the daemon's headset power status (fix for the sovereignty
# bug: routing decisions must key off online/offline, not off the current
# default sink). Cached briefly so the router doesn't hit D-Bus every tick;
# any failure (daemon down, no reply, malformed payload) resolves to UNKNOWN,
# and callers must treat UNKNOWN as "do not touch routing" (R3 fail-safe).
#
# The session-bus connection is kept open for the life of the process and
# reused across ticks, instead of connecting and disconnecting on every query
# (~11 times a minute). Each connect/disconnect is visible on the session bus
# to every other client and costs a new socket and auth round-trip; it is the
# same defect family as #469 (PulseAudio connections opened every few seconds).
# dbus_next's aio bus is bound to the event loop it was created on, so the
# router also keeps one private long-lived loop (never installed as the
# thread's current loop). The bus is dropped, to be re-created lazily on the
# next query, whenever it is found disconnected or a call fails or times out.
_POWER_DBUS_TIMEOUT = 2.0   # seconds
_POWER_CACHE_TTL    = 3.0   # seconds
_power_cache: tuple[float, HeadsetPower] = (0.0, HeadsetPower.UNKNOWN)

_power_lock = threading.Lock()
_power_loop: "asyncio.AbstractEventLoop | None" = None
_power_bus = None


def _drop_power_bus() -> None:
    """Forget the shared bus, disconnecting it best-effort."""
    global _power_bus
    bus, _power_bus = _power_bus, None
    if bus is not None:
        try:
            bus.disconnect()
        except Exception:  # noqa: BLE001 — already broken, nothing to save
            pass


def close_headset_power_bus() -> None:
    """Disconnect the shared bus and close its private loop (router shutdown)."""
    global _power_loop
    with _power_lock:
        _drop_power_bus()
        loop, _power_loop = _power_loop, None
        if loop is not None:
            try:
                loop.close()
            except Exception:  # noqa: BLE001
                pass


async def _fetch_headset_power_async() -> HeadsetPower:
    global _power_bus
    from dbus_next.aio.message_bus import MessageBus
    from dbus_next.constants import MessageType
    from dbus_next.message import Message

    if _power_bus is None or not getattr(_power_bus, "connected", False):
        _drop_power_bus()
        _power_bus = await MessageBus().connect()
    reply = await _power_bus.call(Message(
        destination=DBUS_BUS_NAME,
        path=DBUS_STATUS_OBJECT_PATH,
        interface=DBUS_STATUS_INTERFACE_NAME,
        member='GetStatus',
        message_type=MessageType.METHOD_CALL,
    ))
    if reply is None or reply.message_type == MessageType.ERROR:
        # The daemon answered (or not) over a healthy connection: keep it.
        return HeadsetPower.UNKNOWN
    return extract_power_status(json.loads(reply.body[0]) or {})


def get_headset_power(force: bool = False) -> HeadsetPower:
    """Query the daemon's headset power status, short-cached.

    Synchronous wrapper around the async dbus_next call, since the router's
    main loop is a plain blocking pulsectl loop, not asyncio. Guarded by an
    overall timeout so an unreachable daemon (D-Bus muet) cannot stall the
    router — it just resolves to UNKNOWN for that tick (R3 fail-safe). Runs on
    a private long-lived loop over one persistent bus connection.
    """
    global _power_cache, _power_loop
    now = time.monotonic()
    cached_at, cached_value = _power_cache
    if not force and (now - cached_at) < _POWER_CACHE_TTL:
        return cached_value

    with _power_lock:
        try:
            if _power_loop is None or _power_loop.is_closed():
                _power_loop = asyncio.new_event_loop()
            power = _power_loop.run_until_complete(
                asyncio.wait_for(_fetch_headset_power_async(),
                                 timeout=_POWER_DBUS_TIMEOUT))
        except Exception as e:
            log.debug("Could not query headset power status: %s", e)
            _drop_power_bus()
            power = HeadsetPower.UNKNOWN

    _power_cache = (now, power)
    return power


# The virtual sink each channel's applications sit on. Defined here because
# the internal-node remap below is derived from it rather than hand-listed.
_CHANNEL_SINKS = {"game": "Arctis_Game", "chat": "Arctis_Chat",
                  "media": "Arctis_Media"}


# effect_input sinks are internal filter-chain nodes — apps should never
# target them directly. When one is seen as a manual move, save the channel
# the user actually meant, not the internal node.
#
# Derived rather than listed: the hand-written table only ever covered game
# and chat, so a manual move onto Media's EQ, Media's HeSuVi stage, the Output
# EQ or the micro EQ was saved verbatim — which is how effect_input.* values
# got into routing_overrides.json in the first place, the entries the prune
# below then has to clean up. The comment said "never save effect_input
# sinks"; the table only made that true for two of them.
_INTERNAL_SINK_REMAP = {
    **{f"effect_input.sonar-{channel}-eq": sink
       for channel, sink in _CHANNEL_SINKS.items()},
    # Each channel's HeSuVi stage sits downstream of its own channel sink.
    "effect_input.virtual-surround-7.1-hesuvi": "Arctis_Game",
    "effect_input.virtual-surround-7.1-hesuvi-media": "Arctis_Media",
}

# Internal nodes with no application-facing equivalent: the Output channel
# feeds an external device rather than a channel apps sit on, and the micro EQ
# is a capture node, not a sink. There is no honest override to save for
# either, so a manual move onto one is not recorded at all — better than
# inventing a target the user never chose.
_INTERNAL_SINKS_NOT_SAVEABLE = frozenset({
    "effect_input.sonar-output-eq",
    "effect_input.sonar-micro-eq",
})


def _override_target(sink_name: str) -> str | None:
    """The value to save for a manual move onto *sink_name*, or None.

    None means "do not record this move". A foreign ``effect_input.*`` — a
    filter-chain the user runs themselves — is returned unchanged: it is a
    legitimate destination, and the prune above keeps it for as long as it is
    in the graph.
    """
    if sink_name in _INTERNAL_SINKS_NOT_SAVEABLE:
        return None
    return _INTERNAL_SINK_REMAP.get(sink_name, sink_name)

# Auto-routing: binaries that indicate a game (wine/proton/gamescope)
_GAME_BINARIES = {"wine64-preloader", "wine-preloader", "wine", "wine64",
                   "proton", "gamescope", "reaper"}

# Auto-routing: known browser application names → Media channel
_BROWSER_APPS = {"Firefox", "Chromium", "Google Chrome", "Brave", "Vivaldi",
                 "Opera", "Microsoft Edge", "Zen Browser", "LibreWolf",
                 "Waterfox", "Tor Browser", "Floorp", "Mullvad Browser",
                 "Thorium", "Chrome", "Ungoogled Chromium"}

# Known VoIP / chat apps → Chat channel
_CHAT_APPS = {"WEBRTC VoiceEngine", "Discord", "TeamSpeak", "Mumble",
              "Element", "Signal"}


def _pid_launched_by_steam(pid: str) -> bool:
    """True if process *pid* was started by Steam as a game.

    Steam sets SteamGameId in the environment of everything it launches,
    native or Proton, and of non-Steam shortcuts too; the client itself does
    not carry it. That covers native Linux games such as TF2 (tf_linux64),
    which _GAME_BINARIES cannot know and which used to land on the default
    channel (Media) every time (discussion #265).

    Not cached: a one-off unreadable /proc (permissions, an exec transition) or
    a reused PID must not suppress detection for the router's whole lifetime.
    The auto-route pass retries on its next 5 s tick.
    """
    try:
        with open(f"/proc/{int(pid)}/environ", "rb") as f:
            env = f.read().split(b"\0")
    except (OSError, ValueError) as exc:
        log.debug("Steam launch detection: cannot read /proc/%s/environ: %r", pid, exc)
        return False
    for entry in env:
        if entry.startswith(b"SteamGameId="):
            value = entry.partition(b"=")[2].strip()
            return bool(value) and value != b"0"
    return False


def _auto_route(app: str, proplist: dict) -> str | None:
    """Return an Arctis sink name for an app based on heuristics, or None."""
    binary = proplist.get("application.process.binary", "")
    if binary in _GAME_BINARIES:
        return "Arctis_Game"
    if app in _BROWSER_APPS:
        return "Arctis_Media"
    if app in _CHAT_APPS:
        return "Arctis_Chat"
    # After the browser/chat names, so a browser or Discord started from
    # Steam keeps its own channel.
    pid = proplist.get("pipewire.sec.pid") or proplist.get("application.process.id")
    if pid and _pid_launched_by_steam(str(pid)):
        return "Arctis_Game"
    return None

# Overrides belong to the app. Placement and passthrough belong to individual
# streams: moving one must not look like a manual move of its sibling. Include
# the API because a PA sink-input index can coincide with a native node id,
# and object.serial when available because an id can be reused between ticks.
_StreamKey = tuple[str, int, str, str]
_pa_placed: dict[_StreamKey, int] = {}
# The last ASM channel (Arctis_Game / _Chat / _Media) each app was seen on,
# by NAME: a replug recreates the channels with new indices and parks the
# stream on the raw headset sink, so _pa_placed's index cannot say where it
# belongs any more. Never cleared on headset-off: it is the memory the replug
# needs (#353).
_last_channel: dict[str, str] = {}

# The sink-input indices present at the previous tick. A stream that was not
# there yet has never been placed by anyone: Wine games (Warframe and its
# launcher) close their stream and open a new one seconds after starting, and
# the new one lands wherever WirePlumber or Wine puts it. Read against the
# app's tracked placement it looked exactly like the user moving it, so the
# accidental channel was saved over the user's choice at every launch (#458).
_pa_seen_streams: set[int] = set()

# Same for native PipeWire streams (sink node name), same keying.
_native_placed: dict[_StreamKey, str] = {}

# The target last written for each native stream. A stream that is
# not linked to anything (idle, paused, stopped) shows no sink at all, so it
# never looks "already there": the override pass used to write the same
# target.node again every 5 s, for the whole session (#349).
_native_targeted: dict[_StreamKey, str] = {}

# Anti-flap guard (issue #102): WirePlumber can bounce a stream between the
# Arctis virtual sinks (Game<->Chat<->Media). Those induced moves must not be
# saved as user overrides. If the same app changes target >= _FLAP_THRESHOLD
# times within _FLAP_WINDOW seconds, treat the move as WirePlumber-induced.
# 30 s window: the native-PW path is only polled every NATIVE_INTERVAL (5 s),
# so a shorter window could never accumulate 3 detections there.
_FLAP_WINDOW = 30.0     # seconds
_FLAP_THRESHOLD = 3     # detected moves within the window
_move_times: dict[str, list[float]] = {}


def _is_flapping(app: str, now: float | None = None) -> bool:
    """Record a detected external move for *app*; True when it exceeds the
    anti-flap threshold (WirePlumber-induced — do not save an override)."""
    if now is None:
        now = time.monotonic()
    times = [t for t in _move_times.get(app, []) if now - t < _FLAP_WINDOW]
    times.append(now)
    _move_times[app] = times
    return len(times) >= _FLAP_THRESHOLD


# Stability gate (issue #102, residual gap): _FLAP_THRESHOLD only catches a
# move once it has recurred >= 3 times within _FLAP_WINDOW, so the first one
# or two WirePlumber-induced flips in a burst used to be saved as overrides
# immediately, before the anti-flap guard had a chance to arm. A detected
# move is now only persisted once it has remained on the same target for
# _STABILITY_DELAY seconds without being displaced again.
_STABILITY_DELAY = 2.0  # seconds
_pending_moves: dict[str | _StreamKey, tuple[str, float]] = {}


def _confirm_manual_move(
    key: str, app: str, save_name: str, overrides: dict, now: float | None = None,
    *, stream: _StreamKey | None = None,
) -> bool:
    """Handle a detected drift of *app* away from its last known placement.

    Returns True when the caller should treat *key*'s tracked placement as
    settled at the new sink — either because the override was just written,
    or because the move was classified as noise (WirePlumber restoring its
    own preference, or flapping) and should not be re-evaluated every tick.
    Returns False when the move is still an unconfirmed candidate: the
    caller must leave its placement tracking untouched so the discrepancy is
    detected again on the next tick and re-checked for stability.
    """
    if now is None:
        now = time.monotonic()
    candidate = stream or key

    # ASM is rebuilding the audio graph right now (EQ change, profile switch,
    # Sonar toggle, "restart the audio engine"). The Arctis_* sinks go away for
    # several seconds and PipeWire parks whatever was on them elsewhere, which
    # looks exactly like a deliberate move and comfortably outlasts
    # _STABILITY_DELAY. Persisting it overwrote the user's channel with the
    # accident, and the reapply pass that follows the restart then enforced the
    # wrong channel for good: a momentary flicker turned into a permanent
    # reassignment. Drop the candidate rather than hold it, so the stability
    # timer restarts from zero once the window closes and a move the user
    # really did make during it still lands on the next tick.
    if audio_reconfig.in_progress():
        log.debug(
            "Audio reconfiguration in progress: ignoring move of '%s' -> %s",
            app, save_name,
        )
        _pending_moves.pop(candidate, None)
        return False

    pending = _pending_moves.get(candidate)
    if pending is not None and pending[0] == save_name:
        # Same candidate as the previous tick(s) — not a new move, just
        # check whether it has now been stable long enough to persist.
        if now - pending[1] >= _STABILITY_DELAY:
            if _is_physical_arctis(save_name):
                # Back onto the headset from a pin elsewhere (see below): the
                # pin is what the user just undid. Forget it rather than pin
                # the raw device — the normal pass then puts the app on a
                # channel, as for any app with no saved choice.
                log.info("Manual move detected: '%s' back to the headset "
                         "(dropping override)", app)
                overrides.pop(key, None)
                if app != key:
                    overrides.pop(app, None)
                save_overrides(overrides)
                _pending_moves.pop(candidate, None)
                return True
            log.info("Manual move detected: '%s' -> %s (saving override)", app, save_name)
            overrides[key] = save_name
            save_overrides(overrides)
            _pending_moves.pop(candidate, None)
            return True
        return False

    # A genuinely new move (no pending candidate, or a different target).
    if _is_physical_arctis(save_name) and not _pinned_off_headset(
            _lookup_override(overrides, key, app)):
        # WirePlumber restoring its target.object preference — not a user
        # move, do not save and drop any stale pending candidate.
        # Not when the saved choice points away from the headset (speakers,
        # HDMI): nothing of ours puts a stream from there onto the raw
        # headset, so it is the user moving it back from the desktop's sound
        # settings. Ignoring it let the old pin win: the app was sent back to
        # the speakers a second later, for ever (#444).
        log.debug("Ignoring WirePlumber move of '%s' -> %s", app, save_name)
        _pending_moves.pop(candidate, None)
        return True
    if _is_flapping(key, now=now):
        # WirePlumber bouncing the stream between sinks — keep the existing
        # override, the enforcement pass below will move the stream back.
        log.info("Anti-flap: ignoring move of '%s' -> %s (override kept)", app, save_name)
        _pending_moves.pop(candidate, None)
        return True
    log.debug("Manual move candidate: '%s' -> %s (awaiting stability)", app, save_name)
    _pending_moves[candidate] = (save_name, now)
    return False


def _pinned_off_headset(target: str | None) -> bool:
    """True when a saved override sends the app somewhere other than the
    headset: neither one of ASM's channels nor the headset's own sink."""
    return bool(target) and not _is_asm_channel(target) \
        and not _is_physical_arctis(target)


def _resolve_pin(target: str | None, sinks) -> str | None:
    """A saved pin on a device, followed across a card profile change.

    ``alsa_output.<card>.hdmi-stereo`` becomes ``...hdmi-surround-71`` when the
    card is switched to 7.1; the pin still means the same device. Only a target
    that is absent is touched, and only a hardware sink can be renamed: ASM's
    own channels are matched by exact name.
    """
    if target is None or any(s.name == target for s in sinks):
        return target
    return resolve_device_name(target, sink_candidates(sinks)) or target


# Streams the router moved from the Output EQ onto the device because
# Passthrough is on, {stream key: device node.name}: the way back when it is
# turned off, and what keeps the stream from being read as a manual move.
_passthrough_moved: dict[_StreamKey, str] = {}


def _forget_closed_streams(api: str, live: set[_StreamKey]) -> None:
    """Drop temporary routing state before a stream id can be reused."""
    for state in (_pa_placed, _native_placed, _native_targeted, _pending_moves, _passthrough_moved):
        for key in [k for k in state if isinstance(k, tuple) and k[0] == api and k not in live]:
            del state[key]


def _output_passthrough_target(key: _StreamKey, wanted: str | None, current: str | None,
                               enabled: bool, device: str | None,
                               hinted: bool = False) -> str | None:
    """Where a stream belongs given the Output channel's Passthrough toggle.

    With Passthrough on the Output channel *is* the device: a stream pinned to
    the Output EQ, or sitting on it (or aimed at it and unable to link — an
    encoded-only stream cannot negotiate with a filter-chain), goes straight
    onto *device*, so PCM keeps its channels and Dolby/DTS goes out as
    bitstream. Turned off, the streams moved this way go back to the EQ.
    *hinted* is a native stream whose target metadata names the Output EQ.
    """
    # A paused native stream can lose all links. Keep its route until it
    # moves elsewhere or _forget_closed_streams sees the stream disappear.
    moved_to = _passthrough_moved.get(key)
    following = moved_to is not None and current in (None, moved_to)
    if enabled:
        if device is None:
            return wanted  # device absent (TV off): the EQ's fallback keeps it audible
        on_eq = current == OUTPUT_EQ_SINK or hinted
        # A stream we moved off the EQ still belongs to Output when the
        # selected device changes. Leave explicit pins and manual moves alone.
        if wanted == OUTPUT_EQ_SINK or (wanted is None and (on_eq or following)):
            _passthrough_moved[key] = device
            return device
        _passthrough_moved.pop(key, None)
        return wanted
    if wanted is not None or not following:
        _passthrough_moved.pop(key, None)  # an override or the user decides
        return wanted
    return OUTPUT_EQ_SINK


def _lookup_override(overrides: dict, key: str, app: str) -> str | None:
    """Look up a saved override target: composite key first (issue #108),
    then the legacy (name-only) key for entries written before that fix.

    For non-generic apps *key* and *app* are identical, so the legacy lookup
    is a harmless no-op.
    """
    if key in overrides:
        return overrides[key]
    if app != key:
        return overrides.get(app)
    return None


def load_overrides() -> dict:
    if OVERRIDES_FILE.exists():
        try:
            return json.loads(OVERRIDES_FILE.read_text())
        except Exception:
            pass
    return {}


def save_overrides(overrides: dict) -> None:
    # Atomic write: write to tmp then rename to avoid corruption if both
    # gui and video_router write simultaneously
    tmp = OVERRIDES_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(overrides, indent=2))
    tmp.replace(OVERRIDES_FILE)


# routing_overrides.json accumulates entries for ever unless something prunes
# them: _reachable() (below) stops a dead override being *applied*, but
# nothing ever removed one, so the file only grows and every entry is walked
# on every replay (see the "Not restored" section of RAPPORT-CHAOS-ASM.md,
# which found "pw-cat": "effect_input.chaos-nan" left behind by a probe node
# that no longer existed).
#
# The obvious-looking prune — "the target sink isn't in the graph right now,
# drop it" — is wrong: a Bluetooth speaker that's off, a monitor that's
# unplugged, or the headset sitting in its case are all exactly the cases an
# override exists to remember, and they are absent from the graph just as
# often as something genuinely dead is. Presence right now says nothing
# about whether the entry is safe to forget.
#
# What *can* be judged from the value alone, with no live graph needed: every
# effect_input.* node this codebase ever creates comes from
# sonar_to_pipewire.py, and every one of them starts with one of the two
# prefixes below (checked against the whole tree, not just that file — see
# the grep in this fix's report). effect_input.* is also documented as
# internal-only immediately above (_EFFECT_REMAP): apps are never meant to
# target it directly, so a saved override that does is already an anomaly.
# A value in that namespace that matches neither prefix cannot be a node ASM
# itself would ever create — it can only be a leftover from some external
# process (a probe, a test tool, an impostor) that registered a node under
# that name for the lifetime of that one process. Unlike a Bluetooth
# speaker's MAC-derived name or a monitor's ALSA card path, that name is not
# a persistent device identity: nothing "comes back online" under it, so
# there is nothing to forget by dropping it. This is deliberately narrow —
# it says nothing about whether a *legitimate* effect_input.* target
# (sonar-media-eq mid filter-chain-restart, say) is safe to prune while
# briefly absent, and it doesn't try to: it is left alone, same as any other
# device-shaped value.
_ASM_EFFECT_PREFIXES = ("effect_input.sonar-", "effect_input.virtual-surround-")


def _is_dead_override_target(target, present_sinks) -> bool:
    """True when *target* is a filter-chain node that is gone for good.

    Two conditions, and both are needed.

    Structural: the value must be in the ``effect_input.*`` namespace.
    Everything else — Arctis_* channels, alsa_output.*/bluez_output.*
    hardware, other apps' virtual sinks — names a device identity that can be
    absent right now and come back: a Bluetooth speaker that is off, a monitor
    unplugged, a headset in its case. Those are exactly what an override
    exists to remember, and they are never pruned, however long they have been
    gone.

    Live: the node must also be missing from *present_sinks*. The structural
    test alone is not enough, because ``effect_input.<name>`` is the naming
    convention of PipeWire filter-chains in general, not just ASM's — a user
    running their own chain and routing an app onto it through ASM's UI would
    otherwise have that choice silently deleted on the next tick. A chain that
    is loaded is present in the graph; the probe nodes this prune exists for
    (``effect_input.chaos-nan`` and friends) are not, and never will be again.

    ASM's own nodes are exempt from the live half: they legitimately vanish
    while the filter-chain restarts, and the watchdog puts them back.
    """
    if not isinstance(target, str) or not target.startswith("effect_input."):
        return False
    if target.startswith(_ASM_EFFECT_PREFIXES):
        return False
    return target not in present_sinks


def _prune_dead_overrides(overrides: dict, present_sinks=()) -> tuple[dict, list[str]]:
    """Return (overrides with dead entries removed, keys that were dropped).

    Does not mutate *overrides*. *present_sinks* is the set of sink names in
    the graph this tick; see :func:`_is_dead_override_target` for why an entry
    needs to fail both a structural and a liveness test before it is dropped.
    """
    present = set(present_sinks)
    # An entry *keyed* by one of ASM's own chain nodes is not a choice
    # anyone made — it is the node.name fallback (#243) having mistaken the
    # filter chain for an application, and re-applying it either sends the
    # chain to whatever device WirePlumber last picked or, for the output
    # EQ, feeds the end of the chain back into its start. Dropped on sight,
    # so an install that already learned them heals on the next tick.
    dead_keys = [key for key, target in overrides.items()
                 if is_asm_internal_stream(key)
                 or _is_dead_override_target(target, present)]
    if not dead_keys:
        return overrides, []
    pruned = {key: target for key, target in overrides.items()
             if key not in dead_keys}
    return pruned, dead_keys


def _sink_name(sinks, index: int) -> str | None:
    s = next((s for s in sinks if s.index == index), None)
    return s.name if s else None


CHANNEL_OUTPUTS_FILE = (Path.home() / ".config" / "arctis_manager"
                        / "channel_output_devices.json")

def live_channel_sinks(present_sinks: set[str]) -> set[str]:
    """The channel sinks that still reach a device while the headset is off.

    "Headset off means every Arctis channel is dead" was true when a channel
    could only ever come out of the headset. It stopped being true when
    channels got their own output devices: a Game channel pointed at a pair of
    earbuds plays perfectly well with the headset powered down, and the router
    treating it as dead is why a game launched in that state was left on the
    default sink, out of its channel and out of the mixer.

    Read from the same file the GUI writes and checked against the sinks that
    are actually in the graph, because a channel pointed at earbuds that are
    switched off is dead again — and so is one pointed back at the headset.
    """
    try:
        prefs = json.loads(CHANNEL_OUTPUTS_FILE.read_text())
    except (OSError, ValueError):
        return set()

    live = set()
    for channel, target in (prefs or {}).items():
        sink = _CHANNEL_SINKS.get(channel)
        if not sink or not target or _is_physical_arctis(target):
            continue
        # A pin made under another card profile still names the same device.
        if target in present_sinks or resolve_device_name(
                target, [(n, "") for n in present_sinks]):
            live.add(sink)
    return live


def _headset_off_target(sinks, default_sink):
    """Where a stream leaving a dead channel goes while the headset is off.

    With "redirect on disconnect" on: the sink the daemon redirects to
    (redirect_target — the chosen device, the node it last resolved to, the
    Output channel's device, the best other output). Otherwise, or when that
    resolves to nothing: the default sink, as before. Never persisted (R5).
    """
    try:
        from arctis_sound_manager.redirect_target import (read_redirect_settings,
                                                          resolve_for_settings)
        settings = read_redirect_settings()
        if settings.get("redirect_audio_on_disconnect") is not True:
            return default_sink
        target = resolve_for_settings(settings, sinks)
    except Exception as exc:  # noqa: BLE001 — fall back to the old behaviour
        log.debug("headset-off target: %r", exc)
        return default_sink
    if target.sink:
        found = next((s for s in sinks if s.name == target.sink), None)
        if found is not None:
            return found
    return default_sink


def _is_physical_arctis(sink_name: str) -> bool:
    """Return True for the physical Arctis hardware output.

    WirePlumber may restore a stream's target.object preference back to the
    physical output after our router moves it to a virtual channel.  We must
    not treat that as a deliberate user action and save it as an override.
    """
    return "SteelSeries_Arctis" in sink_name and not sink_name.startswith("Arctis_")


def _expected_card_profile(card) -> str | None:
    """Pick the profile that should give *card* a working analog sink.

    Deliberately not a hardcoded literal: ASM manages several Arctis models
    (Nova 7, Nova Elite, Nova 4, Nova Pro Omni/Wireless, Nova 3P/3X...) and
    their cards do not all name their working profile the same way (e.g. a
    mono-fallback mic on some, stereo on others). Guessing one fixed string
    and force-applying it to every card whose name merely contains
    "SteelSeries_Arctis" would fight whatever profile a *different* model
    actually needs. Instead this looks at what the card itself advertises:

    - if exactly one non-"off" profile both drives an analog output and
      pairs it with an input (the common single-purpose-USB-DAC shape,
      "output:analog-stereo+input:*"), that is the answer;
    - otherwise, if the card has exactly one non-"off" profile at all
      (true for every Arctis DAC seen so far — one working profile, plus
      "off"), that is the answer;
    - otherwise there is more than one plausible candidate and no way to
      confidently pick — return None and let the caller leave it alone
      rather than guess.
    """
    profiles = [p for p in card.profile_list if p.name != "off"]
    stereo_io = [p for p in profiles
                 if p.name.startswith("output:analog-stereo") and "+input:" in p.name]
    if len(stereo_io) == 1:
        return stereo_io[0].name
    if len(profiles) == 1:
        return profiles[0].name
    return None


def ensure_card_profile(pulse: pulsectl.Pulse, sinks: list) -> bool:
    """Restore the Arctis card's profile if its analog sink has gone missing.

    System sound-settings UIs (GNOME Settings, Cinnamon's sound applet,
    KDE's Audio Volume applet) can and do change a card's active ALSA
    profile directly when the user merely clicks the device in a dropdown —
    not just the default sink. Nothing restores that afterwards: the card
    can be left on a profile that exposes no analog output/input at all
    (``off``, ``pro-audio``, an S/PDIF-only profile), its physical sink
    disappears from the PipeWire graph entirely, and the headset goes
    silent with no error anywhere — every loopback and EQ link ASM already
    manages was pointed at a sink that no longer exists, and every other
    watchdog pass only ever checks whether *streams* are linked to the
    sinks it expects, never whether the card exposing those sinks is even
    in a profile that provides them.

    Keyed on the physical sink's actual presence in *sinks* (a fact this
    tick already observed), not on comparing profile names: a card still
    exposing its analog sink under some other, equally valid profile is
    left alone. That is also what keeps this generic across every Arctis
    model ASM supports, instead of needing a per-model expected-profile
    table (see :func:`_expected_card_profile`).

    Cheap in the common case: no ``card_list()`` call at all when the
    physical sink is present, which is every tick except the rare one
    where something external broke it.

    Returns True if the profile was corrected this tick. The caller should
    treat that as "worth re-reading sinks", not as a guarantee the analog
    sink is already back — WirePlumber creates the corresponding PipeWire
    node in reaction to the profile change, which is not guaranteed to have
    landed by the time this call returns; a tick where it hasn't yet will
    simply catch it on the next pass.
    """
    if any(_is_physical_arctis(s.name) for s in sinks):
        return False

    cards = [c for c in pulse.card_list() if "SteelSeries_Arctis" in c.name]
    if len(cards) != 1:
        if len(cards) > 1:
            log.warning(
                "Multiple Arctis cards present (%s) with no analog sink up — "
                "can't tell which one to restore, leaving profiles alone.",
                [c.name for c in cards],
            )
        return False
    card = cards[0]

    expected = _expected_card_profile(card)
    active = card.profile_active.name if card.profile_active else None
    if expected is None:
        log.warning(
            "Arctis card '%s' has no analog sink (profile is '%s') and more "
            "than one plausible profile to restore (%s) — leaving it alone.",
            card.name, active, sorted(p.name for p in card.profile_list),
        )
        return False
    if active == expected:
        # Profile already looks right; the sink is missing for some other
        # reason (device still settling, mid-reconnect) — nothing to fix
        # here.
        return False

    log.warning(
        "Arctis card '%s' has no analog sink (profile is '%s') — restoring "
        "'%s'. This usually means a system sound-settings UI changed the "
        "device's profile directly.",
        card.name, active, expected,
    )
    pulse.card_profile_set(card, expected)
    return True


def _with_input(card) -> str | None:
    """The profile of *card* that adds a microphone to the outputs of the
    active one, when there is exactly one and the active one has none."""
    active = card.profile_active.name if card.profile_active else ""
    outputs = active.split("+")
    if not all(part.startswith("output:") for part in outputs):
        return None  # has an input already, or "off", "pro-audio"
    found = []
    for profile in card.profile_list:
        parts = profile.name.split("+")
        if (getattr(profile, "available", 1)
                and any(part.startswith("input:") for part in parts)
                and [part for part in parts if part.startswith("output:")] == outputs):
            found.append(profile.name)
    return found[0] if len(found) == 1 else None


# One attempt per (card, profile) for the life of the process: whoever puts the
# card back on an output-only profile afterwards means it.
_mic_profile_attempts: set[tuple[str, str]] = set()
_MIC_PROFILE_CHECK_S = 30.0
_last_mic_profile_check = float("-inf")


def ensure_card_microphone(pulse: pulsectl.Pulse) -> bool:
    """Give the Arctis card its microphone back when its profile is an
    output-only one ("Analog Stereo Output").

    The headset then has no source in PipeWire: Sonar Micro EQ is there, but
    nothing feeds it and applications record silence (#509). Only when ASM is
    the one choosing the microphone. True when the profile was changed.
    """
    global _last_mic_profile_check
    now = time.monotonic()
    if now - _last_mic_profile_check < _MIC_PROFILE_CHECK_S:
        return False
    _last_mic_profile_check = now
    cards = [c for c in pulse.card_list() if "SteelSeries_Arctis" in c.name]
    wanted = _with_input(cards[0]) if len(cards) == 1 else None
    if wanted is None or (cards[0].name, wanted) in _mic_profile_attempts:
        return False
    from arctis_sound_manager.sonar_pw_settings import _get_micro_input_source_setting
    if _get_micro_input_source_setting() != "__auto__":
        return False
    _mic_profile_attempts.add((cards[0].name, wanted))
    log.warning("Arctis card '%s' is on '%s', which has no microphone — switching to '%s'.",
                cards[0].name, cards[0].profile_active.name, wanted)
    pulse.card_profile_set(cards[0], wanted)
    return True


def _dont_reconnect(props: dict) -> bool:
    """Whether a stream carries node.dont-reconnect (PipeWire's "leave my
    target alone" flag), in any of the spellings pw-dump hands back."""
    value = props.get("node.dont-reconnect", False)
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return bool(value)


def _explicit_pin_target(props: dict, sink_map: dict) -> str | None:
    """Return the foreign virtual sink a stream is explicitly pinned to, or None.

    A stream that sets ``target.object`` / ``node.target`` to a *virtual*
    sink that is not one of ASM's own nodes is part of another app's routing
    graph — e.g. a soundboard feeding its mic-injection stream into a
    virtual-microphone sink (SoundDeck). Adopting or overriding such a
    stream doesn't just change where it is heard, it breaks the other app's
    feature entirely, so the router must leave it alone (and put it back if
    it was moved before this guard existed).

    Deliberately narrow: pins to hardware outputs (``alsa_output.*`` /
    ``bluez_output.*``) are NOT exempt — pulling audible streams from other
    physical outputs onto the headset is the router's advertised adoption
    behavior (issue #20). Pins to ASM's own sinks follow normal routing.
    A target that names no currently-present sink is ignored.

    Not exhaustive: ``target.object`` also accepts an ``object.serial``, and
    this only matches ``node.name``, so a stream pinned by serial is not
    recognised and is adopted as before. Resolving those would mean mapping
    PipeWire serials to nodes (the PulseAudio sink index is a different
    number), which is more machinery than the case seen in the wild warrants.
    Do not read this guard as covering every possible pin.
    """
    target = props.get("target.object") or props.get("node.target") or ""
    if not isinstance(target, str) or target not in sink_map:
        return None
    if target.startswith(("Arctis_", "effect_input.", "alsa_output.", "bluez_output.")):
        return None
    if _is_physical_arctis(target):
        return None
    return target


def _pinned_sink(props: dict, sinks: list, sink_map: dict) -> str | None:
    """The sink the stream itself asks for and must stay on: the DualSense
    (an ``alsa_output.*`` without DS5Dongle's rule), or a foreign virtual one."""
    return (gamepad.asks_for_gamepad(props, sinks)
            or _explicit_pin_target(props, sink_map))


# ── Capture-direction streams (issue #225) ────────────────────────────────
# Until now the router only ever looked at sink-inputs, so nothing in ASM had
# any visibility over a capture stream. A recorder such as Steam's Game
# Recording therefore landed wherever WirePlumber's own fallback put it —
# typically a monitor carrying none of the game audio, which is why the clips
# came back with a silent track, or with nothing but whatever happened to be
# on Media (Steam's own clip-saved chime).
#
# One rule makes this pass safe: only ever move a stream that is ALREADY
# reading a monitor. A stream reading a real capture device is somebody's
# microphone, and pointing it at a monitor would replace their voice with the
# game audio. That is not hypothetical here — it is the exact failure pinned
# by tests/test_mic_never_fed_by_an_output.py, where a sink monitor ended up
# feeding the mic chain and a browser tab went out over Discord as if the user
# were speaking it. That file notes the failure is silent to whoever causes
# it. Restricting this pass to monitor -> monitor means the microphone cannot
# be caught by it even if an override names one.
_MONITOR_SUFFIX = ".monitor"


def _is_monitor_source(name: str) -> bool:
    """Whether *name* is a sink's monitor rather than a real capture device."""
    return name.endswith(_MONITOR_SUFFIX)


# Issue #398: falling back to Game for EVERY monitor reader herded audio
# visualisers (cava, a wallpaper's spectrum) onto Game seconds after the user
# had pointed them at Media. The user's choice cannot be read off the stream:
# pipewire-pulse turns "@DEFAULT_MONITOR@" into target.object=<default sink>
# exactly as it does an explicit "Arctis_Media.monitor" (pulse-server.c,
# do_create_record_stream), so Steam reading the default monitor and cava
# pinned to Media carry the same properties. The Game default is therefore
# kept for the recorders it was written for — game clip recorders, whose
# whole purpose is the game audio — and every other recorder is left where
# it was put unless routing_overrides.json names a channel for it.
_GAME_RECORDERS = frozenset({"steam", "gpu-screen-recorder"})


def _is_game_recorder(props: dict) -> bool:
    """Whether a capture stream belongs to a game clip recorder."""
    names = (props.get("application.name", ""),
             props.get("application.process.binary", ""))
    return any(isinstance(n, str) and n.strip().lower() in _GAME_RECORDERS
               for n in names)


def _capture_target_source(props: dict, sources, overrides: dict):
    """The monitor a recording stream belongs on, or None to leave it alone.

    Honours routing_overrides.json, so any recorder can be pinned to a
    channel. Without an override only game clip recorders fall back to the
    Game channel; see _GAME_RECORDERS for why the rest are not touched.
    """
    app = props.get("application.name", "")
    key = app_override_key(app, props.get("application.process.binary", ""))
    channel_sink = _lookup_override(overrides, key, app)
    if channel_sink is None:
        if not _is_game_recorder(props):
            return None
        channel_sink = _CHANNEL_SINKS["game"]
    wanted = channel_sink + _MONITOR_SUFFIX
    return next((s for s in sources if s.name == wanted), None)


def _route_capture_streams(pulse: pulsectl.Pulse,
                           headset_power: HeadsetPower,
                           overrides: dict) -> None:
    """Point recording streams at the monitor of the channel they belong to.

    See the block comment above for the monitor-only rule that keeps the
    microphone out of reach of this pass.
    """
    if headset_power == HeadsetPower.OFF:
        # Every channel is equally silent with the headset off, so moving a
        # recorder between them would only undo the user's placement.
        return

    try:
        sources = pulse.source_list()
        source_outputs = pulse.source_output_list()
    except Exception as exc:                      # pragma: no cover - transport
        log.debug("Capture pass skipped: %s", exc)
        return

    src_name = {s.index: s.name for s in sources}

    for so in source_outputs:
        props = getattr(so, "proplist", None) or {}
        app = props.get("application.name", "")
        if not app:
            continue
        # ASM's own clip recorder reads Game, Chat, Media and the mic as four
        # streams, each on the channel it is named after. Herding them onto
        # Game made every clip three copies of Game — Discord and music gone.
        if is_asm_internal_stream(props.get("node.name", "")):
            continue

        current = src_name.get(so.source, "")
        if not _is_monitor_source(current):
            # A real capture device: this is a microphone feed, never ours.
            continue

        target = _capture_target_source(props, sources, overrides)
        if target is None or so.source == target.index:
            continue

        log.info("Capture: '%s' -> %s (was %s)", app, target.name, current or "?")
        try:
            pulse.source_output_move(so.index, target.index)
        except Exception as exc:
            log.warning("Could not move capture stream '%s': %s", app, exc)


def _subscribe(pulse: pulsectl.Pulse) -> None:
    """Subscribe to sink and sink-input events; stop the loop on any event."""
    pulse.event_mask_set('sink', 'sink_input')
    def _on_event(_e):
        note_event("pulse-event")
        pulse.event_listen_stop()
    pulse.event_callback_set(_on_event)


_PID_FILE = Path.home() / ".config" / "arctis_manager" / "video_router.pid"


# See arctis_sound_manager.singleton for why this is not os.kill(pid, 0).
# Caught here in the wild: this router spent a whole session restarting every
# three seconds because its leftover pid file said 1346, and 1346 was a
# `gmain` thread inside gnome-keyring-daemon.

def _acquire_singleton() -> bool:
    """Return True if we are the sole running instance, False otherwise."""
    return singleton.acquire(_PID_FILE, "asm-router", log)


def _release_singleton() -> None:
    singleton.release(_PID_FILE)


def _start_game_preset_runner() -> None:
    """Automatic Sonar preset per game: here, not in the tray, so it also
    works where there is no tray — the Steam Deck's Game Mode (#325)."""
    try:
        from arctis_sound_manager.game_preset_runner import start_thread
        start_thread()
    except Exception as e:  # noqa: BLE001 — routing must not depend on it
        log.warning("Automatic game preset unavailable: %s", e)


def _start_output_profile_runner() -> None:
    """A profile per output device (off unless the user turns it on)."""
    try:
        from arctis_sound_manager.output_profiles import start_thread
        start_thread()
    except Exception as e:  # noqa: BLE001 — routing must not depend on it
        log.warning("Automatic profile per output unavailable: %s", e)


def main():
    if not _acquire_singleton():
        sys.exit(0)
    from arctis_sound_manager import watch
    watch.start("router")
    _start_game_preset_runner()
    _start_output_profile_runner()
    try:
        _main_loop()
    finally:
        close_headset_power_bus()
        _release_singleton()


# Native-stream re-check cadence tracking (pw-dump is expensive — throttled
# to NATIVE_INTERVAL). Module-level so _process_tick() can be called directly
# per-tick, from _main_loop() or from tests, without threading this through
# as a parameter.
_last_native_check = 0.0
# Sink index of the controller whose levels were put back.
_gamepad_index: int | None = None


def _follow_gamepad(pulse: pulsectl.Pulse, sinks: list) -> None:
    """A controller that was plugged in gets its levels back. Done here, as
    this runs with the window closed and without a headset."""
    global _gamepad_index
    pad = gamepad.gamepad_sink(sinks)
    index = pad.index if pad is not None else None
    if index == _gamepad_index:
        return
    if pad is not None:
        try:
            gamepad.restore(pulse, pad)
        except pulsectl.PulseError as exc:
            log.warning("Controller: levels not put back: %s", exc)
            return              # the next pass tries again
    _gamepad_index = index


def _process_tick(pulse: pulsectl.Pulse) -> None:
    """Run one routing reconciliation pass.

    Split out from _main_loop() so it can be exercised directly (with a
    mocked pulsectl.Pulse) instead of needing to fake the blocking
    event_listen()/PulseLoopStop machinery that wraps it. A bare `return`
    below ends the tick early — equivalent to the old `continue` back to the
    top of _main_loop()'s `while True`.
    """
    global _last_native_check

    sinks = pulse.sink_list()
    _follow_gamepad(pulse, sinks)

    # Repatriation is keyed on the headset's actual power state (R2), never
    # on which sink happens to be default: a saved override is sovereign
    # (R1) and must be enforced even while e.g. HDMI is the default sink. An
    # UNKNOWN power state (daemon down, D-Bus unreachable) fails safe to
    # "touch nothing" (R3).
    headset_power = get_headset_power()

    # Card profile watchdog: also gated on R3, even though it queries pulse
    # directly rather than the D-Bus status daemon. arctis-video-router.service
    # only requires pipewire.service, not arctis-manager.service (see the two
    # .service units), so the daemon that answers get_headset_power() can be
    # down/restarting while this tick keeps running. Restoring a profile in
    # that window would fight a deliberate manual change made while the user
    # can't get a straight answer from ASM about the headset's state either —
    # same "don't act on a state we can't reason about" posture as R3, so it
    # gets the same gate rather than being treated as exempt.
    if headset_power != HeadsetPower.UNKNOWN and (
            ensure_card_profile(pulse, sinks) or ensure_card_microphone(pulse)):
        sinks = pulse.sink_list()

    server_info = pulse.server_info()
    default_sink_name = server_info.default_sink_name or ""
    default_sink = next((s for s in sinks if s.name == default_sink_name), None)
    arctis_is_default = any(
        k in default_sink_name for k in ("Arctis_", "SteelSeries_Arctis")
    )

    # Which channels still lead somewhere audible with the headset down. A
    # channel with its own output device is not dead just because the headset
    # is, and everything below has to stop assuming otherwise.
    live_sinks = (live_channel_sinks({s.name for s in sinks})
                  if headset_power == HeadsetPower.OFF else set())
    if headset_power == HeadsetPower.OFF and not live_sinks:
        # Headset is off and no channel has an output of its own to fall back
        # on: its virtual sinks are effectively dead, so pull any stream still
        # parked on one of them onto the current default sink. This is a
        # transient move, not a user choice — never persisted as an override
        # (R5). When the headset comes back online the normal enforcement pass
        # below reapplies the saved override and brings the app back.
        #
        # Skip entirely when the default sink is ITSELF an Arctis sink — a
        # virtual channel (ARCTIS_VIRTUAL_SINKS) or the physical SteelSeries
        # output. Every Arctis channel is equally silent while the headset
        # is off, so "repatriating" to another Arctis channel goes nowhere
        # useful and only undoes the user's channel placement (regression:
        # a stream parked on Arctis_Media got bounced to Arctis_Game just
        # because that happened to be the system default).
        #
        # With "redirect on disconnect" on, the streams go to the device the
        # user chose for that (resolved as the daemon resolves it — see
        # _headset_off_target), not to whatever the default happens to be:
        # after a restart the default can be a sink nobody chose (a S/PDIF
        # jack with nothing plugged in), and following it silenced a browser
        # the user expected on the TV.
        dest = _headset_off_target(sinks, default_sink)
        dest_name = dest.name if dest is not None else ""
        dest_is_arctis = (
            any(k in dest_name for k in ARCTIS_VIRTUAL_SINKS)
            or _is_physical_arctis(dest_name)
        )
        if dest is not None and not dest_is_arctis:
            idx_to_name = {s.index: s.name for s in sinks}
            name_to_idx = {s.name: s.index for s in sinks}
            for si in pulse.sink_input_list():
                app = si.proplist.get("application.name", "")
                if not app:
                    continue
                if _pinned_sink(si.proplist, sinks, name_to_idx) is not None:
                    # Pinned to a foreign virtual sink (e.g. a virtual-mic
                    # feed) — unaffected by the headset being off.
                    continue
                on_arctis = any(
                    k in idx_to_name.get(si.sink, "") for k in ARCTIS_VIRTUAL_SINKS
                )
                if on_arctis and si.sink != dest.index:
                    log.info("Headset off: déplacement '%s' -> %s", app, dest_name)
                    pulse.sink_input_move(si.index, dest.index)
        _pa_placed.clear()
        _native_placed.clear()
        _native_targeted.clear()
        _move_times.clear()
        _pending_moves.clear()
        return

    overrides = load_overrides()
    overrides, pruned_keys = _prune_dead_overrides(
        overrides, {s.name for s in sinks})
    if pruned_keys:
        log.warning(
            "Pruned %d routing override(s) pointing at filter-chain nodes that "
            "are not in the graph and are not ASM's: %s. Devices are never "
            "pruned — only a chain that is gone.",
            len(pruned_keys), ", ".join(pruned_keys),
        )
        save_overrides(overrides)
    sink_inputs = pulse.sink_input_list()
    seen_last_tick = set(_pa_seen_streams)
    _pa_seen_streams.clear()
    _pa_seen_streams.update(si.index for si in sink_inputs)
    pt_enabled = load_output_passthrough()
    pt_device = passthrough_sink_name(sinks) if pt_enabled else None
    sink_map = {s.name: s.index for s in sinks}
    sink_idx_to_name = {s.index: s.name for s in sinks}

    def _reachable(sink_name: str) -> bool:
        """Whether putting a stream on *sink_name* would be audible right now.

        Only ever False with the headset off, and only for the channels that
        have nowhere else to go: with a device of their own they are as alive
        as the headset ever made them. Enforcing an override onto a channel
        that leads to a powered-down headset would be moving audio into
        silence, which is what the whole headset-off branch exists to avoid.
        """
        if headset_power != HeadsetPower.OFF:
            return True
        if sink_name in live_sinks:
            return True
        return not (sink_name in ARCTIS_VIRTUAL_SINKS
                    or _is_physical_arctis(sink_name))

    dest = (_headset_off_target(sinks, default_sink)
            if headset_power == HeadsetPower.OFF else None)
    if dest is not None and _reachable(dest.name):
        # Some channels are alive and some are not. Clear out only the dead
        # ones, and leave everything on a live channel exactly where it is.
        # Nothing to clear them onto when the destination (the redirect
        # device, else the default sink) is itself the silent headset, which
        # is the state this machine is usually in.
        for si in sink_inputs:
            current = sink_idx_to_name.get(si.sink, "")
            if not si.proplist.get("application.name") or not current:
                continue
            if current in live_sinks or _reachable(current):
                continue
            if si.sink != dest.index:
                log.info("Headset off: '%s' -> %s (its channel leads nowhere)",
                         si.proplist.get("application.name"), dest.name)
                pulse.sink_input_move(si.index, dest.index)

    # ── PulseAudio streams ────────────────────────────────────────────────
    pa_now = time.monotonic()
    live_pa: set[_StreamKey] = set()
    for si in sink_inputs:
        app = si.proplist.get("application.name", "")
        if not app:
            continue
        # Composite key (issue #108): disambiguates apps that share a
        # generic application.name such as "Chromium".
        app_key = app_override_key(app, si.proplist.get("application.process.binary", ""))

        # A stream explicitly pinned to a foreign virtual sink is off-limits
        # to every pass below — restore it if something already moved it.
        # Skipped before any _pa_placed bookkeeping so a same-named sibling
        # stream (e.g. SoundDeck's monitor stream) keeps its own tracking.
        pinned = _pinned_sink(si.proplist, sinks, sink_map)
        if pinned is not None:
            pinned_index = sink_map[pinned]
            # Undo only *our* displacement. Sitting on an ASM sink is the
            # evidence that the router put it there (before this guard
            # existed); anywhere else and the user moved it themselves from a
            # mixer, which is not ours to drag back. Without this test the
            # router would hold these streams tighter than any other, undoing
            # a deliberate manual move within a tick and offering no way out.
            current_name = sink_idx_to_name.get(si.sink, "")
            displaced_by_us = (
                any(k in current_name for k in ARCTIS_VIRTUAL_SINKS)
                or current_name.startswith("effect_input.")
            )
            if si.sink != pinned_index and displaced_by_us:
                log.info("Pinned stream: '%s' back -> %s", app, pinned)
                pulse.sink_input_move(si.index, pinned_index)
            continue

        key = ("pa", si.index, app_key, str(si.proplist.get("object.serial", "")))
        live_pa.add(key)
        seen_on = sink_idx_to_name.get(si.sink, "")
        previous_channel = _last_channel.get(app_key)
        if seen_on in _CHANNEL_SINKS.values():
            _last_channel[app_key] = seen_on

        # Detect manual move: app was placed by router but is now elsewhere.
        # Only a stream that already existed can have been moved: a new one
        # (game reopening its audio) just gets the app's saved channel (#458).
        if (key in _pa_placed and si.sink != _pa_placed[key]
                and si.index in seen_last_tick):
            current_name = _sink_name(sinks, si.sink)
            if current_name:
                # Never save an internal filter-chain node as an override
                save_name = _override_target(current_name)
                if save_name is None:
                    # Nothing meaningful to remember (Output EQ, micro EQ):
                    # accept the placement so it stops being re-checked, but
                    # write no override.
                    _pa_placed[key] = si.sink
                elif _pa_placed[key] not in sink_idx_to_name:
                    # The sink we put it on is gone (dongle unplugged, loopbacks
                    # recreated on reconnect): PipeWire evicted the stream to
                    # whatever was left, the user chose nothing. Saving it
                    # pinned the app to HDMI/analog for good (#382, #386).
                    # Forget the placement so the normal pass re-places it.
                    _pa_placed.pop(key, None)
                    _pending_moves.pop(key, None)
                elif (save_name == previous_channel
                      and not _is_asm_channel(sink_idx_to_name.get(_pa_placed[key], ""))):
                    # Back from the raw headset sink onto the very channel it
                    # was on before a replug: WirePlumber or ASM restoring it,
                    # not the user choosing it. Saving it pinned the app (#353).
                    _pa_placed[key] = si.sink
                    _pending_moves.pop(key, None)
                elif _confirm_manual_move(app_key, app, save_name, overrides, now=pa_now, stream=key):
                    _pa_placed[key] = si.sink
                # else: still an unconfirmed candidate (issue #102) —
                # leave the tracked placement stale so the next tick
                # re-checks it for stability.
            else:
                _pa_placed[key] = si.sink
        elif key in _pa_placed:
            # No drift this tick — invalidate any stale pending candidate.
            _pending_moves.pop(key, None)

        if key in _pending_moves:
            # Awaiting stability confirmation (issue #102): do not let
            # enforcement or auto-route fight the pending manual move.
            continue

        wanted = _resolve_pin(_lookup_override(overrides, app_key, app), sinks)
        wanted = _output_passthrough_target(key, wanted, seen_on or None,
                                            pt_enabled, pt_device)

        # Auto-route new apps that have no override yet. Only while Arctis
        # is the default sink: the router must not impose itself on apps
        # the user hasn't explicitly placed when they've chosen another
        # default output (e.g. HDMI/TV). Existing overrides are enforced
        # unconditionally below (R1).
        if wanted is None and arctis_is_default:
            auto = _auto_route(app, si.proplist)
            adopted = False
            if not auto:
                # Fallback adoption (issue #20): when Arctis is default
                # but a stream still plays through another physical
                # output (Logitech, internal speakers, etc.), pull it
                # onto Arctis_Media so the user actually hears it in
                # the headset. Skipped if the stream is already on one of
                # ASM's channels (virtual or filter-chain) so manual moves
                # are preserved — the headset's own sink is NOT one of
                # them (see _is_asm_channel), which is what used to leave
                # everything the heuristics don't name stranded on the
                # hardware, outside every channel and absent from the mixer.
                # A deliberate placement there is still safe: it is saved as
                # an override by _confirm_manual_move, and this branch only
                # runs for streams that have none.
                current_name = sink_idx_to_name.get(si.sink, "")
                if current_name and not _is_asm_channel(current_name):
                    # Back to the channel it was on before a replug parked it
                    # on the raw sink; Media only for a stream never seen on
                    # a channel. Not saved as an override: a fallback, not the
                    # user's choice — saving it pinned an app that was on Game
                    # to Media for good after one replug (#353).
                    remembered = _last_channel.get(app_key)
                    if remembered is not None and remembered not in sink_map:
                        # Its channel is not back yet (the loopbacks are being
                        # recreated): wait for it rather than fall back to
                        # Media, which the next tick would undo (#353).
                        auto = None
                    elif remembered is not None:
                        auto = remembered
                    elif "Arctis_Media" in sink_map:
                        auto = "Arctis_Media"
                    else:
                        auto = None
                    if auto:
                        adopted = True
                        log.info(
                            "Adopt: '%s' was on '%s' while Arctis is default — moving to %s",
                            app, current_name, auto,
                        )
            if auto and adopted:
                wanted = auto
            elif auto:
                log.info("Auto-route: '%s' -> %s", app, auto)
                overrides[app_key] = auto
                save_overrides(overrides)
                wanted = auto

        if wanted is not None and not _reachable(wanted):
            # The override names a channel that leads to a headset which is
            # off. Leave the stream where it is rather than moving it into
            # silence; the next tick with the headset on puts it back.
            _pa_placed[key] = si.sink
        elif wanted is not None:
            wanted_index = sink_map.get(wanted)
            if wanted_index is not None and si.sink != wanted_index:
                log.info("Override: moving '%s' -> %s", app, wanted)
                pulse.sink_input_move(si.index, wanted_index)
                _pa_placed[key] = wanted_index
            else:
                _pa_placed[key] = si.sink
        else:
            # App we neither auto-route nor have an override for (e.g. a
            # browser not in _BROWSER_APPS that already sits on an Arctis
            # sink). Still record where it currently is, so a later manual
            # move (KDE mixer → another channel) is detected next tick and
            # saved as an override. Without this the move is never seen and
            # the channel choice is "forgotten" (issue #64).
            _pa_placed[key] = si.sink

    _forget_closed_streams("pa", live_pa)

    # ── Native PipeWire streams (mpv, haruna…) ──────────────────────────────
    # pw-dump is expensive — only run every NATIVE_INTERVAL seconds
    now = time.monotonic()
    if now - _last_native_check < NATIVE_INTERVAL:
        time.sleep(0)
        return
    _last_native_check = now
    native_streams = get_native_streams()
    # The full pw-dump behind that list is garbage now; give its pages back.
    release_freed_heap()
    live_native: set[_StreamKey] = set()
    for s in native_streams:
        app = s["app_name"]
        binary = s.get("props", {}).get("application.process.binary", "")
        app_key = app_override_key(app, binary)

        # A stream that asked not to be reconnected cannot be moved: the
        # session manager ignores target.node for it. plasmashell's volume
        # feedback is one (node.dont-reconnect=true, pinned to the device
        # sink). Writing the target anyway meant trying again every tick for
        # ever — each attempt a graph renegotiation, audible on Bluetooth as
        # a burst of crackle — with the stream never moving an inch.
        if _dont_reconnect(s.get("props", {})):
            continue

        # Same foreign-virtual-sink pin guard as the PA pass above, including
        # the "only undo our own displacement" rule.
        pinned = _pinned_sink(s.get("props", {}), sinks, sink_map)
        if pinned is not None:
            current_name = s["sink_name"] or ""
            displaced_by_us = (
                any(k in current_name for k in ARCTIS_VIRTUAL_SINKS)
                or current_name.startswith("effect_input.")
            )
            if current_name != pinned and displaced_by_us:
                log.info("Pinned native stream: '%s' back -> %s", app, pinned)
                move_native_stream(s["id"], pinned)
            continue

        key = ("pw", s["id"], app_key, str(s.get("props", {}).get("object.serial", "")))
        live_native.add(key)
        # Detect manual move for native streams
        if key in _native_placed:
            placed = _native_placed[key]
            current = s["sink_name"]
            if current and current != placed:
                # Never save an internal filter-chain node as an override
                save_name = _override_target(current)
                if save_name is None:
                    _native_placed[key] = current
                elif placed not in sink_map:
                    # Same eviction case as the PA pass (#382, #386).
                    _native_placed.pop(key, None)
                    _pending_moves.pop(key, None)
                elif _confirm_manual_move(app_key, app, save_name, overrides, now=now, stream=key):
                    _native_placed[key] = current
                # else: still an unconfirmed candidate (issue #102) —
                # leave the tracked placement stale so the next check
                # re-evaluates it for stability.
            else:
                # No drift this tick — invalidate any stale pending candidate.
                _pending_moves.pop(key, None)

        if key in _pending_moves:
            # Awaiting stability confirmation (issue #102): do not let
            # enforcement or auto-route fight the pending manual move.
            continue

        wanted = _resolve_pin(_lookup_override(overrides, app_key, app), sinks)
        _props = s.get("props", {})
        wanted = _output_passthrough_target(
            key, wanted, s["sink_name"], pt_enabled, pt_device,
            hinted=OUTPUT_EQ_SINK in (_props.get("target.object"), _props.get("node.target"),
                                      _native_targeted.get(key)))

        # Auto-route new native apps that have no override yet — same
        # "only when Arctis is default" rule as the PA path above.
        if app and wanted is None and arctis_is_default:
            auto = _auto_route(app, s.get("props", {}))
            if not auto:
                # Same adoption fallback as for PA streams (issue #20):
                # native PW stream playing outside ASM's channels while
                # Arctis is default → move to Arctis_Media. Skip when the
                # stream is already on one of our channels (manual
                # placement preserved). Same correction as above: the
                # headset's own sink is a device, not a channel.
                current = s.get("sink_name") or ""
                if current and not _is_asm_channel(current):
                    auto = "Arctis_Media"
                    log.info(
                        "Adopt (native): '%s' was on '%s' while Arctis is default — moving to %s",
                        app, current, auto,
                    )
            if auto:
                log.info("Auto-route (native): '%s' -> %s", app, auto)
                overrides[app_key] = auto
                save_overrides(overrides)
                wanted = auto

        if wanted is not None and not _reachable(wanted):
            # Same as the PA path: a channel that leads to a headset which is
            # off is not somewhere to move audio to.
            _native_placed[key] = s["sink_name"]
        elif wanted is not None:
            unlinked_but_sent = s["sink_name"] is None and _native_targeted.get(key) == wanted
            if unlinked_but_sent:
                # Already asked; it will land there when it plays (#349).
                _native_placed[key] = wanted
            elif s["sink_name"] is None or s["sink_name"] != wanted:
                log.info("Override native: moving '%s' -> %s", app, wanted)
                if move_native_stream(s["id"], wanted):
                    _native_targeted[key] = wanted
                _native_placed[key] = wanted
            else:
                _native_placed[key] = s["sink_name"]
            continue

    _forget_closed_streams("pw", live_native)

    # Recording streams, last: `overrides` is final by this point, so a
    # recorder pinned by the passes above is sent to the same channel rather
    # than to a stale one.
    _route_capture_streams(pulse, headset_power, overrides)

    # A channel's output device is *not* enforced here, deliberately.
    #
    # This used to walk the streams sitting on a channel's virtual sink and move
    # them onto the chosen device. Two things were wrong with it. The first is
    # that it fought the block above in the same tick: the override says "Chrome
    # belongs on Arctis_Media", this said "anything on Arctis_Media belongs on
    # the earbuds", and each undid the other on every pass — the log showed the
    # pair one second apart, and the device menu appeared to do nothing at all.
    #
    # The second is that winning was no better than losing. Dragging a stream
    # off Arctis_Media takes it out of that channel entirely, past the Sonar EQ
    # and the HeSuVi stage, which is the whole reason the channel exists.
    #
    # Sending a channel somewhere means moving the *channel's* last link, not
    # its applications: `sonar_to_pipewire.ensure_physical_output_links` points
    # each channel's HeSuVi output at `channel_destination(channel)`, and Media
    # has its own HeSuVi instance so it can differ from Game. That is where this
    # belongs and where it already works.
    #
    # #177 landed on develop while this branch was open and reached for the
    # other half of the same problem: it made the override pass resolve through
    # the channel-output mapping too, so the two passes agree instead of
    # fighting. That does stop the oscillation — but both passes then agree on
    # dragging the stream off its channel, which is the second problem above.
    # The link-level fix below covers the oscillation as well, so the resolve
    # step #177 added has nothing left to do here.


def _main_loop():
    global _last_native_check

    log.info("Starting routing override daemon")
    pulse = pulsectl.Pulse("arctis-video-router")
    _subscribe(pulse)

    while True:
        try:
            # Block until a PA sink/sink-input event or EVENT_TIMEOUT seconds
            try:
                pulse.event_listen(timeout=EVENT_TIMEOUT)
                # Event occurred — wait briefly for burst to settle
                time.sleep(EVENT_DEBOUNCE)
            except pulsectl.PulseLoopStop:
                # Raised by event_listen_stop callback: re-arm and continue
                _subscribe(pulse)

            _process_tick(pulse)

        except pulsectl.PulseDisconnected:
            log.warning("PulseAudio disconnected, reconnecting...")
            try:
                pulse.close()
            except Exception:
                pass
            time.sleep(2)
            pulse = pulsectl.Pulse("arctis-video-router")
            _subscribe(pulse)
            _last_native_check = 0.0
            _pa_placed.clear()
            _pa_seen_streams.clear()
            _native_placed.clear()
            _passthrough_moved.clear()
            _native_targeted.clear()
            _move_times.clear()
            _pending_moves.clear()
        except Exception as e:
            log.error("Error: %s", e)
            time.sleep(1)


if __name__ == "__main__":
    main()
