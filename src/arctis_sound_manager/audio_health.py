# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later
"""Detect a stalled PipeWire and decide how to repair it.

The loopback watchdog used to log "pw-dump unreadable this tick" and skip
forever when PipeWire wedged (#349, #445). This class keeps the bookkeeping:
how many ticks in a row failed, which repair step comes next, and whether the
rate limits allow an automatic repair. It is pure logic (clock and restart
function injected) so it is testable without a PipeWire.

Repair ladder: restart the filter-chain; if pw-dump still fails two ticks later,
restart WirePlumber. PipeWire itself is never restarted (project rule: it drops
every client's audio, Discord included).
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Callable

from arctis_sound_manager.watch.counters import note_asm_action

logger = logging.getLogger(__name__)

STALL_THRESHOLD = 3          # consecutive failed pw-dump ticks => stalled
STALL_THRESHOLD_AFTER_PULSE_TIMEOUT = 2   # ...when the pulse queue also timed out
PULSE_TIMEOUT_WINDOW_S = 60.0
STEP2_AFTER_TICKS = 2        # failing ticks after filter-chain before wireplumber
MAX_AUTO_REPAIRS_PER_HOUR = 2
COOLDOWN_S = 600.0

STEP_FILTER_CHAIN = "filter-chain"
STEP_WIREPLUMBER = "wireplumber"


class AudioHealth:
    def __init__(self, clock: Callable[[], float] = time.monotonic,
                 restart_fn: Callable[[str], bool] | None = None,
                 wall_clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._wall = wall_clock
        self._restart_fn = restart_fn
        self._lock = threading.RLock()
        self.consecutive_failures = 0
        self._stalled = False
        self._busy = False                  # a restart is executing right now
        self._step = 0                      # 0 idle, 1 filter-chain done, 2 wireplumber done
        self._ticks_since_step = 0
        self._sequence_starts: deque[float] = deque()
        self._cooldown_until = 0.0
        self._last_pulse_timeouts = 0
        self._last_pulse_timeout_at: float | None = None
        self.last_repair: dict | None = None

    # -- state ----------------------------------------------------------
    @property
    def state(self) -> str:
        with self._lock:
            if self._busy or (self._step == 1 and self.consecutive_failures > 0):
                return "repairing"
            return "stalled" if self._stalled else "ok"

    def last_repair_json(self) -> dict | None:
        with self._lock:
            return dict(self.last_repair) if self.last_repair else None

    # -- inputs ---------------------------------------------------------
    def record_pulse_timeouts(self, total: int, now: float | None = None) -> None:
        """Feed the audio-action queue's timeout counter (monotonic total)."""
        now = self._clock() if now is None else now
        with self._lock:
            if total > self._last_pulse_timeouts:
                self._last_pulse_timeout_at = now
                logger.warning("audio health: pulse queue timed out (%d total)", total)
            self._last_pulse_timeouts = total

    def record_pw_dump(self, ok: bool, now: float | None = None,
                       auto_repair: bool = True) -> str | None:
        """Record one watchdog tick. Returns the repair step the caller must
        now run (via :meth:`run_step`), or None."""
        now = self._clock() if now is None else now
        with self._lock:
            if ok:
                if self._stalled or self._step:
                    logger.info("audio health: pw-dump readable again, PipeWire recovered")
                    if self._step:
                        self._cooldown_until = max(self._cooldown_until, now + COOLDOWN_S)
                self.consecutive_failures = 0
                self._stalled = False
                self._step = 0
                self._ticks_since_step = 0
                return None

            self.consecutive_failures += 1
            threshold = STALL_THRESHOLD
            if (self._last_pulse_timeout_at is not None
                    and now - self._last_pulse_timeout_at <= PULSE_TIMEOUT_WINDOW_S):
                threshold = STALL_THRESHOLD_AFTER_PULSE_TIMEOUT
            if self.consecutive_failures < threshold:
                return None
            if not self._stalled:
                self._stalled = True
                logger.warning("audio health: PipeWire looks stalled (%d consecutive "
                               "pw-dump failures)", self.consecutive_failures)
            if self._step:
                self._ticks_since_step += 1

            if not auto_repair:
                return None
            if self._step == 0:
                if now < self._cooldown_until:
                    return None
                while self._sequence_starts and now - self._sequence_starts[0] >= 3600.0:
                    self._sequence_starts.popleft()
                if len(self._sequence_starts) >= MAX_AUTO_REPAIRS_PER_HOUR:
                    logger.warning("audio health: stalled but %d automatic repairs already "
                                   "ran this hour — not repairing again", MAX_AUTO_REPAIRS_PER_HOUR)
                    return None
                self._sequence_starts.append(now)
                self._step = 1
                self._ticks_since_step = 0
                logger.warning("audio health: auto-repair step 1, restarting the filter-chain")
                return STEP_FILTER_CHAIN
            if self._step == 1 and self._ticks_since_step >= STEP2_AFTER_TICKS:
                self._step = 2
                self._cooldown_until = now + COOLDOWN_S
                logger.warning("audio health: still stalled after the filter-chain restart, "
                               "auto-repair step 2, restarting WirePlumber")
                return STEP_WIREPLUMBER
            return None

    # -- actions --------------------------------------------------------
    def run_step(self, what: str, auto: bool = True) -> bool:
        """Execute one repair step (blocking; call off the event loop)."""
        note_asm_action(f"repair:{what}")
        with self._lock:
            self._busy = True
        ok = False
        try:
            ok = bool(self._restart_fn(what)) if self._restart_fn else False
        except Exception as exc:  # noqa: BLE001
            logger.error("audio health: restarting %s failed: %r", what, exc)
        finally:
            with self._lock:
                self._busy = False
                self.last_repair = {
                    "at": datetime.fromtimestamp(self._wall(), timezone.utc).isoformat(),
                    "what": what, "ok": ok, "auto": auto,
                }
        logger.info("audio health: %s restart %s (%s)", what,
                    "succeeded" if ok else "FAILED", "auto" if auto else "manual")
        return ok

    def repair_now(self) -> dict:
        """Manual repair: filter-chain then WirePlumber, ignoring cooldown and
        the hourly limit. Returns {"ok", "steps", "error"}."""
        steps: list[dict] = []
        error = None
        for what in (STEP_FILTER_CHAIN, STEP_WIREPLUMBER):
            ok = self.run_step(what, auto=False)
            steps.append({"what": what, "ok": ok})
            if not ok:
                error = f"restart of {what} failed"
        with self._lock:
            # A manual run must not leave the automatic ladder half-way.
            self._step = 0
            self._ticks_since_step = 0
        return {"ok": error is None, "steps": steps, "error": error}
