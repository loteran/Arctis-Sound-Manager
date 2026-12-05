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


def check(general_settings, *, headset_names: set[str], connected_device_ids: set[str],
          available_sinks: set[str]) -> list[Finding]:
    """Return the inconsistencies found in *general_settings* (no mutation).

    *available_sinks* is accepted for the caller's convenience and future
    rules; no current rule needs it, because a sink that is merely absent
    right now (headset off) is a legitimate value to keep.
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

    # (b) preferred headset not connected: legitimate (may be plugged later)
    preferred = getattr(general_settings, 'preferred_device', None)
    if isinstance(preferred, str) and preferred and preferred not in connected_device_ids:
        findings.append(Finding(
            'preferred_device', 'not connected', 'kept',
            f"preferred_device={preferred!r} is not among the connected devices "
            f"{sorted(connected_device_ids)!r}; kept in case it is plugged in later"))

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
