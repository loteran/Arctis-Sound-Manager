# SPDX-License-Identifier: GPL-3.0-or-later
"""Per-channel device lists, shared by the tray and asm-cli cycle.

A key is optional. Desktops without the GlobalShortcuts portal can bind the
command directly, even when the tray is not running.
"""
from __future__ import annotations

import json
from pathlib import Path

from arctis_sound_manager.device_cycle import CHANNELS, cycle_device
from arctis_sound_manager.remote_control import RemoteError

CONFIG_FILE = Path.home() / ".config" / "arctis_manager" / "device_shortcuts.json"


def _valid_entry(channel, entry) -> bool:
    if channel not in CHANNELS or not isinstance(entry, dict):
        return False
    devices = entry.get("devices")
    return (isinstance(entry.get("key", ""), str)
            and isinstance(devices, list) and len(devices) >= 2
            and all(isinstance(d, str) for d in devices)
            and len(set(devices)) == len(devices)
            and (channel not in ("micro", "output") or "" not in devices))


def load_shortcuts() -> dict:
    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    result = {}
    for channel, entry in data.items():
        if _valid_entry(channel, entry):
            result[channel] = {"devices": entry["devices"], "key": entry.get("key", "")}
            if entry.get("hyprland") is True and entry.get("key"):
                result[channel]["hyprland"] = True
    return result


def save_shortcuts(config: dict) -> None:
    seen = set()
    for channel, entry in config.items():
        if not _valid_entry(channel, entry):
            raise ValueError(f"Invalid device list for {channel}")
        key = entry.get("key", "")
        if key:
            trigger = portal_trigger(key)
            if not trigger or trigger in seen:
                raise ValueError(f"Invalid or duplicate shortcut: {key}")
            seen.add(trigger)
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(config, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(CONFIG_FILE)


def cycle_configured(channel: str) -> str:
    entry = load_shortcuts().get(channel)
    if entry is None:
        raise RemoteError(f"choose devices for {channel} in Settings → Device shortcuts first")
    return cycle_device(channel, entry["devices"])


def portal_trigger(text: str) -> str:
    """Qt PortableText to a single XDG shortcut, or '' when not representable.

    In particular Qt calls the key usually produced by F16 on Linux 'Launch (7)'.
    Keep it distinct from a literal F16 keysym, and never grab a plain typing key.
    """
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QKeySequence

    seq = QKeySequence.fromString(text, QKeySequence.SequenceFormat.PortableText)
    if seq.count() != 1:
        return ""
    chord = seq[0]
    key, mods = chord.key(), chord.keyboardModifiers()
    mod = Qt.KeyboardModifier
    if mods & (mod.KeypadModifier | mod.GroupSwitchModifier):
        return ""
    parts = [name for flag, name in ((mod.ControlModifier, "CTRL"), (mod.AltModifier, "ALT"),
                                      (mod.ShiftModifier, "SHIFT"), (mod.MetaModifier, "LOGO"))
             if mods & flag]
    if Qt.Key.Key_F1 <= key <= Qt.Key.Key_F35:
        symbol = f"F{int(key) - int(Qt.Key.Key_F1) + 1}"
    elif Qt.Key.Key_Launch0 <= key <= Qt.Key.Key_LaunchF:
        symbol = f"XF86Launch{int(key) - int(Qt.Key.Key_Launch0):X}"
    elif key in (Qt.Key.Key_Tools, Qt.Key.Key_MicMute, Qt.Key.Key_TouchpadToggle,
                 Qt.Key.Key_TouchpadOn, Qt.Key.Key_TouchpadOff):
        # Linux's evdev map can deliver F13 and F20–F23 as special keys.
        symbol = {Qt.Key.Key_Tools: "XF86Tools", Qt.Key.Key_MicMute: "XF86AudioMicMute",
                  Qt.Key.Key_TouchpadToggle: "XF86TouchpadToggle",
                  Qt.Key.Key_TouchpadOn: "XF86TouchpadOn",
                  Qt.Key.Key_TouchpadOff: "XF86TouchpadOff"}[key]
    elif mods & (mod.ControlModifier | mod.AltModifier | mod.MetaModifier):
        symbol = {Qt.Key.Key_Space: "space", Qt.Key.Key_Return: "Return",
                  Qt.Key.Key_Home: "Home", Qt.Key.Key_End: "End",
                  Qt.Key.Key_Up: "Up", Qt.Key.Key_Down: "Down",
                  Qt.Key.Key_Left: "Left", Qt.Key.Key_Right: "Right",
                  Qt.Key.Key_PageUp: "Prior", Qt.Key.Key_PageDown: "Next",
                  Qt.Key.Key_Insert: "Insert", Qt.Key.Key_Delete: "Delete",
                  Qt.Key.Key_Minus: "minus", Qt.Key.Key_Equal: "equal",
                  Qt.Key.Key_Comma: "comma", Qt.Key.Key_Period: "period"}.get(key)
        if 48 <= key <= 57 or 65 <= key <= 90:
            symbol = chr(key).lower()
    else:
        return ""
    return "+".join([*parts, symbol]) if symbol else ""
