"""One long-lived PulseAudio connection for the GUI's periodic sink reads.

The output pickers re-read the sink list every few seconds. Each read used to
open its own pulsectl.Pulse and close it again, and every connect/disconnect
is a client-new / client-change / client-remove event for each app subscribed
to the server: Discord logged about 350 of them a minute, around the clock
(#469). Reusing one connection makes the polls invisible to other clients.
"""
from __future__ import annotations

import logging
import threading

logger = logging.getLogger(__name__)

CLIENT_NAME = "asm-gui-outputs"

_lock = threading.Lock()
_pulse = None


def _drop() -> None:
    global _pulse
    if _pulse is not None:
        try:
            _pulse.close()
        except Exception:
            pass
    _pulse = None


def sink_list() -> list:
    """The server's sinks, over the shared connection.

    Reconnects once if the connection went away (PipeWire restarted); raises
    when that fails too, like a fresh pulsectl.Pulse would.
    """
    global _pulse
    import pulsectl
    with _lock:
        for attempt in (0, 1):
            try:
                if _pulse is None or not getattr(_pulse, "connected", True):
                    _drop()
                    _pulse = pulsectl.Pulse(CLIENT_NAME)
                return _pulse.sink_list()
            except Exception as exc:
                _drop()
                if attempt:
                    raise
                logger.debug("shared pulse connection lost, reconnecting: %r", exc)
    return []


def close() -> None:
    with _lock:
        _drop()
