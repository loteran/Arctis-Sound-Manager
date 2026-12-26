# SPDX-License-Identifier: GPL-3.0-or-later
"""Exercise the shortcut session without PyGObject or a desktop bus."""
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from arctis_sound_manager.clip_shortcut import (
    ClipShortcut, DEFAULT_TRIGGER, GlobalShortcuts, REQUEST, SESSION, SHORTCUT_ID,
)


def _params(*args):
    return SimpleNamespace(unpack=lambda: args)


@pytest.fixture
def portal(monkeypatch):
    """Deliver Response inside the nested loop, like Gio on the UI thread."""
    def subscribe(dest, iface, name, path, arg, flags, fn):
        bus.signals[name] = fn
        return name

    bus = Mock()
    bus.get_unique_name.return_value = ":1.23"
    bus.signals = {}
    bus.signal_subscribe.side_effect = subscribe
    bus.signal_unsubscribe.side_effect = bus.signals.pop
    loop = Mock()
    glib = SimpleNamespace(Variant=lambda sig, value: value,
                           MainLoop=lambda: loop, timeout_add_seconds=Mock(return_value=4),
                           source_remove=Mock())
    gio = Mock()
    gio.bus_get_sync.return_value = bus
    monkeypatch.setitem(sys.modules, "gi", Mock())
    monkeypatch.setitem(sys.modules, "gi.repository", SimpleNamespace(Gio=gio, GLib=glib))

    bus.response = (0, {"shortcuts": [("mic", {"trigger_description": "F17"})]})

    def run():
        _, _, _, method, args, *_ = bus.call_sync.call_args.args
        if method == "CreateSession":
            session = "/session/" + args[0]["session_handle_token"]
            answer = (0, {"session_handle": session})
        elif bus.response is None:
            glib.timeout_add_seconds.call_args.args[1]()
            return
        elif callable(bus.response):
            bus.response()
            return
        else:
            answer = bus.response
        bus.signals["Response"](_params(*answer))

    loop.run.side_effect = run
    return bus


def test_one_session_dispatches_each_action_and_reports_granted_triggers(portal):
    clip, mic, changed = Mock(), Mock(), Mock()
    keys = GlobalShortcuts({SHORTCUT_ID: ("Clip", DEFAULT_TRIGGER, clip),
                            "mic": ("Microphone", "F16", mic)}, changed)
    assert keys.bind() and keys.bind()
    create, bind = portal.call_sync.call_args_list
    assert create.args[3] == "CreateSession"
    assert bind.args[3] == "BindShortcuts"
    assert bind.args[4][1] == [
        (SHORTCUT_ID, {"description": "Clip", "preferred_trigger": DEFAULT_TRIGGER}),
        ("mic", {"description": "Microphone", "preferred_trigger": "F16"}),
    ]
    assert keys.current_trigger("mic") == "F17"
    assert keys.current_trigger(SHORTCUT_ID) is None

    activated = portal.signals["Activated"]
    for session, sid in [("/unrelated", "mic"), (keys.session, "other"), (keys.session, "mic")]:
        activated(None, None, None, None, None, _params(session, sid, 42, {}))
    mic.assert_called_once_with()
    clip.assert_not_called()
    portal.signals["ShortcutsChanged"](
        None, None, None, None, None,
        _params(keys.session, [(SHORTCUT_ID, {"trigger_description": "Alt+F"})]))
    changed.assert_called_once_with()
    assert keys.current_trigger("mic") is None
    assert keys.current_trigger(SHORTCUT_ID) == "Alt+F"
    activated(None, None, None, None, None, _params(keys.session, SHORTCUT_ID, 43, {}))
    clip.assert_called_once_with()
    assert keys.configure()
    assert portal.call_sync.call_args.args[3] == "ConfigureShortcuts"


def test_registration_without_a_key_is_distinct_from_an_omitted_action(portal):
    fired = []
    keys = GlobalShortcuts({
        SHORTCUT_ID: ("Clip", DEFAULT_TRIGGER, lambda: fired.append("clip")),
        "mic": ("Microphone", "F16", lambda: fired.append("mic")),
    })
    portal.response = (0, {"shortcuts": [(SHORTCUT_ID, {"trigger_description": ""})]})
    assert keys.bind()

    def activate(sid):
        portal.signals["Activated"](None, None, None, None, None, _params(keys.session, sid))

    activate("mic")
    activate(SHORTCUT_ID)
    assert fired == ["clip"]
    assert keys.registered(SHORTCUT_ID) and keys.current_trigger(SHORTCUT_ID) is None
    assert not keys.registered("mic")
    portal.signals["ShortcutsChanged"](
        None, None, None, None, None, _params(keys.session, [("mic", {})]))
    activate(SHORTCUT_ID)
    activate("mic")
    assert fired == ["clip", "mic"]
    assert not keys.registered(SHORTCUT_ID)
    assert keys.registered("mic") and keys.current_trigger("mic") is None
    keys.close()
    assert not keys.registered("mic")


def test_missing_portal_is_not_a_global_binding(monkeypatch):
    monkeypatch.setitem(sys.modules, "gi", None)
    keys = GlobalShortcuts({"mic": ("Microphone", "F16", Mock())})
    assert not keys.bind() and not keys.configure()
    assert keys.current_trigger("mic") is None
    keys.close()


def test_close_and_rebind_ignore_delayed_signals(portal):
    fired = Mock()
    keys = GlobalShortcuts({"mic": ("Microphone", "F16", fired)})
    assert keys.bind()
    previous = keys.session
    activate = portal.signals["Activated"]
    closed = portal.signals["Closed"]
    keys.close()
    keys.close()
    assert not portal.signals
    assert not keys.available and not keys.configure()
    assert keys.current_trigger("mic") is None
    assert portal.call_sync.call_count == 3
    assert portal.call_sync.call_args.args[1:4] == (previous, SESSION, "Close")
    activate(None, None, None, None, None, _params(previous, "mic"))
    assert keys.bind() and keys.session != previous
    activate(None, None, None, None, None, _params(previous, "mic"))
    closed(None, None, previous, None, None, None)
    fired.assert_not_called()
    assert keys.available


@pytest.mark.parametrize("reason", ["declined", "timed_out", "closed", "bus_error"])
def test_interrupted_bind_leaves_no_session_or_subscriptions(portal, reason):
    keys = GlobalShortcuts({"mic": ("Microphone", "F16", Mock())})
    portal.response = {"declined": (1, {}), "timed_out": None, "closed": keys.close,
                       "bus_error": Mock(side_effect=RuntimeError)}[reason]
    assert not keys.bind()
    assert not keys.available and keys.session is None
    assert not portal.signals
    closed = [call.args[2] for call in portal.call_sync.call_args_list if call.args[3] == "Close"]
    assert closed.count(SESSION) == 1
    if reason in ("timed_out", "closed"):
        assert REQUEST in closed


def test_portal_closing_a_session_clears_its_shortcuts(portal):
    changed = Mock()
    keys = GlobalShortcuts({"mic": ("Microphone", "F16", Mock())}, changed)
    assert keys.bind()
    portal.signals["Closed"](None, None, keys.session, None, None, None)
    assert not portal.signals and not keys.available
    assert keys.current_trigger("mic") is None
    changed.assert_called_once_with()
    assert portal.call_sync.call_count == 2  # no second Close


def test_clip_only_caller_keeps_original_id_and_default_trigger(portal):
    portal.response = (0, {"shortcuts": [(SHORTCUT_ID, {"trigger_description": "Alt+F"})]})
    keys = ClipShortcut(Mock())
    assert keys.bind()
    assert keys.current_trigger() == "Alt+F"
    [(sid, props)] = portal.call_sync.call_args.args[4][1]
    assert sid == "save-clip" and props["preferred_trigger"] == "ALT+f"
