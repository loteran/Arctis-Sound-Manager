# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""Where the sound goes while the headset is off ("redirect on disconnect").

One answer for the daemon, the tray's quit path and the router, so the three
cannot disagree about it.

The saved disconnect device is a ``node.nick`` most of the time, and a nick
is not always a stable name. An HDMI sink's nick is the kernel's PCM name at
the moment PipeWire created the node: the TV's own name ("Q95A") when the TV
was on and had sent its EDID, the generic "HDMI 0" when it was off. A device
picked one evening can therefore match nothing the next, and the redirect used
to give up silently ("Sink HDMI 0 not found") — leaving the sound wherever
WirePlumber, or a stale default restored on quit, had put it: once, a S/PDIF
jack with nothing plugged in. Three things make it robust:

* the device is resolved like every other saved output
  (:func:`pw_utils.resolve_device_name`: exact name, nick, same card and
  connector under another profile);
* the ``node.name`` it last resolved to is remembered beside it, and tried
  when the nick no longer matches (the node.name follows the card profile, not
  the TV, and a profile switch is itself absorbed by the card+connector match);
* a device that resolves to nothing falls back to the Output channel's own
  device, then to the best other output — never to "do nothing", never to a
  previous default.
"""
from __future__ import annotations

from dataclasses import dataclass

from arctis_sound_manager.constants import (PULSE_AUX_NODE_NAME,
                                            PULSE_CHAT_NODE_NAME,
                                            PULSE_GAME_NODE_NAME,
                                            PULSE_MEDIA_NODE_NAME,
                                            STEELSERIES_VENDOR_ID)
from arctis_sound_manager.pw_utils import resolve_device_name

# Exact sink names that mean "audio is going through the Arctis headset":
# the virtual channel sinks and the full Sonar EQ pipeline (the raw
# SteelSeries ALSA node is caught by vendor id). Exact, not substring:
# "Arctis_Game" is also inside "…SteelSeries_Arctis_GameBuds_X…" (#269).
ARCTIS_OWNED_SINK_NAMES = (
    PULSE_GAME_NODE_NAME, PULSE_CHAT_NODE_NAME, PULSE_MEDIA_NODE_NAME,
    PULSE_AUX_NODE_NAME,
    'effect_input.sonar-game-eq',
    'effect_input.sonar-chat-eq',
    'effect_input.sonar-media-eq',
    'effect_input.sonar-output-eq',
    'effect_input.virtual-surround-7.1-hesuvi',
    'effect_input.virtual-surround-7.1-hesuvi-media',
)

# How the target was found, for logs and for the callers that care whether
# the user's own choice was honoured.
SOURCE_DEVICE = 'device'           # the saved disconnect device itself
SOURCE_REMEMBERED = 'remembered'   # the node.name it last resolved to
SOURCE_OUTPUT = 'output'           # the Output channel's device (fallback)
SOURCE_AUTO = 'auto'               # the best other output (fallback)

_SETTING_KEYS = ('redirect_audio_on_disconnect', 'redirect_audio_on_disconnect_device',
                 'redirect_audio_on_disconnect_node', 'redirect_audio_on_disconnect_node_for',
                 'external_output_device')


@dataclass(frozen=True)
class RedirectTarget:
    sink: str | None    # node.name of the sink to send the sound to
    source: str = ''    # one of the SOURCE_* values; '' when sink is None

    @property
    def is_users_choice(self) -> bool:
        return self.source in (SOURCE_DEVICE, SOURCE_REMEMBERED)


def _str(value) -> str:
    return value if isinstance(value, str) else ''


def _props(sink) -> dict:
    props = getattr(sink, 'proplist', None)
    return props if isinstance(props, dict) else {}


def _node_name(sink) -> str:
    name = _props(sink).get('node.name', '')
    if not name:
        name = getattr(sink, 'name', '')
    return name if isinstance(name, str) else ''


def is_headset_sink(sink) -> bool:
    """One of ASM's own sinks, or the SteelSeries hardware output itself."""
    name = _node_name(sink)
    if name in ARCTIS_OWNED_SINK_NAMES:
        return True
    try:
        vendor = int(_props(sink).get('device.vendor.id', '0') or '0', 16)
    except (TypeError, ValueError):
        vendor = 0
    return name.startswith('alsa_output') and vendor == STEELSERIES_VENDOR_ID


def fallback_output_sink(sinks) -> str | None:
    """Best sink to fall back to: anything that is not the headset or ASM's own.

    Redirecting to those would either be a no-op or send the audio straight
    back where it cannot be heard. Ordered by PulseAudio's own idea of
    priority so the answer matches what the desktop would have picked.
    """
    candidates = []
    for sink in sinks or []:
        name = _node_name(sink)
        if not name or is_headset_sink(sink):
            continue
        try:
            priority = int(_props(sink).get('device.priority', 0) or 0)
        except (TypeError, ValueError):
            priority = 0
        candidates.append((priority, name))
    if not candidates:
        return None
    return max(candidates)[1]


def resolve_redirect_target(*, device: str | None, sinks,
                            remembered_node: str | None = None,
                            remembered_for: str | None = None,
                            external_device: str | None = None) -> RedirectTarget:
    """Where the headset-off sound goes, given the sinks in the graph now.

    In order: the saved *device*; the node.name it last resolved to
    (*remembered_node*, only while it was remembered for this same *device*);
    the Output channel's device (*external_device*) unless that is the headset
    itself; the best other output. ``RedirectTarget(None)`` when nothing
    qualifies.
    """
    sinks = list(sinks or [])
    device = _str(device)
    cands = [(_node_name(s), _str(_props(s).get('node.nick', ''))) for s in sinks]
    by_name = {name: s for s, (name, _) in zip(sinks, cands) if name}

    if device:
        found = resolve_device_name(device, cands)
        if found:
            return RedirectTarget(found, SOURCE_DEVICE)
        remembered = _str(remembered_node)
        if remembered and _str(remembered_for) == device:
            found = resolve_device_name(remembered, cands)
            if found:
                return RedirectTarget(found, SOURCE_REMEMBERED)

    external = _str(external_device)
    if external:
        found = resolve_device_name(external, cands)
        if found and not is_headset_sink(by_name.get(found)):
            return RedirectTarget(found, SOURCE_OUTPUT)

    found = fallback_output_sink(sinks)
    if found:
        return RedirectTarget(found, SOURCE_AUTO)
    return RedirectTarget(None)


def resolve_for_settings(settings, sinks) -> RedirectTarget:
    """:func:`resolve_redirect_target` fed from a GeneralSettings (or a dict)."""
    if isinstance(settings, dict):
        get = settings.get
    else:
        def get(key):
            return getattr(settings, key, None)
    return resolve_redirect_target(
        device=get('redirect_audio_on_disconnect_device'),
        remembered_node=get('redirect_audio_on_disconnect_node'),
        remembered_for=get('redirect_audio_on_disconnect_node_for'),
        external_device=get('external_output_device'),
        sinks=sinks,
    )


# general_settings.yaml is re-read by the router on every pulse event; parsing
# YAML each time is wasted work for values that change a few times a year.
_cache: dict = {'key': None, 'value': {}}


def read_redirect_settings() -> dict:
    """The redirect-related keys of general_settings.yaml, cached on mtime.

    For processes that do not hold a GeneralSettings (the router). Missing or
    unreadable file: an empty dict, which reads as "redirect off".
    """
    from arctis_sound_manager import settings as settings_mod
    path = settings_mod.SETTINGS_FOLDER / 'general_settings.yaml'
    try:
        st = path.stat()
    except OSError:
        return {}
    key = (str(path), st.st_mtime_ns, st.st_size)
    if _cache['key'] == key:
        return dict(_cache['value'])
    value: dict = {}
    try:
        from ruamel.yaml import YAML
        raw = YAML(typ='safe').load(path) or {}
        if isinstance(raw, dict):
            value = {k: raw.get(k) for k in _SETTING_KEYS}
    except Exception:  # noqa: BLE001 — unreadable settings mean "redirect off"
        value = {}
    _cache.update(key=key, value=value)
    return dict(value)
