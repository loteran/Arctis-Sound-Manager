"""D-Bus connection churn (S1): parsing, attribution, exclusion, judging."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from oracle.observe.dbus import (ConnectionTracker, call_signature,  # noqa: E402
                                 parse_owner_change)
from oracle.observe.events import EventStore  # noqa: E402
from oracle.observe.rules import judge_s1  # noqa: E402
from oracle.observe.target import Target  # noqa: E402

ROLES = {100: "router", 200: "daemon"}


def _tracker(store, ignore=()):
    return ConnectionTracker(store, ROLES.get, lambda: set(ignore))


def test_parse_owner_change():
    assert parse_owner_change([":1.7", "", ":1.7"]) == ("open", ":1.7")
    assert parse_owner_change([":1.7", ":1.7", ""]) == ("close", ":1.7")
    assert parse_owner_change(["org.x.Y", "", ":1.7"]) is None      # well-known name
    assert parse_owner_change([":1.7", ":1.7", ":1.8"]) is None     # transfer
    assert parse_owner_change(["bad"]) is None


def test_call_signature_collapses_unique_names_and_keeps_requested_name():
    assert call_signature(":1.9", "GetStatus") == "<unique> GetStatus"
    assert call_signature("org.asm.Daemon", "RequestName") == "org.asm.Daemon RequestName"
    assert call_signature("org.freedesktop.DBus", "RequestName", ["org.x.Y", 4]) \
        == "org.freedesktop.DBus RequestName org.x.Y"


def test_attributed_open_and_close():
    st = EventStore()
    t = _tracker(st)
    t.opened(":1.7", 10.0)
    t.set_pid(":1.7", 100)
    t.call(":1.7", "org.freedesktop.DBus", "Hello")
    t.call(":1.7", "org.asm.Daemon", "GetStatus")
    t.finalise(":1.7")
    t.closed(":1.7", 10.5)
    kinds = [(e.role, e.kind, e.key) for e in st.events]
    assert kinds == [("router", "connection opened", "org.asm.Daemon GetStatus"),
                     ("router", "connection closed", "org.asm.Daemon GetStatus")]
    assert st.events[0].cat == "dbus" and st.events[0].ts == 10.0


def test_gone_connection_is_unattributed_with_first_call():
    st = EventStore()
    t = _tracker(st)
    t.opened(":1.8", 5.0)
    t.call(":1.8", "org.asm.Daemon", "GetStatus")
    t.closed(":1.8", 5.1)               # closed before any pid lookup succeeded
    assert st.events[0].role == "unattributed"
    assert "org.asm.Daemon GetStatus" in st.events[0].detail
    assert st.events[0].key == "org.asm.Daemon GetStatus"


def test_observer_own_connection_and_ignored_pids_excluded():
    st = EventStore()
    t = _tracker(st, ignore={999})
    t.own(":1.2")
    t.opened(":1.2", 1.0)
    t.finalise(":1.2")
    t.closed(":1.2", 1.1)
    t.opened(":1.3", 1.0)
    t.set_pid(":1.3", 999)
    t.finalise(":1.3")
    t.closed(":1.3", 1.1)
    assert st.events == []


def test_judge_s1_flags_churn_not_a_persistent_connection():
    st = EventStore()
    t = _tracker(st)
    # settle phase: persistent connection, plus 8 calls over it (message counts only)
    t.opened(":1.5", 1.0)
    t.set_pid(":1.5", 100)
    t.call(":1.5", "org.asm.Daemon", "GetStatus")
    t.finalise(":1.5")
    # window [10, 70]: router opens a new connection every 5 s
    for i in range(12):
        n = f":1.{20 + i}"
        t.opened(n, 10.0 + 5 * i)
        t.set_pid(n, 100)
        t.call(n, "org.asm.Daemon", "GetStatus")
        t.finalise(n)
        t.closed(n, 10.1 + 5 * i)
    tg = Target(judge_unattributed=True)
    window = st.window(10.0, 70.0)
    f = [x for x in judge_s1(window, 60.0, tg) if x.kind == "connection opened"]
    assert len(f) == 1 and f[0].role == "router" and f[0].count == 12
    assert abs(f[0].rate - 12.0) < 1e-6
    quiet = [x for x in judge_s1(st.window(2.0, 9.0), 60.0, tg)]
    assert quiet == []
