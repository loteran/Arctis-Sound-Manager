# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later
"""Periodic reads opened and closed a PulseAudio connection each time,
flooding subscribed clients (Discord) with client-new/remove events (#469).
They now borrow one long-lived connection per process."""

import sys
import threading
import types

import pytest

from arctis_sound_manager import shared_pulse


class FakePulse:
    opened = 0

    def __init__(self, name):
        FakePulse.opened += 1
        self.connected = True
        self.closed = False
        self.stale = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closed = True

    def server_info(self):
        if self.stale:
            raise RuntimeError("connection lost")

    def sink_list(self):
        return ["sink"]


@pytest.fixture
def fake(monkeypatch):
    FakePulse.opened = 0
    module = types.ModuleType("pulsectl")
    module.Pulse = FakePulse
    monkeypatch.setitem(sys.modules, "pulsectl", module)


def test_polls_reuse_one_connection(fake):
    for _ in range(10):
        assert shared_pulse.sink_list() == ["sink"]
        with shared_pulse.connection() as pulse:
            pulse.sink_list()
    assert FakePulse.opened == 1


def test_a_stale_connection_is_reopened_before_use(fake):
    with shared_pulse.connection() as first:
        pass
    first.stale = True
    with shared_pulse.connection() as second:
        assert second is not first
    assert first.closed and FakePulse.opened == 2
    second.connected = False
    shared_pulse.sink_list()
    assert FakePulse.opened == 3


def test_an_error_inside_keeps_a_healthy_connection(fake):
    with pytest.raises(ValueError):
        with shared_pulse.connection():
            raise ValueError("sink vanished")
    shared_pulse.sink_list()
    assert FakePulse.opened == 1


def test_reentrant_and_serialised_across_threads(fake):
    with shared_pulse.connection() as outer:
        with shared_pulse.connection() as inner:
            assert inner is outer
    seen = []
    threads = [threading.Thread(target=lambda: seen.append(shared_pulse.sink_list()))
               for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert seen == [["sink"]] * 4 and FakePulse.opened == 1
