# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""The GUI's pollers keep one D-Bus connection instead of one per call.

At rest the GUI opened some thirty session-bus connections a minute (status,
settings, health and tray pollers each connecting for every call): the
behaviour oracle's S1 rule flagged it, and a user's bug report showed
``MessageBus.connect x475`` in 15 minutes (#479, the #469 class).
"""
from __future__ import annotations

import asyncio
import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")

from dbus_next.constants import MessageType

from arctis_sound_manager.gui import dbus_wrapper
from arctis_sound_manager.gui.dbus_wrapper import PersistentBus, status_call


class _Reply:
    message_type = MessageType.METHOD_RETURN
    body = [json.dumps({"ok": True})]


class _FakeBus:
    opened: list = []

    def __init__(self):
        self.connected = False
        self.fail_next = False
        _FakeBus.opened.append(self)

    async def connect(self):
        self.connected = True
        return self

    async def call(self, _msg):
        if self.fail_next:
            self.fail_next = False
            raise OSError("bus went away")
        return _Reply()

    def disconnect(self):
        self.connected = False


@pytest.fixture
def fake_bus(monkeypatch):
    _FakeBus.opened = []
    monkeypatch.setattr(dbus_wrapper, "MessageBus", _FakeBus)
    return _FakeBus


def test_one_connection_for_many_calls(fake_bus):
    bus = PersistentBus()

    async def run():
        for _ in range(10):
            assert await status_call(bus, "GetStatus") == {"ok": True}

    asyncio.run(run())
    assert len(fake_bus.opened) == 1


def test_error_drops_the_connection_and_the_next_call_reconnects(fake_bus):
    bus = PersistentBus()

    async def run():
        await status_call(bus, "GetStatus")
        fake_bus.opened[0].fail_next = True
        assert await status_call(bus, "GetStatus") is None
        assert fake_bus.opened[0].connected is False
        assert await status_call(bus, "GetStatus") == {"ok": True}

    asyncio.run(run())
    assert len(fake_bus.opened) == 2


def test_lost_connection_is_reopened(fake_bus):
    bus = PersistentBus()

    async def run():
        await status_call(bus, "GetStatus")
        fake_bus.opened[0].connected = False  # daemon side closed it
        await status_call(bus, "GetStatus")

    asyncio.run(run())
    assert len(fake_bus.opened) == 2


def test_status_poller_keeps_one_connection(fake_bus):
    """dbus_request_async polls several times over one connection."""
    from arctis_sound_manager.gui.dbus_wrapper import DbusWrapper

    w = DbusWrapper()
    emitted = []

    class _Sig:
        def emit(self, v):
            emitted.append(v)
            if len(emitted) == 5:
                w._stopping = True

    asyncio.run(asyncio.wait_for(w.dbus_request_async(
        _Sig(), 0.001, "org.example.Daemon", "/org/example", "org.example.Status",
        "GetStatus"), timeout=10))
    assert len(emitted) == 5
    assert len(fake_bus.opened) == 1
    assert fake_bus.opened[0].connected is False  # closed when the poll ends


def test_counter_key_names_the_caller(monkeypatch):
    """A report's connection counts say who opened them: the pulse client
    name, or the function that called MessageBus.connect()."""
    import sys
    import types

    from arctis_sound_manager.watch import counters

    class Pulse:
        def __init__(self, name):
            self.name = name

        def connect(self):
            return None

    class Bus:
        async def connect(self):
            return self

    mod = types.ModuleType("asm_fake_conn")
    mod.Pulse, mod.Bus = Pulse, Bus
    monkeypatch.setitem(sys.modules, "asm_fake_conn", mod)
    counters.reset()
    monkeypatch.setattr(counters, "_installed", True)
    counters._wrap("asm_fake_conn", "Pulse", "connect", "pulse-open", is_async=False)
    counters._wrap("asm_fake_conn", "Bus", "connect", "dbus-open", is_async=True)
    try:
        Pulse("asm-test-client").connect()

        async def opener():
            return await Bus().connect()

        asyncio.run(opener())
        keys = {e.key for e in counters.snapshot()}
        assert "Pulse.connect asm-test-client" in keys
        assert "Bus.connect test_counter_key_names_the_caller.<locals>.opener" in keys \
            or "Bus.connect opener" in keys
    finally:
        counters.reset()
