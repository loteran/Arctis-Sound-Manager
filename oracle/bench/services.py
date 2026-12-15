"""Bench-only observer: the ``systemctl`` shim event log (S1: service restarts)."""
from __future__ import annotations

import json
import threading
from pathlib import Path

from ..observe.events import EventStore
from ..observe.rules import service_events


class ServiceObserver:
    def __init__(self, log: Path, store: EventStore):
        self.log = log
        self.store = store
        self.records: list[dict] = []
        self._pos = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def poll(self) -> None:
        try:
            with open(self.log, "r") as fh:
                fh.seek(self._pos)
                data = fh.read()
                self._pos = fh.tell()
        except OSError:
            return
        for line in data.splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            self.records.append(rec)
            for ts, role, verb, units in service_events([rec]):
                self.store.add("service", role, f"service {verb}", units,
                               " ".join(rec["argv"]), ts)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True, name="service-observer")
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(0.2):
            self.poll()

    def stop(self) -> None:
        self._stop.set()
        self.poll()
