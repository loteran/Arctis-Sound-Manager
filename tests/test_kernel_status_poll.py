# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later
"""hid-steelseries-arctis (Linux 7.3+) polls the Arctis 1 Xbox, Arctis 7
2018/2019 and Arctis 9 every 3 s. With the hidraw transport it stays bound,
and its replies reach hidraw too: ASM reads them instead of asking again."""

from __future__ import annotations

import asyncio
import threading
import time
from collections import deque
from pathlib import Path
from unittest.mock import MagicMock

from ruamel.yaml import YAML

from arctis_sound_manager import kernel_status_poll
from arctis_sound_manager.config import DeviceConfiguration
from arctis_sound_manager.core import CoreEngine

DEVICES_DIR = Path(__file__).parent.parent / "src" / "arctis_sound_manager" / "devices"
_yaml = YAML(typ="safe")


def _cfg(name: str) -> DeviceConfiguration:
    return DeviceConfiguration(_yaml.load(DEVICES_DIR / name))


def _bind(tmp_path: Path, hid_name: str, usb_interface: str) -> Path:
    device = tmp_path / "devices" / "usb1" / "1-2" / usb_interface / hid_name
    device.mkdir(parents=True)
    drivers = tmp_path / "drivers"
    drivers.mkdir(exist_ok=True)
    (drivers / hid_name).symlink_to(device)
    return drivers


def test_found_only_on_the_interface_the_driver_polls(tmp_path):
    drivers = _bind(tmp_path, "0003:1038:12AD.0007", "1-2:1.5")
    assert kernel_status_poll.kernel_polling_interface(0x12ad, drivers) == 5
    # Bound to another interface of the same headset: not the polling one.
    other = _bind(tmp_path / "x", "0003:1038:12C2.0001", "1-2:1.3")
    assert kernel_status_poll.kernel_polling_interface(0x12c2, other) is None


def test_not_for_unsupported_models_or_without_the_driver(tmp_path):
    drivers = _bind(tmp_path, "0003:1038:12E0.0001", "1-2:1.4")
    assert kernel_status_poll.kernel_polling_interface(0x12e0, drivers) is None  # Nova Pro Wireless
    assert kernel_status_poll.kernel_polling_interface(0x12ad, tmp_path / "missing") is None


def _engine(cfg: DeviceConfiguration) -> MagicMock:
    engine = MagicMock()
    engine.device_config = cfg
    engine.device_status = {}
    engine._device_lock = threading.RLock()
    engine._usb_write_lock = threading.Lock()
    engine._last_usb_write_monotonic = 0.0
    engine._untagged_requests_pending = deque()
    engine._last_status_reply_monotonic = float("-inf")
    engine.guess_interface_endpoint.return_value = (0x81, 64)
    engine.get_command_endpoint_address.return_value = 0
    engine._hidraw = None
    return engine


def _read(engine: MagicMock, frame: list[int], interface: int = 0) -> None:
    engine.usb_device.read.return_value = frame + [0] * (64 - len(frame))
    asyncio.run(CoreEngine.listen_endpoint_loop(engine, interface))


A9_ONLINE = [0xaa, 0x01, 0x00, 0x9c, 0x00, 0x00, 0x00, 0x00, 0x00, 0x05, 0x07]


def test_arctis_9_reads_the_reply_to_the_kernels_request():
    engine = _engine(_cfg("arctis_9.yaml"))
    engine.kernel_status_interface.return_value = 0
    _read(engine, A9_ONLINE)
    assert engine.device_status["headset_battery_charge"] == 0x9c
    assert engine.device_status["chat_mix"] == 0x05
    assert engine._last_status_reply_monotonic > float("-inf")


def test_arctis_9_still_ignores_unasked_frames_without_the_driver():
    engine = _engine(_cfg("arctis_9.yaml"))
    engine.kernel_status_interface.return_value = None
    _read(engine, A9_ONLINE)
    assert engine.device_status == {}


def test_tagged_reply_refreshes_the_status_clock():
    engine = _engine(_cfg("arctis_7.yaml"))
    engine.kernel_status_interface.return_value = 5
    _read(engine, [0x06, 0x18, 0x40], interface=5)
    assert engine.device_status["headset_battery_charge"] == 0x40
    assert engine._last_status_reply_monotonic > float("-inf")


def test_skipping_the_main_request_keeps_the_chatmix_query():
    """The kernel asks the Arctis 7's battery, not its dial (#220)."""
    engine = _engine(_cfg("arctis_7.yaml"))
    CoreEngine.request_device_status(engine, main=False)
    sent = [c.args[0][0] for c in engine.send_command.call_args_list]
    assert sent == [0x0624]
    CoreEngine.request_device_status(engine)
    sent = [c.args[0][0] for c in engine.send_command.call_args_list]
    assert sent == [0x0624, 0x0618, 0x0624]


def test_asm_asks_again_once_the_kernels_replies_stop():
    engine = _engine(_cfg("arctis_7.yaml"))
    engine.kernel_status_interface.return_value = 5
    engine._last_status_reply_monotonic = time.monotonic()
    assert CoreEngine._kernel_polls_status_now(engine) is True
    engine._last_status_reply_monotonic = time.monotonic() - kernel_status_poll.FALLBACK_S - 1
    assert CoreEngine._kernel_polls_status_now(engine) is False
    engine.kernel_status_interface.return_value = None
    engine._last_status_reply_monotonic = time.monotonic()
    assert CoreEngine._kernel_polls_status_now(engine) is False


# ── Arctis Pro Wireless (for-7.5): the base cannot take two askers ───────────

def _apw(kernel: bool = True) -> MagicMock:
    engine = _engine(_cfg("arctis_pro_wireless.yaml"))
    engine.usb_device.idProduct = 0x1290
    engine.kernel_status_interface.return_value = 0 if kernel else None
    engine._kernel_poll_shared_since = float("-inf")
    engine._status_left_to_kernel = lambda r: CoreEngine._status_left_to_kernel(engine, r)
    engine.send_command = lambda c, e: CoreEngine.send_command(engine, c, e)
    return engine


def _written(engine: MagicMock) -> list[int]:
    return [c.args[4][0] for c in engine.usb_device.ctrl_transfer.call_args_list]


def test_pro_wireless_driver_is_found(tmp_path):
    drivers = _bind(tmp_path, "0003:1038:1290.0003", "1-2:1.0")
    assert kernel_status_poll.kernel_polling_interface(0x1290, drivers) == 0


def test_pro_wireless_replies_are_told_apart_like_the_driver_does():
    engine = _apw()
    _read(engine, [0x04, 0x02])
    _read(engine, [0x03, 0x00])
    assert engine.device_status == {"headset_power_status": 0x04,
                                    "headset_battery_charge": 0x03}
    _read(engine, [0x01, 0x07])  # neither reply
    assert engine.device_status["headset_battery_charge"] == 0x03
    _read(engine, [0x02, 0x02])  # headset off
    assert engine.device_status["headset_power_status"] == 0x02


def test_pro_wireless_is_not_asked_while_the_driver_asks():
    engine = _apw()
    CoreEngine.request_device_status(engine)
    assert _written(engine) == []
    assert not engine._untagged_requests_pending


def test_pro_wireless_settings_still_go_out_while_the_driver_asks():
    engine = _apw()
    engine.send_command([0x39, 0xaa, 0x02], 0)
    assert _written(engine) == [0x39]


def test_pro_wireless_is_asked_without_the_driver_or_once_it_goes_quiet():
    engine = _apw(kernel=False)
    CoreEngine.request_device_status(engine)
    assert _written(engine) == [0x41, 0x40, 0x42]

    engine = _apw()
    CoreEngine.request_device_status(engine)
    engine._kernel_poll_shared_since -= kernel_status_poll.FALLBACK_S + 1
    CoreEngine.request_device_status(engine)
    assert _written(engine) == [0x41, 0x40, 0x42]
