# SPDX-License-Identifier: GPL-3.0-or-later
"""_call_daemon must work from inside a running event loop (the GUI runs under
one): asyncio.run() refuses to nest, which made the daemon look unreachable in
the Settings page's "Show findings" dialog."""
import asyncio
from unittest.mock import patch

from arctis_sound_manager import status_report


class _Reply:
    message_type = None
    body = ['{"enabled": true}']


class _Bus:
    async def connect(self):
        return self

    async def call(self, msg):
        return _Reply()

    def disconnect(self):
        pass


def _call():
    return status_report._call_daemon("/p", "i.f", "GetWatchSummary", 1.0)


def test_works_outside_a_loop():
    with patch("dbus_next.aio.message_bus.MessageBus", _Bus):
        assert _call() == {"enabled": True}


def test_works_inside_a_running_loop():
    async def main():
        return _call()

    with patch("dbus_next.aio.message_bus.MessageBus", _Bus):
        assert asyncio.run(main()) == {"enabled": True}
