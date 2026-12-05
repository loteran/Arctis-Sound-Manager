# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later
"""
#445: with headset_idle_off_minutes > 0, the idle cut released the last hop
into the headset's output. When the headset came back on, ASM redirected the
default sink and moved streams onto channels whose output was still cut, and
PipeWire hung; every later watchdog tick then failed its pw-dump, so the
restore that only the watchdog knew how to do never came. A battery swap made
it worse: the delayed offline redirect and the power-on redirect ran at once.
"""

from __future__ import annotations

import threading
from unittest.mock import MagicMock

from arctis_sound_manager import sonar_to_pipewire
from arctis_sound_manager.core import CoreEngine
from arctis_sound_manager.idle_detect import IdleTracker
from arctis_sound_manager.pactl import PulseAudioManager


def _cut_tracker() -> IdleTracker:
    t = IdleTracker(idle_after_s=10, min_transition_interval_s=0)
    t.feed(0.0, False)
    assert t.feed(20.0, False) == "cut"
    return t


def test_wake_leaves_idle_without_counting_a_transition():
    t = _cut_tracker()
    assert t.wake(30.0) is True
    assert t.state == "active"
    assert t._recent_transitions == [20.0]
    assert t.wake(31.0) is False  # already active


def test_wake_does_nothing_on_a_disarmed_tracker():
    t = _cut_tracker()
    t.disarmed = True
    t.state = "active"
    assert t.wake(30.0) is False


def _engine(tracker, idle_minutes=15):
    engine = MagicMock()
    engine._idle_tracker = tracker
    engine._idle_off_minutes.return_value = idle_minutes
    engine.device_config.online_status.status_variable = "headset_power_status"
    engine.is_device_online.return_value = True
    engine._wake_from_idle_cut.side_effect = (
        lambda: CoreEngine._wake_from_idle_cut(engine))
    return engine


def test_power_on_relinks_a_cut_output_before_redirecting(monkeypatch):
    order = []
    monkeypatch.setattr(sonar_to_pipewire, "ensure_spatial_eq_links",
                        lambda *a, **k: order.append("spatial"))
    monkeypatch.setattr(sonar_to_pipewire, "ensure_physical_output_links",
                        lambda *a, **k: order.append("physical"))
    engine = _engine(_cut_tracker())
    engine.redirect_to_media_sink.side_effect = lambda: order.append("redirect")

    CoreEngine.on_device_status_changed(engine, "headset_power_status", 1)

    assert order == ["spatial", "physical", "redirect"]
    assert engine._idle_tracker.state == "active"


def test_power_on_without_a_cut_does_not_touch_links(monkeypatch):
    calls = []
    monkeypatch.setattr(sonar_to_pipewire, "ensure_physical_output_links",
                        lambda *a, **k: calls.append(1))
    engine = _engine(IdleTracker())

    CoreEngine.on_device_status_changed(engine, "headset_power_status", 1)

    assert calls == []
    engine.redirect_to_media_sink.assert_called_once()


def test_observation_only_mode_never_relinks(monkeypatch):
    calls = []
    monkeypatch.setattr(sonar_to_pipewire, "ensure_physical_output_links",
                        lambda *a, **k: calls.append(1))
    engine = _engine(_cut_tracker(), idle_minutes=0)

    CoreEngine.on_device_status_changed(engine, "headset_power_status", 1)

    assert calls == []


def test_redirects_never_overlap():
    """Two redirects from two threads reach the server one at a time: every
    pulse call goes through the audio-action queue."""
    pam = PulseAudioManager.__new__(PulseAudioManager)
    pam.logger = MagicMock()
    pam._REDIRECT_MAX_ATTEMPTS = 1
    inside, overlap = [0], []

    def body():
        inside[0] += 1
        overlap.append(inside[0])
        threading.Event().wait(0.05)
        inside[0] -= 1
        return []  # no sink found: the redirect ends right after listing

    pam.sink_list_wrapper = body
    threads = [threading.Thread(target=pam.redirect_audio, args=(n,))
               for n in ("Odyssey", "Arctis_Media")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert max(overlap) == 1


def test_offline_redirect_rechecks_inside_the_queued_job(monkeypatch):
    """The headset came back while the offline timer was firing: the online
    check runs inside the same serialized job as the redirect, so no redirect."""
    from arctis_sound_manager import core

    fired = []
    monkeypatch.setattr(core.threading, "Timer",
                        lambda delay, fn: MagicMock(start=lambda: fired.append(fn)))
    online = [False]
    engine = MagicMock()
    engine._stopping = False
    engine._offline_redirect_timer = None
    engine.is_device_online.side_effect = lambda: online[0]

    CoreEngine._schedule_offline_redirect(engine)
    online[0] = True
    fired[0]()

    engine.redirect_audio_on_disconnect.assert_not_called()
