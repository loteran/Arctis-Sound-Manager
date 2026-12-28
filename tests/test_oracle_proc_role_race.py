# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""A role seen between fork and exec is not its parent's child for ever."""
import pytest

from oracle.observe import proc
from oracle.observe.events import EventStore
from oracle.observe.target import Target


@pytest.mark.parametrize("first_scan", [True, False])
def test_the_guard_started_by_the_daemon_gets_its_own_role(monkeypatch, first_scan):
    daemon = ["python", "/bin/asm-daemon"]
    argvs = {10: daemon, 20: daemon}          # 20: forked, not exec'd yet
    stats = {10: ("asm-daemon", 1), 20: ("asm-daemon", 10)}
    monkeypatch.setattr(proc, "read_cmdline", argvs.get)
    monkeypatch.setattr(proc, "read_stat", stats.get)
    monkeypatch.setattr(proc, "list_pids", lambda: set(argvs))
    tracker = proc.ProcTracker(Target(), EventStore())
    if first_scan:
        tracker.scan(initial=True)
    else:
        guard = argvs.pop(20)
        tracker.scan(initial=True)
        argvs[20] = guard
        tracker.scan()

    argvs[20] = []                            # mid-exec: seen 295 times in 300
    tracker.scan()
    argvs[20] = ["python", "/bin/asm-stream-guard"]
    tracker.scan()
    assert tracker.role_of(20) == "guard"

    argvs[30], stats[30] = ["pw-dump"], ("pw-dump", 20)
    tracker.scan()
    assert tracker.role_of(30) == "guard"
