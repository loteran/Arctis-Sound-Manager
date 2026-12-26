# SPDX-License-Identifier: GPL-3.0-or-later
"""Cycle one Sonar channel from a shortcut or asm-cli, with no window open."""
from __future__ import annotations

import asyncio
import fcntl
import json
import os
from collections import Counter
from pathlib import Path

from arctis_sound_manager import constants, pw_utils as pw, shared_pulse
from arctis_sound_manager.external_output import pick_external_sink
from arctis_sound_manager.gui import channel_outputs as co
from arctis_sound_manager.output_memory import OutputMemory
from arctis_sound_manager.remote_control import RemoteError, _eq_mode

CHANNELS = ("micro", "game", "chat", "media", "aux", "output")
_LOCK = Path(os.environ.get("XDG_RUNTIME_DIR") or co.CHANNEL_OUTPUTS_FILE.parent) / "asm-cycle.lock"


def _call(member: str, *args: str):
    """Wait for the daemon's acknowledgement before a one-shot CLI can exit."""
    from dbus_next.aio.message_bus import MessageBus
    from dbus_next.constants import MessageType
    from dbus_next.message import Message

    async def request():
        if member == "ApplyChannelOutputs":
            path, interface = constants.DBUS_CONFIG_OBJECT_PATH, constants.DBUS_CONFIG_INTERFACE_NAME
        else:
            path, interface = constants.DBUS_SETTINGS_OBJECT_PATH, constants.DBUS_SETTINGS_INTERFACE_NAME
        bus = await MessageBus().connect()
        try:
            reply = await bus.call(Message(
                destination=constants.DBUS_BUS_NAME, path=path, interface=interface,
                member=member, signature="ss" if args else "", body=list(args)))
            if reply is None or reply.message_type == MessageType.ERROR or not reply.body[0]:
                raise RemoteError(f"ASM refused {member}")
            return reply.body[0]
        finally:
            bus.disconnect()

    try:
        return asyncio.run(asyncio.wait_for(request(), timeout=5))
    except RemoteError:
        raise
    except Exception as exc:
        raise RemoteError("the ASM daemon is not answering") from exc


def _options(channel: str):
    if channel not in CHANNELS:
        raise RemoteError(f"unknown channel {channel!r}")
    with shared_pulse.connection() as pulse:
        if channel == "micro":
            from arctis_sound_manager.pactl import micro_source_options
            # A monitor can carry the sink's node.name rather than a .monitor id.
            sources = [s for s in pulse.source_list() if not s.name.endswith(".monitor")
                       and s.proplist.get("media.class") != "Audio/Sink"]
            return micro_source_options(sources), []
        sinks = pulse.sink_list()
    physical = [s for s in sinks if pw.is_external_output_sink(s, allow_headset=True)]
    if channel == "output":
        unstable = pw.unstable_nicks(sinks)
        return [(s.name, pw.sink_label(s, unstable) or s.name) for s in physical], sinks
    options = co.channel_output_options(sinks)
    # The picker's synthetic default means "back to the headset". A hotkey
    # should never select it when the headset is not connected.
    if not any(not pw.is_external_output_sink(s) for s in physical):
        options = options[1:]
    return options, sinks


def device_options(channel: str) -> list[tuple[str, str]]:
    """Available (device id, label) pairs for the shortcut editor."""
    try:
        return _options(channel)[0]
    except RemoteError:
        raise
    except Exception as exc:
        raise RemoteError("could not list the audio devices") from exc


def _next(devices: list[str], available: dict[str, str], current: str | None) -> str:
    choices = list(dict.fromkeys(d for d in devices if d in available))
    if not choices or choices == [current]:
        raise RemoteError("no other selected device is connected")
    if current not in choices:
        return choices[0]
    return choices[(choices.index(current) + 1) % len(choices)]


def _mic_source(graph: list, capture: str) -> str | None:
    """In auto or manual mode the setting alone does not name a microphone."""
    nodes = {o["id"]: o["info"]["props"].get("node.name") for o in graph
             if o["type"].endswith(":Node")}
    for obj in graph:
        if obj["type"].endswith(":Link"):
            props = obj["info"]["props"]
            if nodes.get(props.get("link.input.node")) == capture:
                return nodes.get(props.get("link.output.node"))
    return None


def _cycle(channel: str, devices: list[str]) -> str:
    options, sinks = _options(channel)
    graph = pw.pw_dump_or_none() or []
    names = Counter(o["info"]["props"].get("node.name") for o in graph
                    if o["type"].endswith(":Node"))
    capture = f"effect_input.sonar-{channel}-eq"
    if names[capture] != 1:
        raise RemoteError(f"the Sonar {channel} channel is unavailable")
    # Pulse may still list a device just unplugged. Reject ambiguous node
    # names too, before persisting a target the link layer would refuse.
    labels = {key: label for key, label in options if not key or names[key] == 1}
    if channel != "micro":
        # Switching a card profile can rename a sink (stereo to surround).
        candidates = [(name, "") for name in labels]
        devices = [pw.resolve_device_name(d, candidates) or d for d in devices]
    settings = json.loads(_call("GetSettings"))
    general = settings["general"]

    if channel == "micro":
        current = general.get("micro_input_source")
        if current not in labels:
            current = _mic_source(graph, capture)
        target = _next(devices, labels, current)
        _call("SetSetting", "micro_input_source", json.dumps(target))
        if not pw.ensure_capture_link(target, capture):
            raise RemoteError("microphone selected but not linked to Sonar yet")
    elif channel == "output":
        configured = pick_external_sink(sinks, general.get("external_output_device"))
        current = (configured.name if configured else
                   pw.loopback_link_target(pw.SONAR_OUTPUT_NODE, graph))
        target = _next(devices, labels, current)
        sink = next(s for s in sinks if s.name == target)
        key = pw.sink_identity(sink, pw.unstable_nicks(sinks))
        _call("SetSetting", "external_output_device", json.dumps(key))
        memory = OutputMemory.load()
        memory.remember(target)
        memory.save()
        _call("ApplyChannelOutputs")
    else:
        saved = co.load_channel_outputs()
        current = pw.resolve_device_name(saved.get(channel, ""), pw.sink_candidates(sinks))
        physical = settings.get("physical_out")
        if names[physical] != 1 or not any(s.name == physical for s in sinks):
            labels.pop("", None)
        if not current or current == physical:
            current = "" if "" in labels else physical
        target = _next(devices, labels, current)
        if target:
            saved[channel] = target
        else:
            saved.pop(channel, None)
        co.save_channel_outputs(saved)
        _call("ApplyChannelOutputs")
    return labels[target]


def cycle_device(channel: str, devices: list[str]) -> str:
    """Select the next connected device in the user's list and return its label."""
    if channel not in CHANNELS:
        raise RemoteError(f"unknown channel {channel!r}")
    if not devices or not all(isinstance(d, str) for d in devices):
        raise RemoteError(f"select devices for {channel} in ASM first")
    if _eq_mode() != "sonar":
        raise RemoteError("switch the equalizer to Sonar mode in ASM first")
    try:
        # All four mixer destinations share one file. Two independent CLI
        # processes must not read the same old state and undo each other's key.
        _LOCK.parent.mkdir(parents=True, exist_ok=True)
        with _LOCK.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return _cycle(channel, devices)
    except RemoteError:
        raise
    except Exception as exc:
        raise RemoteError(f"could not switch {channel}: {exc}") from exc
