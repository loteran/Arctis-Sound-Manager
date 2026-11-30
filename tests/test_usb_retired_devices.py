# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""
test_usb_retired_devices.py — #435: a hung Nova 5 dongle crashed the daemon.

The dongle dropped off the bus and came back with its HID interfaces timing
out (-110). Every acquisition then failed with EACCES, and ASM re-opened and
disposed the device every couple of seconds: the periodic rescan and each
failed attempt armed retry timers of their own. After ~50 cycles, the last
libusb_unref_device() of the long-gone original device — issued by pyusb's
finalizer while Python freed an asyncio task — segfaulted inside libusb.

Three things are pinned here:
  * a disposed usb.core.Device is kept referenced, so that last unref never
    lands at an arbitrary GC point;
  * only one permission retry is pending at a time, and the periodic rescan
    stands aside while it is;
  * with the udev rules on disk, the EACCES log no longer claims they are
    missing.
"""
from __future__ import annotations

import gc
import time
import weakref
from unittest.mock import MagicMock, patch

import pytest

import arctis_sound_manager.core as _core


class _FakeDevice:
    def __init__(self, bus: int = 3, address: int = 2) -> None:
        self.bus = bus
        self.address = address


@pytest.fixture(autouse=True)
def _empty_graveyard():
    saved = list(_core._RETIRED_USB_DEVICES)
    _core._RETIRED_USB_DEVICES.clear()
    yield
    _core._RETIRED_USB_DEVICES[:] = saved


# ── the retired-device list ──────────────────────────────────────────────────

def test_retired_device_outlives_every_other_reference():
    dev = _FakeDevice()
    ref = weakref.ref(dev)
    _core.retire_usb_device(dev)
    del dev
    gc.collect()
    assert ref() is not None, "the disposed device was freed by the GC"


def test_retiring_twice_keeps_one_entry():
    dev = _FakeDevice()
    _core.retire_usb_device(dev)
    _core.retire_usb_device(dev)
    assert len(_core._RETIRED_USB_DEVICES) == 1


def test_none_is_ignored():
    _core.retire_usb_device(None)
    assert _core._RETIRED_USB_DEVICES == []


def test_list_is_pruned_of_devices_still_on_the_bus():
    """Devices still attached are kept alive by libusb itself: drop those."""
    gone = [_FakeDevice(address=a) for a in range(10)]
    present = [_FakeDevice(address=100 + a) for a in range(_core._RETIRED_USB_DEVICES_SOFT_CAP)]
    attached = {id(d) for d in present}
    with patch.object(_core, "_usb_device_still_attached", side_effect=lambda d: id(d) in attached):
        for d in gone + present:
            _core.retire_usb_device(d)
    kept = _core._RETIRED_USB_DEVICES
    assert all(any(k is g for k in kept) for g in gone), "a gone device was dropped"
    assert len(kept) <= _core._RETIRED_USB_DEVICES_SOFT_CAP


def test_release_stale_handle_retires_the_device():
    engine = object.__new__(_core.CoreEngine)
    engine.logger = MagicMock()
    engine.oled_manager = None
    engine.device_config = None
    dev = _FakeDevice()
    engine.usb_device = dev
    with patch.object(_core.usb.util, "dispose_resources") as dispose:
        _core.CoreEngine._release_usb_handle_locked(engine)
    dispose.assert_called_once_with(dev)
    assert engine.usb_device is None
    assert any(d is dev for d in _core._RETIRED_USB_DEVICES)


def test_failed_dispose_still_retires_the_device():
    engine = object.__new__(_core.CoreEngine)
    engine.logger = MagicMock()
    engine.oled_manager = None
    engine.device_config = None
    dev = _FakeDevice()
    engine.usb_device = dev
    with patch.object(_core.usb.util, "dispose_resources", side_effect=RuntimeError("gone")):
        with pytest.raises(RuntimeError):
            _core.CoreEngine._release_usb_handle_locked(engine)
    assert any(d is dev for d in _core._RETIRED_USB_DEVICES)


# ── one pending permission retry ─────────────────────────────────────────────

@pytest.fixture
def engine():
    obj = object.__new__(_core.CoreEngine)
    obj.logger = MagicMock()
    obj.permission_error = False
    obj._usb_permission_attempt = 0
    obj._usb_permission_watching = False
    return obj


def test_second_failure_does_not_arm_a_second_timer(engine):
    with patch.object(_core.threading, "Timer") as timer:
        _core.CoreEngine._schedule_usb_permission_retry(engine)
        _core.CoreEngine._schedule_usb_permission_retry(engine)
        _core.CoreEngine._schedule_usb_permission_retry(engine)
    assert timer.call_count == 1
    assert engine._usb_permission_attempt == 1, "the back-off advanced without a retry"


def test_pending_retry_is_reported_until_it_fires(engine):
    assert not _core._usb_permission_retry_pending(engine)
    with patch.object(_core.threading, "Timer") as timer:
        _core.CoreEngine._schedule_usb_permission_retry(engine)
    assert _core._usb_permission_retry_pending(engine)

    _, callback = timer.call_args[0]
    engine._device_ready = False
    engine.configure_virtual_sinks = MagicMock()
    callback()
    assert not _core._usb_permission_retry_pending(engine)
    engine.configure_virtual_sinks.assert_called_once()


def test_retry_skips_detection_when_already_acquired(engine):
    """A udev event got the device in the meantime: do not re-claim it."""
    with patch.object(_core.threading, "Timer") as timer:
        _core.CoreEngine._schedule_usb_permission_retry(engine)
    _, callback = timer.call_args[0]
    engine._device_ready = True
    engine.configure_virtual_sinks = MagicMock()
    callback()
    engine.configure_virtual_sinks.assert_not_called()


def test_expired_deadline_is_not_pending(engine):
    engine._usb_permission_retry_due = time.monotonic() - 1.0
    assert not _core._usb_permission_retry_pending(engine)


# ── the EACCES message ───────────────────────────────────────────────────────

def test_hint_blames_missing_rules_only_when_they_are_missing():
    with patch.object(_core, "_installed_udev_rules", return_value=None):
        hint = _core._eacces_cause_hint("REMEDY")
    assert "udev rules are missing" in hint
    assert "REMEDY" in hint


def test_hint_with_rules_installed_points_at_the_device():
    path = "/etc/udev/rules.d/91-steelseries-arctis.rules"
    with patch.object(_core, "_installed_udev_rules", return_value=path):
        hint = _core._eacces_cause_hint("REMEDY")
    assert "missing" not in hint
    assert path in hint
    assert "-110" in hint
    assert "REMEDY" not in hint
