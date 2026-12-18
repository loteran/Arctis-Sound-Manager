"""Resource observer (S2): CPU, fds, threads and RSS of every role process."""
from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from statistics import mean

from .proc import ProcTracker
from .target import Target

CLK_TCK = os.sysconf("SC_CLK_TCK")


@dataclass
class Sample:
    ts: float
    ticks: int      # utime + stime
    rss_kb: int
    threads: int
    fds: int


@dataclass
class Series:
    role: str
    pid: int
    samples: list[Sample] = field(default_factory=list)


def read_sample(pid: int, ts: float | None = None) -> Sample | None:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        fields = stat.rpartition(")")[2].split()
        ticks = int(fields[11]) + int(fields[12])     # utime, stime
        rss = threads = 0
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                rss = int(line.split()[1])
            elif line.startswith("Threads:"):
                threads = int(line.split()[1])
        fds = len(os.listdir(f"/proc/{pid}/fd"))
    except (OSError, ValueError, IndexError):
        return None
    return Sample(ts if ts is not None else time.time(), ticks, rss, threads, fds)


@dataclass
class ResourceLimits:
    cpu_pct: float = 2.0          # mean % of one core over the window
    fd_growth: int = 4            # last-quartile mean - first-quartile mean
    thread_growth: int = 2
    rss_growth_kb: int = 10 * 1024
    rss_growth_ratio: float = 0.05
    min_samples: int = 6


def growth(values: list[float]) -> float:
    """Mean of the last quartile minus mean of the first quartile."""
    n = max(1, len(values) // 4)
    return mean(values[-n:]) - mean(values[:n])


def judge_series(series: Series, window: float, limits: ResourceLimits) -> list[dict]:
    """Violations (S2) for one process over the rest window."""
    s = series.samples
    out: list[dict] = []
    if len(s) < 2:
        return out
    span = max(s[-1].ts - s[0].ts, 1e-6)
    cpu = (s[-1].ticks - s[0].ticks) / CLK_TCK / span * 100.0
    if cpu > limits.cpu_pct:
        out.append({"kind": "cpu", "key": f"{cpu:.1f}% of a core (budget {limits.cpu_pct}%)",
                    "value": cpu})
    if len(s) < limits.min_samples:
        return out
    g = growth([x.fds for x in s])
    if g > limits.fd_growth:
        out.append({"kind": "fd-growth", "key": f"{s[0].fds} -> {s[-1].fds} fds", "value": g})
    g = growth([x.threads for x in s])
    if g > limits.thread_growth:
        out.append({"kind": "thread-growth",
                    "key": f"{s[0].threads} -> {s[-1].threads} threads", "value": g})
    rss = [x.rss_kb for x in s]
    q = max(1, len(rss) // 4)
    base = mean(rss[:q])
    g = growth(rss)
    if g > max(limits.rss_growth_kb, base * limits.rss_growth_ratio):
        # Show what was judged (quartile means), not the first and last
        # samples: a startup spike made "87 -> 74 MiB" read as a decrease.
        mib = lambda kb: round(kb / 1024)  # noqa: E731
        out.append({"kind": "rss-growth",
                    "key": (f"{mib(base)} -> {mib(mean(rss[-q:]))} MiB (quartile means; "
                            f"min {mib(min(rss))}, max {mib(max(rss))}, "
                            f"first {mib(rss[0])}, last {mib(rss[-1])})"),
                    "value": g})
    return out


class ResourceObserver:
    def __init__(self, target: Target, procs: ProcTracker, interval: float = 2.0):
        self.target = target
        self.procs = procs
        self.interval = interval
        self.series: dict[tuple[str, int], Series] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def sample_once(self) -> None:
        now = time.time()
        with self.procs._lock:
            roles = dict(self.procs.roles)
        for pid, role in roles.items():
            smp = read_sample(pid, now)
            if smp is not None:
                self.series.setdefault((role, pid), Series(role, pid)).samples.append(smp)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True, name="resource-observer")
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            self.sample_once()
            self._stop.wait(self.interval)

    def stop(self) -> None:
        self._stop.set()

    def window_series(self, start: float, end: float) -> list[Series]:
        out = []
        for ser in self.series.values():
            smp = [x for x in ser.samples if start <= x.ts <= end]
            if smp:
                out.append(Series(ser.role, ser.pid, smp))
        return out
