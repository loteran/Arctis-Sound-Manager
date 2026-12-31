# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later
"""Live Bluetooth state of the Nova 7 Gen 2, and which device holds the link.

The frames were recorded on a 0x22a1 while its owner switched Bluetooth on and
off and connected a phone. The spec declares the byte unused; it is not.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from dbus_next.signature import Variant
from ruamel.yaml import YAML

from arctis_sound_manager.bluetooth_host import BluetoothHostLink, headset_is_linked
from arctis_sound_manager.config import DeviceConfiguration, parsed_status
from arctis_sound_manager.dbus_service import (ArctisManagerDbusStatusService,
                                               DbusManager)

DEVICES = Path(__file__).parent.parent / "src" / "arctis_sound_manager" / "devices"

OFF = "b0 03 64 03 64 64 00 00 00 00 00 00 00 00 00 00"
ON = "b0 03 64 03 64 64 03 00 00 00 00 00 00 00 00 00"
CONNECTED = "b0 03 64 03 64 64 02 00 00 00 00 00 00 00 00 00"


def _config() -> DeviceConfiguration:
    return DeviceConfiguration(YAML(typ="safe").load(DEVICES / "nova_7_perc_battery.yaml"))


def _raw(config, frame: str) -> dict:
    mapping = next(m for m in config.status.response_mapping if m.starts_with == 0xB0)
    return mapping.get_status_values(list(bytes.fromhex(frame)))


def _service(frame: str, linked: bool | None):
    config = _config()
    service = ArctisManagerDbusStatusService.__new__(ArctisManagerDbusStatusService)
    service.core_engine = SimpleNamespace(
        device_config=config, device_status=_raw(config, frame), _device_ready=True)
    service.bluetooth_host = BluetoothHostLink()
    service.bluetooth_host.linked = linked
    return service


def _bluetooth(frame: str, linked: bool | None) -> dict:
    status = json.loads(_service(frame, linked).status_json())["bluetooth"]
    return {k: v["value"] for k, v in status.items() if k != "bluetooth_auto_mute"}


@pytest.mark.parametrize("frame,expected", [(OFF, "off"), (ON, "on"), (CONNECTED, "connected")])
def test_recorded_frames_give_the_live_state(frame, expected):
    assert _bluetooth(frame, None) == {"bluetooth_connection": expected}


def test_a_link_says_whether_it_is_this_computer():
    assert _bluetooth(CONNECTED, True)["bluetooth_device"] == "this_computer"
    assert _bluetooth(CONNECTED, False)["bluetooth_device"] == "other_device"


@pytest.mark.parametrize("frame", [OFF, ON])
def test_no_device_is_named_without_a_link(frame):
    """Even with a stale answer from the last link."""
    assert "bluetooth_device" not in _bluetooth(frame, True)


def test_power_up_setting_reads_with_the_polarity_it_is_written_with():
    config = _config()
    assert parsed_status({"bluetooth_power_status": 0}, config) == {"bluetooth_power_status": "off"}
    assert parsed_status({"bluetooth_power_status": 1}, config) == {"bluetooth_power_status": "on"}


def test_init_sends_the_saved_power_up_setting():
    """A fixed 0 here reset the user's choice every time ASM started."""
    frames = [f for f in _config().device_init if f[0] == 0xB2]
    assert frames == [[0xB2, "settings.bluetooth_power_status"]]


def _device(name: str, connected: bool) -> dict:
    return {"org.bluez.Device1": {"Name": Variant("s", name), "Connected": Variant("b", connected)}}


def test_only_a_connected_arctis_counts():
    assert headset_is_linked({"/a": _device("Arctis Nova 7", True)})
    assert not headset_is_linked({"/a": _device("Arctis Nova 7", False)})
    assert not headset_is_linked({"/a": _device("Some Mouse", True)})
    assert not headset_is_linked({"/a": {"org.bluez.Device1": {}}, "/b": {}})


def test_unreachable_bluez_is_unknown_not_another_device(monkeypatch):
    def no_bus(*_a, **_k):
        raise OSError("no system bus")
    monkeypatch.setattr("arctis_sound_manager.bluetooth_host.MessageBus", no_bus)
    link = BluetoothHostLink()
    link.linked = True
    asyncio.run(link.refresh())
    assert link.linked is None


@pytest.mark.parametrize("frame,asked", [(OFF, 0), (ON, 0), (CONNECTED, 1)])
def test_bluez_is_only_asked_while_a_device_is_connected(frame, asked):
    service = _service(frame, True)
    manager = DbusManager.__new__(DbusManager)
    manager.log = SimpleNamespace(debug=lambda *_: None)
    manager.BLUETOOTH_WATCH_INTERVAL = 0
    calls = []

    async def refresh():
        calls.append(1)

    async def run():
        task = asyncio.create_task(manager._watch_bluetooth_host(service))
        await asyncio.sleep(0)
        manager._stopping = True
        await task

    service.bluetooth_host.refresh = refresh
    asyncio.run(run())
    assert len(calls) == asked
    assert service.bluetooth_host.linked is (True if asked else None)
