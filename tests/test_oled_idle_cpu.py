# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later
"""The OLED stops burning CPU while nothing changes.

Two sources: the refresh loop repainted the same picture every 5 s, and the
five marquee threads polled every 50 ms even with nothing to scroll.
"""
from __future__ import annotations

import threading
import time as time_mod
from types import SimpleNamespace

import pytest

from arctis_sound_manager import oled_manager
from arctis_sound_manager.oled_manager import (
    _FRAME_RESEND_KEEPALIVE_S,
    _FRAME_RESEND_SAFETY_S,
    OledManager,
)


class _Dev:
    def __init__(self):
        self.calls = 0

    def ctrl_transfer(self, *a, **k):
        self.calls += 1


class _Core:
    def __init__(self, dev):
        self.usb_device = dev
        self._usb_write_lock = threading.Lock()
        self.device_config = None
        self.general_settings = SimpleNamespace(
            oled_brightness=5, oled_custom_display=True, oled_scroll_speed=0,
            oled_eq_scroll_speed=0, oled_show_eq=True, oled_show_profile=True,
            oled_show_eq_chat=True, oled_show_media=True, oled_screen_timeout=0,
            oled_off_when_away=False)


class _Clock:
    t = 1000.0


@pytest.fixture
def mgr(monkeypatch):
    dev = _Dev()
    m = OledManager(_Core(dev))
    frame = {"bytes": b"\x01"}
    monkeypatch.setattr(m._renderer, "crop_frame", lambda *a, **k: frame["bytes"])
    monkeypatch.setattr(m._protocol, "build_frame_packets", lambda *a, **k: [[0, 1], [0, 2]])
    m._current_image = object()
    m._frame = frame
    m._dev = dev
    clock = _Clock()
    clock.t = 1000.0
    monkeypatch.setattr(oled_manager.time, "monotonic", lambda: clock.t)
    monkeypatch.setattr(oled_manager.time, "sleep", lambda *_: None)
    m._clock = clock
    return m


def test_identical_frame_is_not_resent(mgr):
    mgr._send_current_frame()
    assert mgr._dev.calls == 2
    mgr._clock.t += 5
    mgr._send_current_frame()
    assert mgr._dev.calls == 2


def test_changed_frame_is_sent(mgr):
    mgr._send_current_frame()
    mgr._frame["bytes"] = b"\x02"
    mgr._send_current_frame()
    assert mgr._dev.calls == 4


def test_burn_in_shift_changes_the_frame_and_is_sent(mgr, monkeypatch):
    # The shift moves the crop origin; the cropped bytes differ.
    def crop(img, offset, header_h=0, x=0):
        return bytes([x + 5, offset + 5])
    monkeypatch.setattr(mgr._renderer, "crop_frame", crop)
    mgr._send_current_frame()
    mgr._burn_in_x = 1
    mgr._send_current_frame()
    assert mgr._dev.calls == 4


def test_failed_send_forces_a_full_resend(mgr, monkeypatch):
    mgr._send_current_frame()
    mgr._frame["bytes"] = b"\x02"
    ok = {"v": False}
    monkeypatch.setattr(mgr, "_send_oled_packet", lambda p, control=False: ok["v"])
    mgr._send_current_frame()            # fails: nothing recorded
    ok["v"] = True
    sent = []
    monkeypatch.setattr(mgr, "_send_oled_packet", lambda p, control=False: sent.append(p) or True)
    mgr._send_current_frame()            # same bytes, but the last send failed
    assert len(sent) == 2
    mgr._send_current_frame()            # now acknowledged: skipped
    assert len(sent) == 2


def test_reconnect_forces_resend(mgr):
    mgr._send_current_frame()
    mgr._core.usb_device = _Dev()
    mgr._send_current_frame()
    assert mgr._core.usb_device.calls == 2


@pytest.mark.parametrize("event", ["hand_back", "go_dark", "splash"])
def test_screen_events_force_resend(mgr, event, monkeypatch):
    mgr._core.general_settings.oled_custom_display = True
    mgr._send_current_frame()
    if event == "hand_back":
        mgr._hand_back_screen()
    elif event == "go_dark":
        mgr._go_dark()
    else:
        mgr._show_splash()
    before = mgr._dev.calls
    mgr._send_current_frame()
    assert mgr._dev.calls == before + 2


def test_screen_back_on_forces_resend(mgr, monkeypatch):
    mgr._core.device_status = {"x": 1}
    mgr._send_current_frame()
    mgr._screen_off = True
    monkeypatch.setattr(mgr, "update_display", lambda activity=True: None)
    # _wake path: invalidates before lighting up and redrawing.
    mgr._wake()
    before = mgr._dev.calls
    mgr._send_current_frame()
    assert mgr._dev.calls == before + 2


@pytest.mark.parametrize("keepalive,age", [(True, _FRAME_RESEND_KEEPALIVE_S),
                                           (False, _FRAME_RESEND_SAFETY_S)])
def test_safety_net_resends_after_the_interval(mgr, keepalive, age):
    mgr._keepalive = keepalive
    mgr._send_current_frame()
    mgr._clock.t += age - 1
    mgr._send_current_frame()
    assert mgr._dev.calls == 2
    mgr._clock.t += 2
    mgr._send_current_frame()
    assert mgr._dev.calls == 4


def test_keepalive_device_still_gets_brightness_every_cycle(mgr):
    mgr.set_brightness(5)
    sent = []
    mgr._send_oled_packet = lambda p, control=False: sent.append(control) or True
    mgr._keepalive = True
    mgr._keep_brightness(5)
    mgr._keep_brightness(5)
    assert sent == [True, True]
    mgr._keepalive = False
    mgr._keep_brightness(5)
    assert sent == [True, True]


def test_eq_probe_skipped_when_eq_line_hidden(mgr, monkeypatch):
    calls = []
    monkeypatch.setattr(oled_manager, "playing_channels", lambda **_kw: calls.append(1) or set())
    gs = mgr._core.general_settings
    gs.oled_show_eq = False
    # Only the gate is under test: stop right after it.
    monkeypatch.setattr(mgr, "_hardware_eq_active", lambda: False)
    monkeypatch.setattr(mgr, "_displayed_eq", lambda ch: (_ for _ in ()).throw(RuntimeError("stop")))
    mgr._core.device_status = {"x": 1}
    monkeypatch.setattr(oled_manager, "parsed_status", lambda *a: {})
    monkeypatch.setattr(oled_manager.profile_manager, "active_profile_name", lambda: "p")
    with pytest.raises(RuntimeError):
        mgr.update_display(activity=False)
    assert calls == []


# --- marquee threads: no polling ---------------------------------------------

class _CountingEvent(threading.Event):
    def __init__(self):
        super().__init__()
        self.waits = 0

    def wait(self, timeout=None):
        self.waits += 1
        return super().wait(timeout)


LOOPS = [
    ("_scroll_loop", "_reset_scroll_event", "_scroll_thread"),
    ("_eq_scroll_loop", "_eq_reset_event", "_eq_scroll_thread"),
    ("_profile_scroll_loop", "_profile_reset_event", "_profile_scroll_thread"),
    ("_eq_chat_scroll_loop", "_eq_chat_reset_event", "_eq_chat_scroll_thread"),
    ("_media_scroll_loop", "_media_reset_event", "_media_scroll_thread"),
]


@pytest.mark.parametrize("loop,event,attr", LOOPS)
def test_idle_marquee_sleeps_until_woken_or_stopped(monkeypatch, loop, event, attr):
    m = OledManager(_Core(_Dev()))
    ev = _CountingEvent()
    setattr(m, event, ev)
    polls = []
    real_wait = m._stop_event.wait
    m._stop_event.wait = lambda t=None: polls.append(t) or real_wait(t)
    th = threading.Thread(target=getattr(m, loop), daemon=True)
    setattr(m, attr, th)
    th.start()
    time_mod.sleep(0.4)
    # Old behaviour: ~8 wakeups in 0.4 s, all on the stop event.
    assert polls == []
    assert ev.waits <= 1
    # Woken on demand: it looks at the settings again.
    ev.set()
    time_mod.sleep(0.2)
    assert ev.waits == 2
    # Stop wakes it at once, far inside the idle recheck period.
    t0 = time_mod.monotonic()
    m.stop()
    assert not th.is_alive()
    assert time_mod.monotonic() - t0 < 1.5


def test_scrolling_cadence_is_unchanged(monkeypatch):
    """While scrolling the wait is exactly the speed's interval."""
    m = OledManager(_Core(_Dev()))
    seen = []
    monkeypatch.setattr(m, "_wait_on", lambda ev, s: seen.append(s) or True)
    m._scroll_wait(0.4)
    m._eq_scroll_wait(0.1)
    assert seen == [0.4, 0.1]


def test_text_change_wakes_the_matching_marquee(mgr):
    mgr._wake_scroll_threads("a", "Game", "Flat", "Flat", 64)
    for e in (mgr._profile_reset_event, mgr._eq_reset_event,
              mgr._eq_chat_reset_event, mgr._reset_scroll_event):
        e.clear()
    mgr._wake_scroll_threads("a much longer profile", "Game", "Flat", "Flat", 64)
    assert mgr._profile_reset_event.is_set()
    assert not mgr._eq_reset_event.is_set()
    mgr._wake_scroll_threads("a much longer profile", "Game", "Flat", "Flat", 90)
    assert mgr._reset_scroll_event.is_set()
