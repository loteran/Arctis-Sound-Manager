"""Timers that only serve a hidden page must be paused, then resumed and
refreshed on show (idle CPU of the tray-only process)."""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from unittest.mock import MagicMock

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication

from arctis_sound_manager.gui import channel_output_selector as cos
from arctis_sound_manager.gui.clips_page import ClipsPage
from arctis_sound_manager.gui.sonar_page import SonarPage


@pytest.fixture
def selector(monkeypatch):
    QApplication.instance() or QApplication([])
    calls = []
    monkeypatch.setattr(cos.ChannelOutputSelector, "_available",
                        lambda self: calls.append(1) or [])
    monkeypatch.setattr(cos, "load_channel_outputs", lambda: {})
    sel = cos.ChannelOutputSelector("game")
    calls.clear()
    yield sel, calls
    sel.shutdown()


def test_channel_selector_idle_until_shown_then_refreshes(selector):
    sel, calls = selector
    assert not sel._timer.isActive()          # built hidden: no polling
    sel.show()
    assert sel._timer.isActive()
    assert calls, "must refresh once on show"
    sel.hide()
    assert not sel._timer.isActive()


def test_channel_selector_not_restarted_after_shutdown(selector):
    sel, _ = selector
    sel.shutdown()
    sel.show()
    assert not sel._timer.isActive()


@pytest.fixture(autouse=True)
def _no_qwidget_events(monkeypatch):
    # The stubs below have no C++ half; the base handlers would refuse them.
    from PySide6.QtWidgets import QWidget
    monkeypatch.setattr(QWidget, "showEvent", lambda self, e: None)
    monkeypatch.setattr(QWidget, "hideEvent", lambda self, e: None)


def _stub(cls):
    """A bare instance of *cls* that skips the Qt constructor, so the real
    show/hide handlers run without building the whole page."""
    obj = cls.__new__(cls)
    return obj


def test_sonar_safe_mode_poll_follows_visibility():
    page = _stub(SonarPage)
    page._refresh_safe_mode_banner = MagicMock()
    page._safe_mode_timer = MagicMock()
    SonarPage.showEvent(page, MagicMock())
    page._refresh_safe_mode_banner.assert_called_once()
    page._safe_mode_timer.start.assert_called_once()
    SonarPage.hideEvent(page, MagicMock())
    page._safe_mode_timer.stop.assert_called_once()


def test_clips_tick_follows_visibility_but_game_poll_keeps_running():
    page = _stub(ClipsPage)
    page._closing = False
    page._update_status = MagicMock()
    page._timer = MagicMock()
    page._game_timer = MagicMock()
    ClipsPage.showEvent(page, MagicMock())
    page._update_status.assert_called_once()
    page._timer.start.assert_called_once()
    ClipsPage.hideEvent(page, MagicMock())
    page._timer.stop.assert_called_once()
    page._game_timer.stop.assert_not_called()   # arms the capture while hidden
