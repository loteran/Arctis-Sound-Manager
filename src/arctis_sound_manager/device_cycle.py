# SPDX-License-Identifier: GPL-3.0-or-later
"""Cycle one Sonar channel from a shortcut or asm-cli, with no window open."""
from __future__ import annotations

import asyncio
import fcntl
import json
import os
import time
from collections import Counter
from collections.abc import Iterable
from contextlib import suppress
from pathlib import Path

from arctis_sound_manager import constants, pw_utils as pw, shared_pulse
from arctis_sound_manager.external_output import load_output_passthrough, pick_external_sink
from arctis_sound_manager.gui import channel_outputs as co
from arctis_sound_manager.output_memory import OutputMemory
from arctis_sound_manager.power_status import HeadsetPower, power_status_from_json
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
        elif member == "GetStatus":
            path, interface = constants.DBUS_STATUS_OBJECT_PATH, constants.DBUS_STATUS_INTERFACE_NAME
        else:
            path, interface = constants.DBUS_SETTINGS_OBJECT_PATH, constants.DBUS_SETTINGS_INTERFACE_NAME
        bus = await MessageBus().connect()
        try:
            reply = await bus.call(Message(
                destination=constants.DBUS_BUS_NAME, path=path, interface=interface,
                member=member, signature="ss" if args else "", body=list(args)))
            if (reply is None or reply.message_type == MessageType.ERROR or not reply.body
                    or (not reply.body[0] and member != "RestoreDeviceSetting")):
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


def _restore_setting(name, attempted, previous, *, auto_target=None) -> bool:
    """Undo only our change. A GUI pick made during the switch wins."""
    settings = json.loads(_call("GetSettings"))
    if settings["general"].get(name) != attempted:
        return False
    if settings.get("can_restore_device_setting"):
        return _call("RestoreDeviceSetting", name, json.dumps({
            "expected": attempted, "previous": previous, "auto_target": auto_target,
        }))
    # Older daemons have no compare-and-set. Do not ask them to pick a new
    # automatic output after a hotplug if the original route is still live.
    _call("SetSetting", name, json.dumps(previous))
    if auto_target:
        pw.invalidate_pw_snapshot()
        graph = pw.pw_dump_or_none()
        if graph and pw.loopback_link_target(pw.SONAR_OUTPUT_NODE, graph) != auto_target:
            pw.retarget_output(auto_target, graph)
    return True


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
    headsets = [s for s in physical if not pw.is_external_output_sink(s)]
    if not headsets:
        options = options[1:]
    elif len(headsets) > 1:
        # Until the daemon identifies the active device, don't guess from
        # enumeration order. The editor runs before Home has polled settings.
        from arctis_sound_manager.i18n import I18n
        options[0] = ("", I18n.translate("ui", "headset_output"))
    return options, sinks


def device_options(channel: str) -> list[tuple[str, str]]:
    """Available (device id, label) pairs for the shortcut editor."""
    try:
        return _options(channel)[0]
    except RemoteError:
        raise
    except Exception as exc:
        raise RemoteError("could not list the audio devices") from exc


def resolve_devices(channel: str, devices: Iterable[str], available: Iterable[str]) -> list[str]:
    """Follow sink profile changes, keeping order and unavailable choices."""
    if channel != "micro":
        candidates = [(name, "") for name in available]
        devices = (pw.resolve_device_name(d, candidates) or d for d in devices)
    return list(dict.fromkeys(devices))


def _next(devices: list[str], available: dict[str, str], current: str | None) -> str:
    choices = [d for d in devices if d in available]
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


def _offline_nodes(settings: dict) -> set[str]:
    """Only a positive OFF reading disqualifies the active receiver's nodes."""
    nodes = {settings.get(k) for k in ("physical_out", "physical_out_chat", "physical_in")}
    nodes -= {None, ""}
    if nodes and "generic_device" not in settings:
        with suppress(RemoteError):
            if power_status_from_json(_call("GetStatus")) is HeadsetPower.OFF:
                return nodes
    return set()


def _linked_to(channel: str, target: str, graph: list) -> bool:
    """Check all outgoing links of the selected EQ, including its DSP stage."""
    nodes = {o["id"]: o["info"]["props"].get("node.name") for o in graph
             if o["type"].endswith(":Node")}
    counts = Counter(nodes.values())

    def destination(playback: str) -> str | None:
        if counts[playback] != 1:
            return None
        source = next(n for n, name in nodes.items() if name == playback)
        destinations = set()
        links = set()
        for obj in graph:
            if not obj["type"].endswith(":Link"):
                continue
            info = obj["info"]
            props = info["props"]
            if props.get("link.output.node") == source:
                if info.get("state") in ("error", "unlinked"):
                    return None
                destinations.add(props.get("link.input.node"))
                links.add((props.get("link.output.port"), props.get("link.input.port")))
        if len(destinations) != 1:
            return None
        dest = destinations.pop()
        if counts[nodes.get(dest)] != 1:
            return None
        outputs = pw._node_ports(graph, source, "out")
        inputs = pw._node_ports(graph, dest, "in")
        # Use the same channel mapping as ensure_loopback_link, including
        # pro-audio AUX ports and 7.1 to 5.1 surround folding.
        if set(pw._resolve_channel_pairs(outputs, inputs)) != links:
            return None
        return nodes.get(dest)

    sink = destination(f"effect_output.sonar-{channel}-eq")
    if sink and sink.startswith("effect_input."):
        # Downmix, HeSuVi and the surround-levels stage all have paired
        # effect_input.* / effect_output.* nodes.
        sink = destination(sink.replace("effect_input.", "effect_output.", 1))
    return sink == target and counts[target] == 1


def _apply(channel: str, target: str) -> None:
    # ApplyChannelOutputs acknowledges a full pass, not this particular
    # route. A disappearing target may even have fallen back to the headset.
    if not _call("ApplyChannelOutputs"):
        raise RemoteError(f"could not apply the {channel} output")
    bypass = channel == "output" and load_output_passthrough()
    # A reply can arrive just before the graph reflects all the new links.
    # Re-read it without repeating the command or advancing another device.
    for delay in (0, .04, .10):
        if delay:
            time.sleep(delay)
        pw.invalidate_pw_snapshot()
        graph = pw.pw_dump_or_none()
        if not graph:
            continue
        if bypass:
            # The router moves Output streams directly on the next pass.
            if pw.pw_node_exists(target, graph):
                return
        elif _linked_to(channel, target, graph):
            return
    raise RemoteError(f"could not link {channel} to {target}")


def _switch_mixer(channel, devices, labels, live, settings) -> str:
    physical = settings.get("physical_out")
    if "generic_device" in settings:
        # Older daemons only exposed the generic device's display name.
        physical = physical or pw.resolve_device_name(
            settings["general"].get("generic_output_device"), pw.sink_candidates(live))
    elif channel == "chat":
        physical = settings.get("physical_out_chat", physical)
    headset = next((s for s in live if s.name == physical), None)
    if headset is not None and physical not in labels:
        labels[""] = pw.sink_label(headset, pw.unstable_nicks(live)) or physical

    saved = co.load_channel_outputs()
    previous = saved.get(channel)
    current = pw.resolve_device_name(previous, pw.sink_candidates(live)) or physical
    if current == physical and "" in labels:
        current = ""
    target = _next(devices, labels, current)
    if target:
        saved[channel] = target
    else:
        saved.pop(channel, None)
    co.save_channel_outputs(saved)
    try:
        _apply(channel, target or physical)
    except Exception:
        # The GUI can change a sibling channel while we wait for the daemon.
        saved = co.load_channel_outputs()
        if saved.get(channel, "") == target:
            if previous is None:
                saved.pop(channel, None)
            else:
                saved[channel] = previous
            co.save_channel_outputs(saved)
            with suppress(RemoteError):
                _call("ApplyChannelOutputs")
        raise
    return labels[target]


def _switch_output(devices, labels, sinks, live, graph, previous) -> str:
    # Auto-detection might pick a newly connected HDMI sink while Output
    # still plays through the speakers. Passthrough bypasses the EQ.
    configured = pick_external_sink(live, previous)
    current = configured.name if configured else None
    auto_target = None
    if not load_output_passthrough() and (not current or not previous):
        linked = pw.loopback_link_target(pw.SONAR_OUTPUT_NODE, graph)
        current = linked or current
        if not previous and linked in labels:
            auto_target = linked
    target = _next(devices, labels, current)
    sink = next(s for s in live if s.name == target)
    key = pw.sink_identity(sink, pw.unstable_nicks(sinks))
    _call("SetSetting", "external_output_device", json.dumps(key))
    try:
        _apply("output", target)
    except Exception:
        if _restore_setting("external_output_device", key, previous, auto_target=auto_target):
            if not auto_target:
                with suppress(RemoteError):
                    _call("ApplyChannelOutputs")
        raise
    memory = OutputMemory.load()
    memory.remember(target)
    memory.save()
    return labels[target]


def _cycle(channel: str, devices: list[str]) -> str:
    options, sinks = _options(channel)
    graph = pw.pw_dump_or_none() or []
    names = Counter(o["info"]["props"].get("node.name") for o in graph
                    if o["type"].endswith(":Node"))
    capture = f"effect_input.sonar-{channel}-eq"
    if names[capture] != 1:
        raise RemoteError(f"the Sonar {channel} channel is unavailable")
    settings = json.loads(_call("GetSettings"))
    general = settings["general"]
    offline = _offline_nodes(settings)
    # Resolve the current route and alternatives against the same snapshot.
    # Pulse may still list a target that PipeWire has already dropped.
    labels = {key: label for key, label in options
              if key and names[key] == 1 and key not in offline}
    devices = resolve_devices(channel, devices, labels)
    if channel == "micro":
        previous = general.get("micro_input_source")
        current = previous if previous in labels else _mic_source(graph, capture)
        target = _next(devices, labels, current)
        # The saved input can be unplugged or temporarily silent. Only
        # restore connections which actually existed before the change.
        route = pw.capture_route(graph, capture)
        _call("SetSetting", "micro_input_source", json.dumps(target))
        try:
            if not pw.ensure_capture_link(target, capture):
                raise RemoteError("could not link microphone to Sonar")
        except Exception as exc:
            if _restore_setting("micro_input_source", target, previous):
                if not pw.restore_capture_route(capture, target, route):
                    raise RemoteError("could not link microphone or restore the previous input") from exc
            raise
        return labels[target]

    live = [s for s in sinks if names[s.name] == 1 and s.name not in offline
            and pw.is_external_output_sink(s, allow_headset=True)]
    if channel == "output":
        return _switch_output(devices, labels, sinks, live, graph,
                              general.get("external_output_device"))
    return _switch_mixer(channel, devices, labels, live, settings)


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
