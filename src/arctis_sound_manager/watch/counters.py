# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later
"""In-process activity counters: always on, no I/O, bounded memory.

Everything ASM does that costs something outside its own process is recorded
here with a timestamp, in a ring that keeps the last RING_SECONDS:

* ``spawn``      a subprocess was started (any ``subprocess`` call, caught
                 once through the interpreter's audit hook rather than at each
                 of the ~100 call sites; this covers ``pw_utils._pw_run``,
                 ``service_control``, the loopback manager, ducking, the
                 stream guard's pw-mon, the updater, and so on),
* ``dbus-open``  a D-Bus connection was opened (``MessageBus.connect``),
* ``pulse-open`` a PulseAudio/PipeWire-pulse connection was opened
                 (``pulsectl.Pulse.connect``).

and three kinds of *marker* that explain activity away: ``user`` (a setting
changed, a command was run), ``asm`` (ASM acted on its own: a repair, a
restart) and ``event`` (the world moved: a headset connected, a stream
appeared).  Activity with no marker in the QUIET seconds before it happened
while "nothing was going on", which is what the behaviour watch calls out.

Nothing here writes to disk or talks to another process.  Command lines are
reduced to a harmless key (program plus up to two verbs/flags), so neither a
home path nor a serial number can end up in a counter.
"""
from __future__ import annotations

import os
import re
import sys
import threading
import time
from collections import Counter, deque
from typing import NamedTuple

RING_SECONDS = 15 * 60
RING_MAX = 8192

ACTIVITY_KINDS = ("spawn", "dbus-open", "pulse-open")
MARKER_KINDS = ("user", "asm", "event")


class Entry(NamedTuple):
    ts: float
    kind: str
    key: str


_ring: deque[Entry] = deque(maxlen=RING_MAX)
_role = "unknown"
_started_at = time.time()

_WORD = re.compile(r"^-{0,2}[a-z][a-z0-9_-]{0,23}$")


def set_role(role: str) -> None:
    global _role
    _role = role


def role() -> str:
    return _role


def started_at() -> float:
    return _started_at


def normalise_command(argv) -> str:
    """argv -> 'program verb verb' with every path, node name or id dropped.

    Keeps argv[0]'s basename and, after it, up to two tokens that look like a
    subcommand or flag (lowercase words, optionally dashed).  The first token
    that does not (a path, a node.name with dots, a number, a serial) ends the
    key.
    """
    try:
        if isinstance(argv, (str, bytes, os.PathLike)):
            argv = [os.fsdecode(argv)]
        argv = [os.fsdecode(a) for a in argv]
    except Exception:
        return "?"
    if not argv:
        return "?"
    parts = [os.path.basename(argv[0]) or "?"]
    for tok in argv[1:]:
        if len(parts) >= 3 or not _WORD.match(tok):
            break
        parts.append(tok)
    return " ".join(parts)


def record(kind: str, key: str, ts: float | None = None) -> None:
    _ring.append(Entry(time.time() if ts is None else ts, kind, key))


def note_user_action(kind: str, ts: float | None = None) -> None:
    """The user changed something (D-Bus setter, GUI control, asm-cli command)."""
    record("user", kind, ts)


def note_asm_action(kind: str, ts: float | None = None) -> None:
    """ASM acted on its own account (watchdog repair, restart, startup)."""
    record("asm", kind, ts)


def note_event(kind: str, ts: float | None = None) -> None:
    """Something outside ASM happened (headset plugged, stream appeared)."""
    record("event", kind, ts)


def snapshot(now: float | None = None, window: float = RING_SECONDS) -> list[Entry]:
    now = time.time() if now is None else now
    cutoff = now - window
    return [e for e in list(_ring) if e.ts >= cutoff]


def reset() -> None:
    _ring.clear()


def summarize(now: float | None = None, window: float = RING_SECONDS) -> dict:
    """Counts for the bug-report spot check: {'spawn': {key: n}, ...}."""
    now = time.time() if now is None else now
    out: dict[str, dict[str, int]] = {}
    for e in snapshot(now, window):
        out.setdefault(e.kind, Counter())[e.key] += 1
    return {k: dict(v) for k, v in out.items()}


# --- hooks -------------------------------------------------------------------

_installed = False
_hook_registered = False
_orig_connect: dict[str, object] = {}


def _audit(event: str, args) -> None:
    if event != "subprocess.Popen" or not _installed:
        return
    try:
        record("spawn", normalise_command(args[1]))
    except Exception:
        pass


def install(role_name: str | None = None) -> None:
    """Start counting in this process.  Idempotent; touches no file."""
    global _installed, _hook_registered
    if role_name:
        set_role(role_name)
    if _installed:
        return
    _installed = True
    if not _hook_registered:
        # Audit hooks cannot be removed; uninstall() just mutes this one.
        sys.addaudithook(_audit)
        _hook_registered = True
    _wrap("dbus_next.aio.message_bus", "MessageBus", "connect", "dbus-open", is_async=True)
    _wrap("pulsectl", "Pulse", "connect", "pulse-open", is_async=False)


def uninstall() -> None:
    global _installed
    _installed = False
    for tag, (cls, name, orig) in list(_orig_connect.items()):
        setattr(cls, name, orig)
        del _orig_connect[tag]


def _wrap(module: str, cls_name: str, attr: str, kind: str, is_async: bool) -> None:
    try:
        mod = __import__(module, fromlist=[cls_name])
        cls = getattr(mod, cls_name)
        orig = getattr(cls, attr)
    except Exception:
        return
    if getattr(orig, "_asm_counted", False):
        return
    # The key names who opened the connection: a pulse client name (ASM picks
    # them, e.g. "arctis-manager-osd"), or the function that called connect().
    # "Pulse.connect x176" in a user's report said a loop existed but not
    # where (#479). Neither can carry a path or a serial.
    def key_for(obj, frame) -> str:
        who = getattr(obj, "name", None) if not is_async else None
        if not isinstance(who, str) or not who:
            try:
                code = frame.f_code
                who = getattr(code, "co_qualname", code.co_name)
            except Exception:
                who = "?"
        return f"{cls_name}.{attr} {who[:60]}"

    # A plain function in both cases: connect() is a coroutine function, but
    # recording when it is *called* (in the caller's frame) rather than when
    # it is awaited names the caller, not asyncio.wait_for.
    def wrapper(self, *a, **k):
        try:
            record(kind, key_for(self, sys._getframe(1)))
        except Exception:
            record(kind, f"{cls_name}.{attr}")
        return orig(self, *a, **k)
    wrapper._asm_counted = True  # type: ignore[attr-defined]
    wrapper.__name__ = getattr(orig, "__name__", attr)
    wrapper.__doc__ = getattr(orig, "__doc__", None)
    setattr(cls, attr, wrapper)
    _orig_connect[f"{module}.{cls_name}.{attr}"] = (cls, attr, orig)
