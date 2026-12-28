# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later
"""The DualSense as a sound card, Qt-free.

Its sink has four channels: the first two are the speaker (or the headphone
jack once something is plugged in), the other two the vibration motors. Each
pair has a level of its own here. Games send sounds straight to that sink, so
the streams that ask for it are left where they are by everything in ASM that
moves streams (:func:`asks_for_gamepad`).
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, NamedTuple

logger = logging.getLogger(__name__)

_SONY = 0x054C
_PRODUCTS = (0x0CE6, 0x0DF2)        # DualSense, DualSense Edge

# Part -> its channels. "all": under a card profile without the four channels.
_PARTS_4 = {"speaker": slice(0, 2), "haptics": slice(2, 4)}

LEVELS_FILE = (Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
               / "arctis_manager" / "gamepad_volumes.json")


class Level(NamedTuple):
    volume: int          # percent
    muted: bool


def _usb_id(props: Any, key: str) -> int | None:
    try:
        return int(str(props.get(key)), 16)
    except (AttributeError, TypeError, ValueError):
        return None


def is_gamepad(sink: Any) -> bool:
    """By its USB id: DS5Dongle and WirePlumber's rules rename the node."""
    props = getattr(sink, "proplist", None)
    return (_usb_id(props, "device.vendor.id") == _SONY
            and _usb_id(props, "device.product.id") in _PRODUCTS)


def gamepad_sink(sinks: list) -> Any | None:
    """The controller's sink, the one with all four channels first."""
    pads = [s for s in sinks if is_gamepad(s)]
    return next((s for s in pads if len(s.volume.values) == 4), pads[0] if pads else None)


def asks_for_gamepad(props: Any, sinks: list) -> str | None:
    """The controller's sink name, when the stream itself asks for it.

    A game does for the sounds of the controller; its others go elsewhere.
    PulseAudio clients may name the sink by its number.
    """
    target = props.get("target.object") or props.get("node.target")
    if not target:
        return None
    target = str(target)
    return next((s.name for s in sinks if is_gamepad(s)
                 and target in (s.name, s.proplist.get("node.name"), str(s.index))), None)


def _parts(sink: Any) -> dict[str, slice]:
    count = len(sink.volume.values)
    return _PARTS_4 if count == 4 else {"all": slice(0, count)}


def read_levels() -> dict[str, Level]:
    """The levels last set in ASM."""
    try:
        data = json.loads(LEVELS_FILE.read_text())
        return {part: Level(max(0, min(100, int(v["volume"]))), bool(v.get("muted")))
                for part, v in data.items()}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return {}


def _write_levels(levels: dict[str, Level]) -> None:
    LEVELS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = LEVELS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({part: level._asdict() for part, level in levels.items()}))
    os.replace(tmp, LEVELS_FILE)


def levels_of(sink: Any, saved: dict[str, Level]) -> dict[str, Level]:
    """The levels on *sink*. A muted part is silent there and has its volume in
    *saved*; one that is heard again was changed by something else."""
    out = {}
    for part, channels in _parts(sink).items():
        values = sink.volume.values[channels]
        now = round(sum(values) / len(values) * 100) if values else 0
        kept = saved.get(part)
        out[part] = kept if kept and kept.muted and now == 0 else Level(now, False)
    return out


def _channel_values(sink: Any, levels: dict[str, Level]) -> list[float]:
    """The sink's channel volumes with *levels* put in; the others stay."""
    values = list(sink.volume.values)
    for part, channels in _parts(sink).items():
        level = levels.get(part)
        if level is not None:
            share = 0.0 if level.muted else level.volume / 100.0
            values[channels] = [share] * len(values[channels])
    return values


def _apply(pulse: Any, sink: Any, values: list[float]) -> None:
    import pulsectl
    pulse.volume_set(sink, pulsectl.PulseVolumeInfo(values))


def set_part(pulse: Any, part: str, *, volume: int | None = None,
             muted: bool | None = None) -> None:
    """Move one slider of the card, or press one of its mute buttons."""
    sink = gamepad_sink(pulse.sink_list())
    if sink is None or part not in _parts(sink):
        return
    saved = read_levels()
    current = levels_of(sink, saved)
    level = current[part]
    if volume is not None:
        level = level._replace(volume=max(0, min(100, int(volume))))
    if muted is not None:
        level = level._replace(muted=bool(muted))
    changed = {part: level}
    # The desktop muted all of it: hearing one part again is not the others.
    unmute = bool(sink.mute) and muted is False
    if unmute:
        changed |= {p: lv._replace(muted=True) for p, lv in current.items() if p != part}
    _apply(pulse, sink, _channel_values(sink, changed))
    if unmute:
        pulse.mute(sink, False)
    _write_levels(saved | changed)


def restore(pulse: Any, sink: Any) -> bool:
    """Give a controller that has just come back the levels it had: nothing
    else remembers them. Returns whether they changed."""
    values = _channel_values(sink, read_levels())
    if all(abs(a - b) < 0.005 for a, b in zip(values, sink.volume.values)):
        return False
    _apply(pulse, sink, values)
    logger.info("Controller: levels put back on %s", sink.name)
    return True
