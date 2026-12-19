"""Rules S1/S2/S3: turn observed events into findings."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

from .events import Event
from .findings import Finding
from .logs import LogLine, analyse_logs
from .resources import ResourceLimits, Series, judge_series
from .target import Target

_MUTATING_VERBS = ("start", "stop", "restart", "try-restart", "reload", "kill",
                   "enable", "disable", "mask", "unmask")


@dataclass
class Thresholds:
    min_count: int = 1                 # S1: occurrences needed to report
    log_per_min: float = 6.0           # S3
    # default_factory: Python 3.11+ refuses an unhashable instance as default.
    resources: ResourceLimits = field(default_factory=ResourceLimits)


def _judged(role: str, target: Target) -> bool:
    if role in ("unattributed", "unknown"):
        return target.judge_unattributed
    return role in target.judged_roles


def judge_s1(events: list[Event], duration: float, target: Target,
             th: Thresholds | None = None) -> list[Finding]:
    th = th or Thresholds()
    agg: dict[tuple, list[Event]] = defaultdict(list)
    for e in events:
        if not _judged(e.role, target):
            continue
        agg[(e.cat, e.role, e.kind, e.key)].append(e)
    out: list[Finding] = []
    for (cat, role, kind, key), items in agg.items():
        if len(items) < th.min_count:
            continue
        label = {"graph": kind.replace(":", " "), "proc": kind, "file": f"file {kind}",
                 "service": kind, "metadata": "moved"}.get(cat, kind)
        if cat == "proc" and kind == "spawn":
            label = "process spawned"
        out.append(Finding("S1", role, label, key, len(items),
                           len(items) * 60.0 / max(duration, 1.0),
                           [i.detail for i in items[:3]]))
    return out


def judge_s2(series: list[Series], duration: float, th: Thresholds | None = None
             ) -> list[Finding]:
    th = th or Thresholds()
    out: list[Finding] = []
    for ser in series:
        for v in judge_series(ser, duration, th.resources):
            out.append(Finding("S2", ser.role, v["kind"], v["key"], 1, 0.0,
                               [f"pid {ser.pid}, {len(ser.samples)} samples"]))
    return out


def judge_s3(lines: list[LogLine], duration: float, th: Thresholds | None = None
             ) -> list[Finding]:
    th = th or Thresholds()
    return [Finding(d["rule"], d["role"], d["kind"], d["key"], d["count"], d["rate"],
                    d["examples"]) for d in analyse_logs(lines, duration, th.log_per_min)]


def service_events(records: list[dict]) -> list[tuple[float, str, str, str]]:
    """Shim log records -> (ts, caller role, verb, units) for mutating verbs."""
    out = []
    for rec in records:
        args = [a for a in rec.get("argv", []) if not a.startswith("-")]
        if not args or args[0] not in _MUTATING_VERBS:
            continue
        chain = rec.get("caller") or []
        role = next((c["role"] for c in chain if c.get("role")), "unattributed")
        out.append((rec["ts"], role, args[0], " ".join(args[1:])))
    return out
