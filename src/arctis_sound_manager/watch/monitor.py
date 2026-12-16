# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later
"""Per-process behaviour monitor (off unless the setting is on).

Every INTERVAL seconds it looks at its own process's counters and, only if
something new turned up, appends it to this role's findings file.  A tick with
nothing to report touches no file, spawns nothing and opens no connection:
the monitor must itself obey S1.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from collections import deque

from . import counters, store
from .judge import (Limits, LogFloodHandler, Sample, judge_s1, judge_s2,
                    judge_s3, read_self_sample)

INTERVAL = 60.0
_ENABLED_RE = re.compile(r"^behaviour_watch:\s*(true|yes|on)\b", re.I | re.M)

_mtime_cache: dict[str, tuple[tuple, bool]] = {}


def setting_enabled() -> bool:
    """behaviour_watch from general_settings.yaml (or ARCTIS_WATCH=1).

    A regex over the file, cached on (mtime, size): no YAML parser, no
    settings import, so the lightweight helper processes stay light.
    """
    if os.environ.get("ARCTIS_WATCH", "").strip().lower() in ("1", "true", "yes", "on"):
        return True
    try:
        from arctis_sound_manager.constants import SETTINGS_FOLDER
        f = SETTINGS_FOLDER / "general_settings.yaml"
        st = os.stat(f)
        sig = (st.st_mtime_ns, st.st_size, st.st_ino)
        hit = _mtime_cache.get(str(f))
        if hit and hit[0] == sig:
            return hit[1]
        val = bool(_ENABLED_RE.search(f.read_text(encoding="utf-8", errors="replace")))
        _mtime_cache[str(f)] = (sig, val)
        return val
    except Exception:
        return False


class WatchMonitor:
    def __init__(self, role: str, *, interval: float = INTERVAL, limits: Limits | None = None,
                 enabled_fn=setting_enabled, clock=time.time, sampler=read_self_sample,
                 settings_mtime_fn=None) -> None:
        self.role = role
        self.interval = interval
        self.limits = limits or Limits()
        self._enabled_fn = enabled_fn
        self._clock = clock
        self._sampler = sampler
        self._settings_mtime_fn = settings_mtime_fn or _settings_mtime
        self._samples: deque[Sample] = deque(maxlen=240)
        self._handler: LogFloodHandler | None = None
        self._last_s3 = clock()
        self._last_mtime: float | None = None
        self._reported: dict[tuple, float] = {}     # key -> magnitude last written
        self._enabled = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # -- pure-ish pieces ---------------------------------------------------

    def _magnitude(self, f: dict) -> float:
        return float(f.get("per_min") or f.get("value") or 1.0)

    def _is_new(self, f: dict) -> bool:
        """New key, or at least twice as bad as when last written."""
        k = (f["rule"], f["kind"], f["key"])
        mag = self._magnitude(f)
        prev = self._reported.get(k)
        if prev is None or mag >= prev * 2:
            self._reported[k] = mag
            return True
        return False

    def evaluate(self, now: float | None = None) -> list[dict]:
        """All findings for this instant (S1 over the ring, S2 over samples)."""
        now = self._clock() if now is None else now
        entries = counters.snapshot(now)
        observed = min(counters.RING_SECONDS, now - counters.started_at())
        out = judge_s1(entries, now, self.limits, observed_s=observed)
        out += judge_s2(list(self._samples), now, self.limits)
        return out

    def _watch_settings_file(self) -> None:
        m = self._settings_mtime_fn()
        if m is None:
            return
        if self._last_mtime is not None and m > self._last_mtime:
            counters.note_user_action("settings-file", ts=m)
        self._last_mtime = m

    # -- one tick ----------------------------------------------------------

    def tick(self) -> list[dict]:
        """Run one evaluation if the setting is on.  Returns what was written."""
        now = self._clock()
        self._watch_settings_file()
        on = bool(self._enabled_fn())
        if on != self._enabled:
            self._enabled = on
            self._switch(on, now)
        if not on:
            return []
        smp = self._sampler(now)
        if smp is not None:
            self._samples.append(smp)
        findings = self.evaluate(now)
        if self._handler is not None:
            counts = self._handler.drain()
            findings += judge_s3(counts, now - self._last_s3, self.limits)
            self._last_s3 = now
        written = []
        for f in findings:
            if self._is_new(f):
                rec = {"type": "finding", "t": int(now), "role": self.role, **f}
                try:
                    store.append(self.role, rec)
                    written.append(rec)
                except OSError:
                    pass
        return written

    def _switch(self, on: bool, now: float) -> None:
        root = logging.getLogger()
        if on:
            self._handler = LogFloodHandler()
            root.addHandler(self._handler)
            self._last_s3 = now
            self._reported.clear()
            try:
                store.append(self.role, {"type": "start", "t": int(now), "role": self.role,
                                         "pid": os.getpid()})
            except OSError:
                pass
        else:
            if self._handler is not None:
                root.removeHandler(self._handler)
                self._handler = None
            self._samples.clear()

    # -- thread ------------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="asm-watch", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        self._stop.wait(self.interval)
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:
                logging.getLogger(__name__).debug("watch tick failed", exc_info=True)
            self._stop.wait(self.interval)

    def stop(self) -> None:
        self._stop.set()


def _settings_mtime() -> float | None:
    """Newest mtime of the settings folder and general_settings.yaml."""
    try:
        from arctis_sound_manager.constants import SETTINGS_FOLDER
        best = None
        for p in (SETTINGS_FOLDER, SETTINGS_FOLDER / "general_settings.yaml"):
            try:
                m = os.stat(p).st_mtime
            except OSError:
                continue
            best = m if best is None else max(best, m)
        return best
    except Exception:
        return None


_monitor: WatchMonitor | None = None


def start(role: str) -> WatchMonitor:
    """Install the counters and start this process's monitor thread."""
    global _monitor
    counters.install(role)
    counters.note_asm_action("startup")
    if _monitor is None:
        _monitor = WatchMonitor(role)
        _monitor.start()
    return _monitor
