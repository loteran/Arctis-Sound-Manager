# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later
"""The output pickers' 5 s polls opened and closed a PulseAudio connection
each time, flooding subscribed clients (Discord) with client-new/remove
events (#469). They now share one long-lived connection."""

import sys
import types

import pytest

from arctis_sound_manager.gui import shared_pulse


class FakePulse:
    opened = 0

    def __init__(self, name):
        FakePulse.opened += 1
        self.name = name
        self.connected = True
        self.closed = False
        self.fail_next = False

    def sink_list(self):
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("connection lost")
        return ["sink"]

    def close(self):
        self.closed = True


@pytest.fixture
def fake(monkeypatch):
    FakePulse.opened = 0
    module = types.ModuleType("pulsectl")
    module.Pulse = FakePulse
    monkeypatch.setitem(sys.modules, "pulsectl", module)
    shared_pulse._pulse = None


def test_polls_reuse_one_connection(fake):
    for _ in range(10):
        assert shared_pulse.sink_list() == ["sink"]
    assert FakePulse.opened == 1


def test_reconnects_once_after_a_lost_connection(fake):
    shared_pulse.sink_list()
    shared_pulse._pulse.fail_next = True
    assert shared_pulse.sink_list() == ["sink"]
    assert FakePulse.opened == 2
    shared_pulse._pulse.connected = False
    shared_pulse.sink_list()
    assert FakePulse.opened == 3
