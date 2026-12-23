# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later
"""Consistency check of GeneralSettings, run once at daemon start.

Report #444 had a settings file that contradicted itself: the "external
output" was the headset itself and ``preferred_device`` named a headset that
was not plugged in. Nothing was wrong enough to crash, so nothing said why
audio ended up where it did. This module finds such contradictions, repairs
the ones that are plainly mistakes, and reports every one so the bug reporter
can show them.

Pure functions: everything the check needs from the live system is passed in,
so it is testable without D-Bus or PipeWire and cannot hang on either.

Intended call (CoreEngine, once the first device scan has run, so that
connected ids and sinks are known)::

    findings = settings_sanity.check(
        self.general_settings,
        headset_names={...},            # device_name(s), sink descriptions
        connected_device_ids={...},     # the ids preferred_device is matched on
        available_sinks={...},          # sink names currently in PipeWire
    )
    if settings_sanity.apply(self.general_settings, findings):
        self.general_settings.write_to_file()
    self._settings_findings = [f.message for f in findings]
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from arctis_sound_manager.settings import SettingType, validate_config_setting_value

# Redirecting *away* from the headset must not point at the headset: the
# daemon would "redirect" to the very sink that just vanished (or to ASM's own
# virtual sink), which does nothing and hides the real fallback.
_OUTPUT_KEYS = ('external_output_device', 'redirect_audio_on_disconnect_device')
_ASM_SINK_RE = re.compile(
    r'^(Arctis_(Game|Chat|Media|Aux)|effect_input\.sonar-.*)$', re.IGNORECASE)


@dataclass(frozen=True)
class Finding:
    key: str
    problem: str
    action: str          # "cleared" | "reset" | "kept"
    message: str         # English, for logs and bug reports
    # What apply() writes back for "cleared"/"reset"; unused for "kept".
    new_value: object = None


def _is_headset_itself(value: str, headset_names: set[str]) -> bool:
    if _ASM_SINK_RE.match(value):
        return True
    folded = value.strip().casefold()
    return any(folded == n.strip().casefold() for n in headset_names if n)


def _default_of(config):
    return getattr(config, 'default_value', None)


def same_model_unit(preferred_id: str, connected_ids) -> str | None:
    """The connected unit a port-bound preferred_device still means, or None.

    A preferred id is ``vendor:product@bus-ports``: moving the unit to another
    USB port (or a hub) changes the suffix and the preference matched nothing,
    although the very same headset was plugged in. With exactly one unit of
    that model connected, it is the one; with two, the port is what tells them
    apart and nothing is guessed.
    """
    if not isinstance(preferred_id, str) or not preferred_id:
        return None
    model = preferred_id.split('@', 1)[0]
    same = {i for i in connected_ids if isinstance(i, str) and i.split('@', 1)[0] == model}
    return next(iter(same)) if len(same) == 1 else None


def preferred_device_finding(general_settings, connected_device_ids) -> Finding | None:
    """The finding for a preferred headset that is not plugged in right now."""
    preferred = getattr(general_settings, 'preferred_device', None)
    if not (isinstance(preferred, str) and preferred) or preferred in connected_device_ids \
            or same_model_unit(preferred, connected_device_ids) is not None:
        return None
    return Finding(
        'preferred_device', 'not connected', 'kept',
        f"preferred_device={preferred!r} is not among the connected devices "
        f"{sorted(connected_device_ids)!r}; kept in case it is plugged in later")


def live_findings(general_settings, connected_device_ids, sink_ids) -> list[Finding]:
    """The findings that describe the system as it is now rather than a fix
    already made: an absent preferred headset, an absent disconnect device.
    They stop being true on their own (a device plugged in, a TV switched on),
    so the caller re-evaluates them instead of showing the start-up answer for
    the whole session. Always the "kept" findings of check()."""
    found = [preferred_device_finding(general_settings, connected_device_ids),
             disconnect_device_finding(general_settings, sink_ids)]
    return [f for f in found if f is not None]


def disconnect_device_finding(general_settings, sink_ids) -> Finding | None:
    """The finding for a disconnect device that matches no output right now.

    Reported so the user can see why the headset-off sound went elsewhere, but
    kept: the device may just be unplugged or the TV switched off. Transient by
    nature: at boot an HDMI output often appears a few seconds after the
    daemon starts, so the caller re-evaluates it rather than showing the
    start-up answer for the whole session.
    """
    device = getattr(general_settings, 'redirect_audio_on_disconnect_device', None)
    if not (isinstance(device, str) and device
            and getattr(general_settings, 'redirect_audio_on_disconnect', False) is True):
        return None
    from arctis_sound_manager.pw_utils import resolve_device_name
    remembered = getattr(general_settings, 'redirect_audio_on_disconnect_node', None)
    remembered_for = getattr(general_settings, 'redirect_audio_on_disconnect_node_for', None)
    found = resolve_device_name(device, sink_ids)
    if not found and isinstance(remembered, str) and remembered and remembered_for == device:
        found = resolve_device_name(remembered, sink_ids)
    if found:
        return None
    return Finding(
        'redirect_audio_on_disconnect_device', 'matches no output', 'kept',
        f"redirect_audio_on_disconnect_device={device!r} matches no output right "
        "now; kept (it may be unplugged or switched off). Until it is back, the "
        "headset-off sound goes to the Output channel's device or the best other "
        "output — pick the device again in Settings if it was renamed")


def check(general_settings, *, headset_names: set[str], connected_device_ids: set[str],
          available_sinks: set[str],
          sink_ids: list[tuple[str, str]] | None = None) -> list[Finding]:
    """Return the inconsistencies found in *general_settings* (no mutation).

    *available_sinks* is accepted for the caller's convenience and future
    rules. *sink_ids* — ``(node.name, node.nick)`` of the sinks in the graph —
    lets the disconnect device be checked: one that matches nothing is only
    reported, never cleared, because an unplugged device is a legitimate value
    to keep.
    """
    from arctis_sound_manager.settings import GeneralSettings
    findings: list[Finding] = []

    # (a) an output that "redirects" to the headset itself
    for key in _OUTPUT_KEYS:
        value = getattr(general_settings, key, None)
        if isinstance(value, str) and value and _is_headset_itself(value, headset_names):
            findings.append(Finding(
                key, 'names the headset itself', 'cleared',
                f"{key}={value!r} is the headset itself (or one of ASM's own sinks); "
                "redirecting away from the headset to the headset does nothing — cleared",
                new_value=''))

    # (a2) a disconnect device that matches no output right now (see
    # disconnect_device_finding).
    if (sink_ids is not None
            and not any(f.key == 'redirect_audio_on_disconnect_device' for f in findings)):
        missing = disconnect_device_finding(general_settings, sink_ids)
        if missing is not None:
            findings.append(missing)

    # (b) preferred headset not connected: legitimate (may be plugged later)
    missing = preferred_device_finding(general_settings, connected_device_ids)
    if missing is not None:
        findings.append(missing)

    # (c) numbers outside the range their declaration allows
    idle = getattr(general_settings, 'headset_idle_off_minutes', 0)
    if type(idle) is not int or idle < 0:
        findings.append(Finding(
            'headset_idle_off_minutes', 'negative or not a number', 'reset',
            f"headset_idle_off_minutes={idle!r} is not a number of minutes >= 0 — reset to 0",
            new_value=0))
    for config in GeneralSettings.settings_config + GeneralSettings.dac_settings_config:
        if config.name == 'headset_idle_off_minutes':
            continue    # checked above: any minutes >= 0 is valid there, not just the GUI's choices
        if config.type not in (SettingType.SLIDER, SettingType.BUTTON_GROUP):
            continue
        value = getattr(general_settings, config.name, None)
        if value is None or validate_config_setting_value(config, value):
            continue
        default = _default_of(config)
        findings.append(Finding(
            config.name, 'outside its allowed range', 'reset',
            f"{config.name}={value!r} is outside its allowed range — reset to {default!r}",
            new_value=default))
    return findings


def apply(general_settings, findings: list[Finding]) -> bool:
    """Apply the "cleared"/"reset" findings; True when something changed."""
    changed = False
    for f in findings:
        if f.action not in ('cleared', 'reset'):
            continue
        if getattr(general_settings, f.key, None) != f.new_value:
            setattr(general_settings, f.key, f.new_value)
            changed = True
    return changed
