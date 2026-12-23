# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""pw_graph_mirror: parsing, merge, fallback and restart, with no real PipeWire."""

import json
import os
import threading
import time

import pytest

from arctis_sound_manager import pw_graph_mirror as pgm
from arctis_sound_manager import pw_utils


def node(i, name="n", **props):
    return {"id": i, "type": "PipeWire:Interface:Node", "version": 3,
            "permissions": ["r", "w", "x", "m"],
            "info": {"props": {"node.name": name, **props}, "params": {}}}


def batch(*objs):
    return (json.dumps(list(objs), indent=2) + "\n").encode()


class FakeStdout:
    def __init__(self):
        self._chunks = []
        self._cv = threading.Condition()
        self._eof = False

    def feed(self, data: bytes):
        with self._cv:
            self._chunks.append(data)
            self._cv.notify_all()

    def eof(self):
        with self._cv:
            self._eof = True
            self._cv.notify_all()

    def read1(self, n):
        with self._cv:
            while not self._chunks and not self._eof:
                self._cv.wait(0.05)
            return self._chunks.pop(0) if self._chunks else b""

    def close(self):
        pass


class FakeProc:
    def __init__(self):
        self.stdout = FakeStdout()
        self.rc = None
        self.terminated = False
        self.killed = False

    def poll(self):
        return self.rc

    def terminate(self):
        self.terminated = True
        self.die(0)

    def kill(self):
        self.killed = True
        self.die(-9)

    def wait(self, timeout=None):
        return self.rc

    def die(self, rc=0):
        self.rc = rc
        self.stdout.eof()


class Clock:
    t = 100.0

    def __call__(self):
        return self.t


def make(**kw):
    procs = []

    def popen(argv, **k):
        p = FakeProc()
        procs.append(p)
        return p

    clock = kw.pop("clock", Clock())
    m = pgm.GraphMirror(argv=["pw-dump", "-m"], popen=popen, clock=clock, **kw)
    return m, procs, clock


def wait_for(cond, t=2.0):
    end = time.time() + t
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


def test_not_synced_returns_none_then_full_graph():
    m, procs, _ = make()
    assert m.get() is None
    assert len(procs) == 1
    procs[0].stdout.feed(batch(node(1), node(2)))
    assert wait_for(lambda: m.get() is not None)
    assert [o["id"] for o in m.get()] == [1, 2]
    m.stop()


def test_chunk_boundaries_and_whitespace():
    m, procs, _ = make()
    m.get()
    data = b"\n" + batch(node(1, "é"), node(2)) + batch(node(3))
    for i in range(0, len(data), 7):          # splits utf-8 and tokens
        procs[0].stdout.feed(data[i:i + 7])
    assert wait_for(lambda: m.synced and len(m.get() or []) == 3)
    assert m.get()[0]["info"]["props"]["node.name"] == "é"
    m.stop()


def test_update_replaces_and_removal_pops():
    m, procs, _ = make()
    m.get()
    s = procs[0].stdout
    s.feed(batch(node(1, "a"), node(2, "b")))
    assert wait_for(lambda: m.synced)
    s.feed(batch(node(1, "a2"), {"id": 2, "info": None}))
    assert wait_for(lambda: [o["id"] for o in m.get()] == [1])
    assert m.get()[0]["info"]["props"]["node.name"] == "a2"
    s.feed(batch({"id": 9, "type": "PipeWire:Interface:Metadata", "props": {"a": "b"}}))
    assert wait_for(lambda: len(m.get()) == 2)
    s.feed(batch({"id": 9, "props": None}))
    assert wait_for(lambda: len(m.get()) == 1)
    m.stop()


def test_reader_gets_copy():
    m, procs, _ = make()
    m.get()
    procs[0].stdout.feed(batch(node(1)))
    assert wait_for(lambda: m.synced)
    snap = m.get()
    snap.clear()
    assert len(m.get()) == 1
    m.stop()


def test_death_clears_and_restarts_with_backoff():
    m, procs, clock = make()
    m.get()
    procs[0].stdout.feed(batch(node(1)))
    assert wait_for(lambda: m.synced)
    procs[0].die(1)
    assert wait_for(lambda: m.get() is None)
    assert len(procs) == 1                    # backoff: not restarted yet
    clock.t += 0.5
    assert m.get() is None and len(procs) == 1
    clock.t += 1.0                            # past the 1 s delay
    m.get()
    assert len(procs) == 2
    procs[1].die(1)                           # immediate second death
    wait_for(lambda: m.get() is None)
    clock.t += 1.5
    m.get()
    assert len(procs) == 2                    # 2 s delay now
    clock.t += 1.0
    m.get()
    assert len(procs) == 3
    m.stop()


def test_garbage_stream_is_unhealthy():
    m, procs, _ = make()
    m.get()
    procs[0].stdout.feed(b"not json at all\n")
    assert wait_for(lambda: procs[0].terminated)
    assert m.get() is None


def test_usage_error_disables(tmp_path):
    clock = Clock()
    procs = []

    def popen(argv, stderr=None, **k):
        p = FakeProc()
        stderr.write(b"pw-dump: unrecognized option '-m'\n")
        procs.append(p)
        return p

    m = pgm.GraphMirror(argv=["x"], popen=popen, clock=clock)
    for _ in range(pgm.MAX_UNSUPPORTED):
        m.get()
        procs[-1].die(1)
        wait_for(lambda: m.get() is None)
        clock.t += 100
        m.get() if not m.disabled else None
    assert m.disabled
    n = len(procs)
    clock.t += 1000
    assert m.get() is None and len(procs) == n


def test_version_gate_disables():
    m, procs, _ = make(version_ok=lambda: False)
    assert m.get() is None
    assert m.disabled and procs == []


def test_stop_terminates():
    m, procs, _ = make()
    m.get()
    m.stop()
    assert procs[0].terminated
    assert m.get() is None and len(procs) == 1


def test_env_kill_switch_never_spawns(monkeypatch):
    monkeypatch.setenv("ASM_PW_MONITOR", "0")
    pgm._reset_for_tests()
    assert pgm.get_snapshot() is None
    assert pgm._mirror is None


# --- integration with pw_utils._read_pw_dump ----------------------------------

def test_read_uses_mirror_when_idle(monkeypatch):
    monkeypatch.setattr(pw_utils, "_last_invalidate", float("-inf"))
    monkeypatch.setattr(pgm, "get_snapshot", lambda: [{"id": 1}])
    monkeypatch.setattr(pw_utils, "_read_pw_dump_oneshot",
                        lambda: pytest.fail("one-shot used"))
    assert pw_utils._read_pw_dump() == [{"id": 1}]


def test_read_falls_back_when_not_synced(monkeypatch):
    monkeypatch.setattr(pw_utils, "_last_invalidate", float("-inf"))
    monkeypatch.setattr(pgm, "get_snapshot", lambda: None)
    monkeypatch.setattr(pw_utils, "_read_pw_dump_oneshot", lambda: [{"id": 7}])
    assert pw_utils._read_pw_dump() == [{"id": 7}]


def test_recent_write_bypasses_mirror(monkeypatch):
    monkeypatch.setattr(pgm, "get_snapshot", lambda: pytest.fail("mirror used"))
    monkeypatch.setattr(pw_utils, "_read_pw_dump_oneshot", lambda: [{"id": 7}])
    pw_utils.invalidate_pw_snapshot()
    assert pw_utils._read_pw_dump() == [{"id": 7}]
    monkeypatch.setattr(pw_utils, "_last_invalidate",
                        time.monotonic() - pgm.WRITE_SETTLE - 1)
    monkeypatch.setattr(pgm, "get_snapshot", lambda: [{"id": 1}])
    assert pw_utils._read_pw_dump() == [{"id": 1}]


def test_both_fail_is_none(monkeypatch):
    monkeypatch.setattr(pw_utils, "_last_invalidate", float("-inf"))
    monkeypatch.setattr(pgm, "get_snapshot", lambda: None)
    monkeypatch.setattr(pw_utils, "_read_pw_dump_oneshot", lambda: None)
    assert pw_utils.pw_dump_or_none() is None


# --- behaviour watch: hardware node churn is an outside event ----------------

def _events(monkeypatch):
    from arctis_sound_manager.watch import counters
    seen = []
    monkeypatch.setattr(counters, "note_event", lambda kind, ts=None: seen.append(kind))
    return seen


def test_device_node_add_and_remove_note_an_event(monkeypatch):
    """A TV's HDMI sink coming and going explains ASM's re-routing (S1)."""
    seen = _events(monkeypatch)
    m, procs, _ = make()
    m.get()
    s = procs[0].stdout
    s.feed(batch(node(1, "alsa_output.usb", **{"device.id": "40"})))
    assert wait_for(lambda: m.synced)
    assert seen == []                      # the initial dump is not a change
    s.feed(batch(node(2, "alsa_output.hdmi", **{"device.id": "41"})))
    assert wait_for(lambda: len(seen) == 1)
    s.feed(batch({"id": 2, "info": None}))
    assert wait_for(lambda: len(seen) == 2)
    assert set(seen) == {"graph:device-node"}
    m.stop()


def test_asm_own_nodes_and_updates_note_nothing(monkeypatch):
    """Loopbacks/filter-chain (no device.id) and property updates stay activity."""
    seen = _events(monkeypatch)
    m, procs, _ = make()
    m.get()
    s = procs[0].stdout
    s.feed(batch(node(1, "alsa_output.usb", **{"device.id": "40"})))
    assert wait_for(lambda: m.synced)
    s.feed(batch(node(5, "Arctis_Game"), node(1, "alsa_output.usb", **{"device.id": "40"})))
    assert wait_for(lambda: len(m.get()) == 2)
    s.feed(batch({"id": 5, "info": None}))
    assert wait_for(lambda: len(m.get()) == 1)
    assert seen == []
    m.stop()
