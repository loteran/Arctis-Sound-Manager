# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later
"""An Arctis 7 dongle failed every status read with EOVERFLOW (errno 75),
twice a second for hours, and the headset stayed silent until ASM was quit
(#317). The listen loop logged each one and did nothing else. A persistent
overflow now gets the wedged-device USB reset, once, and is logged sparingly.
"""

import asyncio
import threading
from collections import deque
from unittest.mock import MagicMock

import usb.core

from arctis_sound_manager import core as core_mod
from arctis_sound_manager.core import CoreEngine


def _overflow(*a, **k):
    raise usb.core.USBError("Overflow", errno=75)


def _engine(reads):
    engine = MagicMock()
    engine._device_lock = threading.RLock()
    engine._untagged_requests_pending = deque()
    engine._eio_counts = {}
    engine._overflow_counts = {}
    engine._overflow_reset_spent = False
    engine._enodev_count = 0
    engine.device_config.status = None
    engine.guess_interface_endpoint.return_value = (0x83, 32)
    engine.usb_device.read.side_effect = reads
    engine._on_listen_overflow = (
        lambda i, e: CoreEngine._on_listen_overflow(engine, i, e))
    return engine


def _run(engine, monkeypatch, iterations):
    sleeps: list[float] = []
    real_sleep = asyncio.sleep

    async def fake_sleep(seconds, *a, **k):
        sleeps.append(seconds)
        await real_sleep(0)

    monkeypatch.setattr(core_mod.asyncio, "sleep", fake_sleep)

    async def go():
        for _ in range(iterations):
            await CoreEngine.listen_endpoint_loop(engine, 5)

    asyncio.run(go())
    return sleeps


def test_a_persistent_overflow_resets_the_device_once(monkeypatch):
    engine = _engine(_overflow)

    sleeps = _run(engine, monkeypatch, 3 * core_mod._OVERFLOW_RESET_STREAK)

    engine._schedule_wedged_device_reset.assert_called_once()
    assert min(sleeps) >= 0.5


def test_a_short_streak_does_not_reset(monkeypatch):
    engine = _engine(_overflow)

    _run(engine, monkeypatch, core_mod._OVERFLOW_RESET_STREAK - 1)

    engine._schedule_wedged_device_reset.assert_not_called()


def test_a_good_read_ends_the_streak(monkeypatch):
    n = core_mod._OVERFLOW_RESET_STREAK - 1
    outcomes = [usb.core.USBError("Overflow", errno=75)] * n + [[0] * 8] \
        + [usb.core.USBError("Overflow", errno=75)] * n
    engine = _engine(outcomes)

    _run(engine, monkeypatch, len(outcomes))

    engine._schedule_wedged_device_reset.assert_not_called()


def test_the_flood_is_not_logged_read_by_read(monkeypatch):
    engine = _engine(_overflow)

    _run(engine, monkeypatch, 99)

    # The first one, and the switch to rare reads (#479).
    assert engine.logger.warning.call_count == 2


def test_a_stuck_dongle_is_read_rarely(monkeypatch):
    """Two reads a second for hours ended with the dongle off the bus (#479)."""
    engine = _engine(_overflow)

    sleeps = _run(engine, monkeypatch, core_mod._OVERFLOW_BACKOFF_STREAK + 3)

    assert sleeps[core_mod._OVERFLOW_BACKOFF_STREAK - 2] == 0.5
    assert sleeps[-3:] == [core_mod._OVERFLOW_BACKOFF_S] * 3
    assert core_mod._overflow_stuck(engine._overflow_counts)


def test_one_good_read_ends_the_backoff(monkeypatch):
    n = core_mod._OVERFLOW_BACKOFF_STREAK
    engine = _engine([usb.core.USBError("Overflow", errno=75)] * n + [[0] * 8]
                     + [usb.core.USBError("Overflow", errno=75)])

    sleeps = _run(engine, monkeypatch, n + 2)

    assert sleeps[-1] == 0.5
    assert not core_mod._overflow_stuck(engine._overflow_counts)


def test_status_polls_slow_down_while_stuck(monkeypatch):
    def polls(counts):
        engine = MagicMock()
        engine._stopping = False
        engine._device_lock = threading.RLock()
        engine._status_poll_paused = False
        engine._overflow_counts = counts
        engine.device_config.status.poll_interval_s = 2.0
        clock = [0.0]

        async def fake_sleep(seconds, *a, **k):
            clock[0] += seconds
            engine._stopping = clock[0] >= 60

        monkeypatch.setattr(core_mod.asyncio, "sleep", fake_sleep)
        monkeypatch.setattr(core_mod.time, "monotonic", lambda: clock[0])
        asyncio.run(CoreEngine._status_poll_loop(engine))
        return engine.request_device_status.call_count

    assert polls({}) == 30
    assert polls({5: core_mod._OVERFLOW_BACKOFF_STREAK}) == 2
