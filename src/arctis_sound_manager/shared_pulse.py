"""One long-lived PulseAudio connection per process, for periodic reads.

Every pulsectl.Pulse opened and closed again is a client-new / client-change
/ client-remove event for each application subscribed to the server. ASM's
polls (output pickers, game detection, watchdog passes) did that every few
seconds, and Discord logged about 350 such events a minute around the clock
(#469). Code that runs on a timer borrows this connection instead:

    with shared_pulse.connection() as pulse:
        pulse.sink_list()

The connection is serialised by a re-entrant lock (pulsectl is not
thread-safe), checked with a cheap round trip before each use, and reopened
when PipeWire restarted underneath it. Not for event_listen() loops or long
waits: those keep their own connection.
"""
from __future__ import annotations

import logging
import threading
from contextlib import contextmanager
from typing import Iterator

logger = logging.getLogger(__name__)

CLIENT_NAME = "asm-shared"

_lock = threading.RLock()
_owner = None    # what pulsectl.Pulse() returned, closed on drop
_pulse = None    # what its __enter__ gave, handed to callers


def _drop() -> None:
    global _owner, _pulse
    owner, _owner, _pulse = _owner, None, None
    if owner is not None:
        try:
            owner.__exit__(None, None, None)
        except Exception:
            pass


def _open():
    global _owner, _pulse
    import pulsectl
    _owner = pulsectl.Pulse(CLIENT_NAME)
    _pulse = _owner.__enter__()
    return _pulse


def _alive(pulse) -> bool:
    if getattr(pulse, "connected", True) is False:
        return False
    try:
        pulse.server_info()
        return True
    except Exception as exc:
        logger.debug("shared pulse connection stale, reopening: %r", exc)
        return False


@contextmanager
def connection() -> Iterator:
    """The shared connection, held exclusively for the ``with`` block."""
    with _lock:
        pulse = _pulse
        if pulse is None or not _alive(pulse):
            _drop()
            pulse = _open()
        try:
            yield pulse
        except BaseException:
            if getattr(pulse, "connected", True) is False:
                _drop()
            raise


def sink_list() -> list:
    with connection() as pulse:
        return pulse.sink_list()


def close() -> None:
    with _lock:
        _drop()
