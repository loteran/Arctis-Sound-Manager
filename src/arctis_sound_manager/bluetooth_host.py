# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""Is the headset's Bluetooth link the one to this computer?

The headset reports that *a* device is connected over Bluetooth, never which
one. BlueZ knows the other half: whether this computer is connected to it.
Read-only, and BlueZ is never started just to be asked.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from dbus_next.aio.message_bus import MessageBus
from dbus_next.constants import BusType, MessageFlag, MessageType
from dbus_next.message import Message

_DEVICE_INTERFACE = 'org.bluez.Device1'
_TIMEOUT = 3.0


def headset_is_linked(objects: dict[str, dict[str, dict[str, Any]]]) -> bool:
    """Whether a connected BlueZ device is an Arctis headset.

    `Name` is what the headset calls itself; `Alias` is the label a user can
    change, so it is not used.
    """
    for interfaces in objects.values():
        device = interfaces.get(_DEVICE_INTERFACE)
        if not device:
            continue
        name, connected = device.get('Name'), device.get('Connected')
        if name is None or connected is None:
            continue
        if connected.value and 'arctis' in str(name.value).lower():
            return True
    return False


class BluetoothHostLink:
    """Last known answer: True, False, or None when it could not be read."""

    def __init__(self) -> None:
        self.linked: bool | None = None
        self._bus: MessageBus | None = None
        self._log = logging.getLogger('BluetoothHostLink')

    def clear(self) -> None:
        self.linked = None

    async def refresh(self) -> None:
        try:
            if self._bus is None or not self._bus.connected:
                self._bus = await asyncio.wait_for(
                    MessageBus(bus_type=BusType.SYSTEM).connect(), _TIMEOUT)
            reply = await asyncio.wait_for(self._bus.call(Message(
                destination='org.bluez', path='/',
                interface='org.freedesktop.DBus.ObjectManager',
                member='GetManagedObjects',
                flags=MessageFlag.NO_AUTOSTART)), _TIMEOUT)
            if reply.message_type == MessageType.ERROR:
                self.linked = None
                return
            self.linked = headset_is_linked(reply.body[0])
        except Exception as e:  # noqa: BLE001 — no BlueZ, no system bus: unknown
            self._log.debug(f"BlueZ could not be read: {e!r}")
            self.linked = None
