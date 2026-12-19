# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""Logout and shutdown must not wait on ASM (#478).

Two stalls on every session end:

- the tray, on SIGTERM, ran the Exit procedure and its blocking
  ``systemctl stop arctis-manager``. systemd holds that stop job back until
  the tray itself is gone (``arctis-manager.service`` is ordered ``Before=``
  the tray's unit), so the tray waited on a job that waited on the tray
  until it was SIGKILLed 10 s later;
- the daemon's shutdown redirects each retried for 2 s a sink that was
  already gone with the session.
"""
from __future__ import annotations

import os
from unittest.mock import MagicMock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from arctis_sound_manager import service_control as sc
from arctis_sound_manager.pactl import PulseAudioManager


@pytest.fixture
def systemd(monkeypatch):
    calls = []
    monkeypatch.setattr(sc, "detect_init", lambda: "systemd")
    monkeypatch.setattr(sc, "manager_available", lambda: True)
    monkeypatch.setattr(sc, "_run", lambda cmd, timeout, capture: calls.append(cmd) or True)
    return calls


def test_stop_no_block_queues_the_job(systemd):
    assert sc.stop("arctis-manager", no_block=True)
    assert systemd[0][:4] == ["systemctl", "--user", "stop", "--no-block"]


def test_stop_blocks_by_default(systemd):
    sc.stop("arctis-manager")
    assert "--no-block" not in systemd[0]


def test_stop_no_block_on_dinit(monkeypatch):
    calls = []
    monkeypatch.setattr(sc, "detect_init", lambda: "dinit")
    monkeypatch.setattr(sc, "manager_available", lambda: True)
    monkeypatch.setattr(sc, "_run", lambda cmd, timeout, capture: calls.append(cmd) or True)
    sc.stop("arctis-manager", no_block=True)
    assert calls and all(c[:3] == ["dinitctl", "stop", "--no-wait"] for c in calls)


def _pam():
    pam = PulseAudioManager.__new__(PulseAudioManager)
    pam.logger = MagicMock()
    pam.listed = 0

    def sinks():
        pam.listed += 1
        return []
    pam.sink_list_wrapper = sinks
    return pam


def test_redirect_retries_while_running(monkeypatch):
    from arctis_sound_manager import pactl
    monkeypatch.setattr(pactl.time, "sleep", lambda s: None)
    pam = _pam()
    pam.redirect_audio("ALC1220 Analog")
    assert pam.listed == PulseAudioManager._REDIRECT_MAX_ATTEMPTS


def test_redirect_looks_once_when_stopping(monkeypatch):
    from arctis_sound_manager import pactl
    slept = []
    monkeypatch.setattr(pactl.time, "sleep", slept.append)
    pam = _pam()
    pam.shutting_down = True
    pam.redirect_audio("ALC1220 Analog")
    assert pam.listed == 1
    assert slept == []
    pam.logger.warning.assert_not_called()


def test_tray_sigterm_does_not_wait_on_the_daemon(monkeypatch):
    pytest.importorskip("PySide6")
    from arctis_sound_manager.gui import systray_app
    from arctis_sound_manager.gui.systray_app import QSystrayApp

    stops = []
    monkeypatch.setattr(systray_app.sc, "stop",
                        lambda *s, **kw: stops.append((s, kw)) or True)
    runs = []
    monkeypatch.setattr(systray_app.subprocess, "run",
                        lambda *a, **kw: runs.append(a[0]) or MagicMock())

    tray = QSystrayApp.__new__(QSystrayApp)
    tray.logger = MagicMock()
    tray.app = MagicMock()
    tray._previous_default_sink = ""
    tray.stop_on_signal()

    assert stops and stops[0][1].get("no_block") is True
    assert not any("kill" in cmd for cmd in runs)
    tray.app.quit.assert_called_once()
