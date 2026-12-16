# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later
"""Behaviour check: the spot-check section of a bug report, and the daemon's
D-Bus summary.  Local data only; no home paths, serials or device names."""
from __future__ import annotations

import json
import os
import time

from . import counters, store
from .judge import Limits, describe, judge_s1

PROCESS_NAMES = {"asm-daemon": "daemon", "asm-router": "router", "asm-stream-guard": "guard",
                 "asm-gui": "gui", "asm-clipd": "clipd"}


def _proc_role(pid: str) -> str | None:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            argv = fh.read().split(b"\0")
    except OSError:
        return None
    for tok in argv[:3]:
        base = os.path.basename(tok.decode("utf-8", "replace"))
        for name, role in PROCESS_NAMES.items():
            if base == name or base == name.replace("-", "_") or base.startswith(name):
                return role
        for mod, role in (("scripts.daemon", "daemon"), ("scripts.video_router", "router"),
                          ("scripts.stream_guard", "guard"), ("scripts.gui", "gui")):
            if mod in tok.decode("utf-8", "replace"):
                return role
    return None


def process_resources() -> list[str]:
    """fds / threads / RSS of each running ASM process, read from /proc."""
    lines = []
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return lines
    seen: dict[str, int] = {}
    for pid in sorted(pids, key=int):
        role = _proc_role(pid)
        if role is None:
            continue
        try:
            rss = threads = 0
            with open(f"/proc/{pid}/status") as fh:
                for line in fh:
                    if line.startswith("VmRSS:"):
                        rss = int(line.split()[1])
                    elif line.startswith("Threads:"):
                        threads = int(line.split()[1])
            fds = len(os.listdir(f"/proc/{pid}/fd"))
        except (OSError, ValueError):
            continue     # not ours to read, or gone
        seen[role] = seen.get(role, 0) + 1
        lines.append(f"{role} {fds} fds/{threads} thr/{rss // 1024} MiB")
    return [f"processes: {'; '.join(lines)}"] if lines else []


def spot_counters(now: float | None = None, label: str = "") -> dict:
    """This process's counters for the ring window, plus S1 suspects."""
    now = time.time() if now is None else now
    entries = counters.snapshot(now)
    observed = min(counters.RING_SECONDS, now - counters.started_at())
    return {
        "role": label or counters.role(),
        "window_s": int(observed),
        "counts": counters.summarize(now),
        "suspects": judge_s1(entries, now, Limits(), observed_s=observed),
    }


def daemon_summary() -> str:
    """JSON for the GetWatchSummary D-Bus method (daemon side)."""
    return json.dumps({
        "enabled": _enabled(),
        "findings": store.summary(),
        "spot": spot_counters(),
    })


def _enabled() -> bool:
    from .monitor import setting_enabled
    return setting_enabled()


def _top(counts: dict[str, int], n: int = 4) -> str:
    items = sorted(counts.items(), key=lambda kv: -kv[1])[:n]
    return ", ".join(f"{k} x{v}" for k, v in items) or "none"


def spot_lines(spot: dict) -> list[str]:
    window = max(1, spot.get("window_s", 0) // 60)
    c = spot.get("counts", {})
    lines = [
        f"{spot.get('role', '?')} (last {window} min): "
        f"spawns {sum(c.get('spawn', {}).values())} [{_top(c.get('spawn', {}))}], "
        f"D-Bus connections {sum(c.get('dbus-open', {}).values())}, "
        f"pulse connections {sum(c.get('pulse-open', {}).values())}, "
        f"user/ASM actions {sum(c.get('user', {}).values())}/{sum(c.get('asm', {}).values())}"
    ]
    for f in spot.get("suspects", [])[:3]:
        lines.append("  suspect: " + describe(f))
    return lines


def fetch_daemon() -> dict | None:
    try:
        from arctis_sound_manager.constants import (DBUS_STATUS_INTERFACE_NAME,
                                                    DBUS_STATUS_OBJECT_PATH)
        from arctis_sound_manager.status_report import _call_daemon
        data = _call_daemon(DBUS_STATUS_OBJECT_PATH, DBUS_STATUS_INTERFACE_NAME,
                            "GetWatchSummary", 2.0)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def behaviour_check(daemon: dict | None = None, fetch: bool = True,
                    max_lines: int = 10) -> list[str]:
    """The bug-report section body, at most max_lines lines."""
    if daemon is None and fetch:
        daemon = fetch_daemon()
    lines: list[str] = []
    if daemon is None:
        lines.append("daemon counters: not available (daemon not running or too old)")
        on = _enabled()
        findings = store.summary()
    else:
        on = bool(daemon.get("enabled"))
        findings = daemon.get("findings") or {}
        lines += spot_lines(daemon.get("spot") or {})
    if counters.role() != "unknown":
        lines += spot_lines(spot_counters())
    lines.append(f"behaviour watch: {'on' if on else 'off'}")
    if not on:
        lines.append("router/guard counters: not available (enable Behaviour watch "
                     "for router/guard details)")
    lines += process_resources()
    found = store.format_summary(findings)
    lines += [ln for ln in found if "nothing flagged" not in ln] or (
        ["watch findings: none recorded"] if on or findings.get("roles") else [])
    return [store.scrub(ln) for ln in lines[:max_lines]]
