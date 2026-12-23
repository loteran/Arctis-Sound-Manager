"""Event store shared by the observers; the rules slice it by time window."""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field


@dataclass
class Event:
    ts: float
    cat: str            # graph | proc | file | service | metadata
    role: str           # process role, or "unattributed"
    kind: str           # e.g. "added:Client", "spawn", "role-exit", "restart"
    key: str            # normalised identity (what is aggregated on)
    detail: str = ""    # raw example, for the report


@dataclass
class EventStore:
    events: list[Event] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def add(self, cat: str, role: str, kind: str, key: str, detail: str = "",
            ts: float | None = None) -> Event:
        ev = Event(ts if ts is not None else time.time(), cat, role, kind, key, detail)
        with self._lock:
            self.events.append(ev)
        return ev

    def window(self, start: float, end: float) -> list[Event]:
        with self._lock:
            return [e for e in self.events if start <= e.ts <= end]

    def last_ts(self, pred=None) -> float:
        with self._lock:
            for e in reversed(self.events):
                if pred is None or pred(e):
                    return e.ts
        return 0.0
