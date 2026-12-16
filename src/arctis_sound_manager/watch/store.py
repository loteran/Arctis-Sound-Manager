# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later
"""Findings files: $XDG_STATE_HOME/arctis_manager/watch/<role>.jsonl.

One JSON object per line, appended only when there is something new to say.
The directory is created lazily, a file is rotated at MAX_BYTES (one old
generation is kept as <role>.jsonl.1).  Everything stays on this machine.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

MAX_BYTES = 256 * 1024
ROLES = ("daemon", "router", "guard")
CRASH_LOOP_STARTS = 3
CRASH_LOOP_WINDOW_S = 600
# A finding older than this is no longer shown (the file keeps it): an old one
# outlived the fix that removed its cause and read as a current problem.
SHOW_MAX_AGE_S = 24 * 3600


def state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "arctis_manager" / "watch"


def _path(role: str) -> Path:
    safe = re.sub(r"[^a-z0-9_-]", "", role.lower()) or "unknown"
    return state_dir() / f"{safe}.jsonl"


def append(role: str, record: dict, max_bytes: int = MAX_BYTES) -> None:
    path = _path(role)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if path.stat().st_size >= max_bytes:
            os.replace(path, path.with_name(path.name + ".1"))
    except FileNotFoundError:
        pass
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, separators=(",", ":")) + "\n")


def read(role: str, limit: int = 500) -> list[dict]:
    path = _path(role)
    out: list[dict] = []
    for p in (path.with_name(path.name + ".1"), path):
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict):
                out.append(rec)
    return out[-limit:]


def crash_loops(records: list[dict], now: float | None = None) -> bool:
    now = time.time() if now is None else now
    starts = [r for r in records if r.get("type") == "start"
              and now - float(r.get("t", 0)) <= CRASH_LOOP_WINDOW_S]
    return len(starts) >= CRASH_LOOP_STARTS


def summary(roles=ROLES, now: float | None = None, per_role: int = 8,
            max_age_s: float = SHOW_MAX_AGE_S) -> dict:
    """Latest finding per (rule, kind, key) for each role, read from the files,
    leaving out those older than max_age_s."""
    now = time.time() if now is None else now
    out: dict = {"roles": {}}
    for role in roles:
        recs = read(role)
        if not recs:
            continue
        latest: dict[tuple, dict] = {}
        for r in recs:
            if r.get("type") == "finding" and now - float(r.get("t", 0) or 0) <= max_age_s:
                latest[(r.get("rule"), r.get("kind"), r.get("key"))] = r
        findings = sorted(latest.values(), key=lambda r: r.get("t", 0), reverse=True)[:per_role]
        entry = {"findings": findings, "starts": sum(1 for r in recs if r.get("type") == "start")}
        if crash_loops(recs, now):
            entry["findings"].insert(0, {
                "type": "finding", "t": now, "role": role, "rule": "S3", "kind": "restart-loop",
                "key": "starts", "detail": f"{CRASH_LOOP_STARTS}+ starts in "
                                           f"{CRASH_LOOP_WINDOW_S // 60} min"})
        out["roles"][role] = entry
    return out


def scrub(text: str) -> str:
    """No home directory or user name in anything we show or send."""
    home = str(Path.home())
    text = text.replace(home, "~")
    user = os.environ.get("USER") or ""
    if len(user) > 2:
        text = re.sub(rf"\b{re.escape(user)}\b", "<user>", text)
    return text


def format_summary(data: dict) -> list[str]:
    from .judge import describe
    lines: list[str] = []
    for role, entry in (data.get("roles") or {}).items():
        fs = entry.get("findings") or []
        if not fs:
            lines.append(f"{role}: nothing flagged")
            continue
        for f in fs:
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(f.get("t", 0)))
            lines.append(scrub(f"{role} [{when}] {describe(f)}"))
    return lines
