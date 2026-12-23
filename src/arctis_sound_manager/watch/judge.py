# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later
"""The three rules, judged on plain data (no I/O, easy to test).

S1  idle is quiet: nothing is spawned or connected while nothing happens.
S2  no growth of fds, threads or resident memory over time.
S3  no log flood (and no crash loop, see store.crash_loops).

The thresholds follow the oracle bench's (oracle/observe/resources.py); the
logic is copied, not imported, because the bench is not shipped.
"""
from __future__ import annotations

import bisect
import logging
import os
import re
import threading
from dataclasses import dataclass
from statistics import mean
from typing import NamedTuple

from .counters import ACTIVITY_KINDS, MARKER_KINDS, Entry


@dataclass
class Limits:
    quiet_s: float = 30.0          # no marker this long before an event
    s1_min_count: int = 3          # events of one key inside the ring
    s1_min_minutes: int = 3        # ...spread over this many distinct minutes
    s2_min_span_s: float = 30 * 60
    s2_window_s: float = 60 * 60
    s2_min_samples: int = 6
    fd_growth: int = 4
    thread_growth: int = 2
    rss_growth_kb: int = 10 * 1024
    rss_growth_ratio: float = 0.05
    s3_per_min: float = 30.0       # identical records per minute


# --- S1 ----------------------------------------------------------------------

def judge_s1(entries: list[Entry], now: float, limits: Limits,
             observed_s: float | None = None) -> list[dict]:
    """Activity that happened with no marker in the quiet_s before it."""
    markers = sorted(e.ts for e in entries if e.kind in MARKER_KINDS)
    counts: dict[tuple[str, str], int] = {}
    # A single burst (the idle cut unlinking 14 links at once) is one event,
    # not a cadence: only a key that recurs over several minutes is a loop.
    minutes: dict[tuple[str, str], set[int]] = {}
    for e in entries:
        if e.kind not in ACTIVITY_KINDS:
            continue
        i = bisect.bisect_left(markers, e.ts - limits.quiet_s)
        if i < len(markers) and markers[i] <= e.ts:
            continue                      # something explains it
        counts[(e.kind, e.key)] = counts.get((e.kind, e.key), 0) + 1
        minutes.setdefault((e.kind, e.key), set()).add(int(e.ts // 60))
    if not entries:
        return []
    span = observed_s if observed_s is not None else now - min(e.ts for e in entries)
    span_min = max(span, 60.0) / 60.0
    out = []
    for (kind, key), n in sorted(counts.items(), key=lambda kv: -kv[1]):
        if n >= limits.s1_min_count and len(minutes[(kind, key)]) >= limits.s1_min_minutes:
            out.append({"rule": "S1", "kind": kind, "key": key, "count": n,
                        "per_min": round(n / span_min, 2)})
    return out


# --- S2 ----------------------------------------------------------------------

class Sample(NamedTuple):
    ts: float
    rss_kb: int
    threads: int
    fds: int


def read_self_sample(now: float) -> Sample | None:
    try:
        rss = threads = 0
        with open("/proc/self/status") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    rss = int(line.split()[1])
                elif line.startswith("Threads:"):
                    threads = int(line.split()[1])
        fds = len(os.listdir("/proc/self/fd")) - 1      # minus listdir's own
    except (OSError, ValueError):
        return None
    return Sample(now, rss, threads, fds)


def growth(values: list[float]) -> float:
    """Mean of the last quartile minus mean of the first quartile."""
    n = max(1, len(values) // 4)
    return mean(values[-n:]) - mean(values[:n])


def judge_s2(samples: list[Sample], now: float, limits: Limits) -> list[dict]:
    s = [x for x in samples if x.ts >= now - limits.s2_window_s]
    if len(s) < limits.s2_min_samples or s[-1].ts - s[0].ts < limits.s2_min_span_s:
        return []
    out = []
    g = growth([x.fds for x in s])
    if g > limits.fd_growth:
        out.append({"rule": "S2", "kind": "fd-growth", "key": "fds", "value": round(g, 1),
                    "detail": f"{s[0].fds} -> {s[-1].fds} fds"})
    g = growth([x.threads for x in s])
    if g > limits.thread_growth:
        out.append({"rule": "S2", "kind": "thread-growth", "key": "threads",
                    "value": round(g, 1), "detail": f"{s[0].threads} -> {s[-1].threads} threads"})
    base = mean(x.rss_kb for x in s[:max(1, len(s) // 4)])
    g = growth([x.rss_kb for x in s])
    if g > max(limits.rss_growth_kb, base * limits.rss_growth_ratio):
        out.append({"rule": "S2", "kind": "rss-growth", "key": "rss", "value": round(g / 1024, 1),
                    "detail": f"{s[0].rss_kb // 1024} -> {s[-1].rss_kb // 1024} MiB"})
    return out


# --- S3 ----------------------------------------------------------------------

_DIGITS = re.compile(r"\d+")


class LogFloodHandler(logging.Handler):
    """Counts records per (logger, level, message template); keeps nothing else."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self._lock = threading.Lock()
        self._counts: dict[tuple[str, str, str], int] = {}

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.msg if isinstance(record.msg, str) else type(record.msg).__name__
            key = (record.name, record.levelname, _DIGITS.sub("#", msg)[:80])
            with self._lock:
                self._counts[key] = self._counts.get(key, 0) + 1
        except Exception:
            pass

    def drain(self) -> dict[tuple[str, str, str], int]:
        with self._lock:
            out, self._counts = self._counts, {}
        return out


def judge_s3(counts: dict, elapsed_s: float, limits: Limits) -> list[dict]:
    minutes = max(elapsed_s, 1.0) / 60.0
    out = []
    for (name, level, template), n in sorted(counts.items(), key=lambda kv: -kv[1]):
        rate = n / minutes
        if rate > limits.s3_per_min:
            out.append({"rule": "S3", "kind": "log-flood", "key": f"{name} {level}: {template}",
                        "count": n, "per_min": round(rate, 1)})
    return out


def describe(f: dict) -> str:
    rule, kind, key = f.get("rule", "?"), f.get("kind", "?"), f.get("key", "")
    if rule == "S1":
        return f"S1 {kind} while idle: {key} x{f.get('count', '?')} ({f.get('per_min', '?')}/min)"
    if rule == "S2":
        return f"S2 {kind}: {f.get('detail', key)}"
    if rule == "S3" and kind == "log-flood":
        return f"S3 log flood: {key} x{f.get('count', '?')} ({f.get('per_min', '?')}/min)"
    if rule == "S3":
        return f"S3 {kind}: {f.get('detail', key)}"
    return f"{rule} {kind} {key}"
