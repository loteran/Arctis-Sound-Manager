"""Log observer (S3): tails each source and counts normalised lines."""
from __future__ import annotations

import os
import subprocess
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field

from .normalise import normalise_line
from .target import LogSource, Target

TRACEBACK = "Traceback (most recent call last)"


@dataclass
class LogLine:
    ts: float
    role: str
    raw: str


@dataclass
class LogStore:
    lines: list[LogLine] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def add(self, role: str, raw: str, ts: float | None = None) -> None:
        with self._lock:
            self.lines.append(LogLine(ts if ts is not None else time.time(), role, raw))

    def window(self, start: float, end: float) -> list[LogLine]:
        with self._lock:
            return [x for x in self.lines if start <= x.ts <= end]


def busiest_window(stamps: list[float], width: float = 60.0) -> int:
    """Largest number of stamps inside any sliding window of *width* seconds."""
    stamps = sorted(stamps)
    best = j = 0
    for i, t in enumerate(stamps):
        while t - stamps[j] > width:
            j += 1
        best = max(best, i - j + 1)
    return best


def analyse_logs(lines: list[LogLine], duration: float, max_per_min: float = 6.0
                 ) -> list[dict]:
    """Flood and traceback findings (S3) for the lines of the rest window."""
    groups: dict[tuple[str, str], list[LogLine]] = defaultdict(list)
    tracebacks: list[tuple[str, LogLine, str]] = []
    pending: dict[str, LogLine] = {}
    for ln in lines:
        text = ln.raw.rstrip("\n")
        if TRACEBACK in text:
            pending[ln.role] = ln
            continue
        start = pending.get(ln.role)
        if start is not None and text[:1] not in (" ", "\t") and text.strip():
            tracebacks.append((ln.role, start, text.strip()))   # the exception line
            del pending[ln.role]
            continue
        norm = normalise_line(text)
        if norm:
            groups[(ln.role, norm)].append(ln)
    for role, start in pending.items():
        tracebacks.append((role, start, "(traceback not terminated)"))
    out: list[dict] = []
    width = min(60.0, max(duration, 1.0))
    for (role, norm), items in groups.items():
        per_min = busiest_window([i.ts for i in items], width) * 60.0 / width
        if per_min > max_per_min:
            out.append({"rule": "S3", "role": role, "kind": "log-flood", "key": norm[:200],
                        "count": len(items), "rate": per_min,
                        "examples": [i.raw.rstrip("\n")[:200] for i in items[:3]]})
    seen: dict[tuple[str, str], dict] = {}
    for role, start, exc in tracebacks:
        key = normalise_line(exc)[:200]
        item = seen.setdefault((role, key), {
            "rule": "S3", "role": role, "kind": "traceback", "key": key, "count": 0,
            "rate": 0.0, "examples": []})
        item["count"] += 1
        if len(item["examples"]) < 3:
            item["examples"].append(exc[:200])
    for item in seen.values():
        item["rate"] = item["count"] * 60.0 / max(duration, 1.0)
    return out + list(seen.values())


class LogObserver:
    def __init__(self, target: Target, store: LogStore):
        self.target = target
        self.store = store
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._procs: list[subprocess.Popen] = []

    def start(self) -> None:
        for src in self.target.log_sources:
            fn = self._tail_file if src.kind == "file" else self._follow_journal
            t = threading.Thread(target=fn, args=(src,), daemon=True, name=f"log-{src.role}")
            t.start()
            self._threads.append(t)

    def _tail_file(self, src: LogSource) -> None:
        # Start at the end of the file: lines from before the observer existed
        # are startup history. Reopen when the file is replaced or truncated.
        pos = os.path.getsize(src.ref) if os.path.exists(src.ref) else 0
        ino = None
        while not self._stop.is_set():
            try:
                st = os.stat(src.ref)
                if ino is not None and (st.st_ino != ino or st.st_size < pos):
                    pos = 0
                ino = st.st_ino
                if st.st_size > pos:
                    with open(src.ref, "r", errors="replace") as fh:
                        fh.seek(pos)
                        data = fh.read()
                        pos = fh.tell()
                    for line in data.splitlines():
                        self.store.add(src.role, line)
            except OSError:
                pass
            self._stop.wait(0.2)

    def _follow_journal(self, src: LogSource) -> None:
        proc = subprocess.Popen(
            ["journalctl", "--user", "-f", "-n", "0", "-o", "cat", "-u", src.ref],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self._procs.append(proc)
        self.target.ignore_pids.add(proc.pid)
        assert proc.stdout
        for line in proc.stdout:
            self.store.add(src.role, line)

    def stop(self) -> None:
        self._stop.set()
        for p in self._procs:
            p.terminate()
