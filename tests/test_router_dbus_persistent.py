"""The router keeps ONE session-bus connection across ticks (cf. #469)."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from dbus_next.constants import MessageType

from arctis_sound_manager.power_status import HeadsetPower
from arctis_sound_manager.scripts import video_router


class FakeBus:
    instances: list = []
    behaviour = "ok"   # ok | raise | hang | error

    def __init__(self):
        self.connected = False
        self.disconnects = 0
        FakeBus.instances.append(self)

    async def connect(self):
        self.connected = True
        return self

    def disconnect(self):
        self.connected = False
        self.disconnects += 1

    async def call(self, msg):
        b = FakeBus.behaviour
        if b == "raise":
            raise OSError("broken pipe")
        if b == "hang":
            await asyncio.sleep(60)
        if b == "error":
            return SimpleNamespace(message_type=MessageType.ERROR, body=[])
        return SimpleNamespace(message_type=MessageType.METHOD_RETURN,
                               body=[json.dumps({})])


@pytest.fixture(autouse=True)
def fake_bus():
    FakeBus.instances = []
    FakeBus.behaviour = "ok"
    video_router.close_headset_power_bus()
    video_router._power_cache = (0.0, HeadsetPower.UNKNOWN)
    with patch("dbus_next.aio.message_bus.MessageBus", FakeBus), \
         patch("arctis_sound_manager.scripts.video_router.extract_power_status",
               return_value=HeadsetPower.ON):
        yield
    video_router.close_headset_power_bus()


def test_many_calls_one_connection():
    for _ in range(5):
        assert video_router.get_headset_power(force=True) == HeadsetPower.ON
    assert len(FakeBus.instances) == 1
    assert FakeBus.instances[0].disconnects == 0


def test_failure_drops_bus_and_next_call_reconnects():
    assert video_router.get_headset_power(force=True) == HeadsetPower.ON
    FakeBus.behaviour = "raise"
    assert video_router.get_headset_power(force=True) == HeadsetPower.UNKNOWN
    assert FakeBus.instances[0].disconnects == 1
    FakeBus.behaviour = "ok"
    assert video_router.get_headset_power(force=True) == HeadsetPower.ON
    assert len(FakeBus.instances) == 2


def test_timeout_drops_bus():
    FakeBus.behaviour = "hang"
    with patch.object(video_router, "_POWER_DBUS_TIMEOUT", 0.05):
        assert video_router.get_headset_power(force=True) == HeadsetPower.UNKNOWN
    assert video_router._power_bus is None
    assert FakeBus.instances[0].disconnects == 1


def test_error_reply_is_unknown_and_keeps_bus():
    # An ERROR reply means the daemon answered over a healthy connection
    # (e.g. no such name): UNKNOWN, but no reason to reconnect.
    FakeBus.behaviour = "error"
    assert video_router.get_headset_power(force=True) == HeadsetPower.UNKNOWN
    assert video_router._power_bus is FakeBus.instances[0]
    assert FakeBus.instances[0].disconnects == 0


def test_disconnected_bus_is_replaced():
    video_router.get_headset_power(force=True)
    FakeBus.instances[0].connected = False
    video_router.get_headset_power(force=True)
    assert len(FakeBus.instances) == 2


def test_close_disconnects_and_closes_loop():
    video_router.get_headset_power(force=True)
    loop = video_router._power_loop
    video_router.close_headset_power_bus()
    assert FakeBus.instances[0].disconnects == 1
    assert video_router._power_bus is None
    assert video_router._power_loop is None
    assert loop.is_closed()
