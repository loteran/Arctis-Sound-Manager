"""The daily opt-in ping leaves from the tray: since 1.7.17 the main window is
only built on first open, and it used to be the only sender."""
import asyncio
import json
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from dbus_next.constants import MessageType

from arctis_sound_manager import telemetry
from arctis_sound_manager.gui import systray_app

Tray = systray_app.QSystrayApp
HEADSET = {'device_name': 'Arctis Nova Elite', 'product_id': '0x2244'}


@pytest.fixture(autouse=True)
def sent(monkeypatch, tmp_path):
    """Isolated state file, and never the real endpoint."""
    monkeypatch.setattr(telemetry, '_TELEMETRY_FILE', tmp_path / 'telemetry.yaml')
    calls = []

    class InlineThread:
        def __init__(self, target, **_):
            self._target = target

        def start(self):
            self._target()

    monkeypatch.setattr(telemetry, 'threading', SimpleNamespace(Thread=InlineThread))
    monkeypatch.setattr(telemetry, '_do_send', lambda *a: calls.append(a))
    return calls


def poll(settings=HEADSET, *, error=None, message_type=MessageType.METHOD_RETURN):
    reply = SimpleNamespace(message_type=message_type, body=[json.dumps(settings)])
    bus = SimpleNamespace(call=AsyncMock(return_value=reply, side_effect=error))
    asyncio.run(Tray.telemetry_poll(SimpleNamespace(logger=MagicMock()), bus))
    return bus


def test_sends_without_any_window(sent):
    telemetry.set_consent(True)
    bus = poll()
    assert sent == [('Arctis Nova Elite', '0x2244')]
    assert bus.call.call_args.args[0].member == 'GetSettings'


@pytest.mark.parametrize('state', [
    {}, {'consent': False}, {'consent': True, 'last_sent': date.today().isoformat()}])
def test_no_consent_or_already_sent_does_not_even_ask_the_daemon(sent, state):
    telemetry._save(state)
    bus = poll()
    bus.call.assert_not_called()
    assert sent == []


@pytest.mark.parametrize('last', [
    (date.today() - timedelta(days=1)).isoformat(), 'garbage', None])
def test_due_again(last):
    telemetry._save({'consent': True, 'last_sent': last})
    assert telemetry.is_due()


@pytest.mark.parametrize('settings', [
    {}, {'device_name': ''}, {**HEADSET, 'generic_device': {'output': 'Speakers'}}])
def test_no_headset_sends_nothing(sent, settings):
    telemetry.set_consent(True)
    poll(settings)
    assert sent == []


def test_daemon_unreachable_is_harmless(sent):
    telemetry.set_consent(True)
    poll(error=TimeoutError())
    poll(message_type=MessageType.ERROR)
    assert sent == []


def test_the_poll_thread_runs_it(monkeypatch):
    """Wired in the tray's background loop, menu closed, window never built."""
    monkeypatch.setattr(systray_app, 'sleep', lambda s: None)
    turns = iter([False, False, True])
    t = SimpleNamespace(is_stopping=lambda: next(turns), do_polling=False,
                        dbus_poll=AsyncMock(), telemetry_poll=AsyncMock())
    Tray.poll_dbus_thread(t)
    t.telemetry_poll.assert_awaited_once()
