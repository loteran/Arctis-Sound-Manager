"""The tray no longer prebuilds the main window (it costs ~120 MB resident).
It is built on first open, or in the background only when Clips needs it."""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from arctis_sound_manager.gui import systray_app

Tray = systray_app.QSystrayApp


@pytest.fixture()
def tray():
    return SimpleNamespace(logger=MagicMock(), _ensure_main_app=MagicMock(return_value=object()),
                           _shortcuts=MagicMock(), is_stopping=lambda: False)


def test_no_prebuild_machinery_left():
    assert not hasattr(Tray, '_prebuild_main_window')
    assert not hasattr(systray_app, '_PREBUILD_AFTER_READY_MS')


def test_first_device_status_builds_nothing(monkeypatch):
    shots = []
    monkeypatch.setattr(systray_app.QTimer, 'singleShot', lambda *a: shots.append(a))
    t = SimpleNamespace(last_device_status=None, _update_tray_icon=MagicMock())
    Tray.on_new_status(t, {'headset': {'x': {'value': 1}}})
    assert shots == []


def test_clips_off_builds_nothing(tray, monkeypatch):
    monkeypatch.setattr('arctis_sound_manager.gui.clips_setup.clips_active', lambda: False)
    Tray.arm_background_pages(tray)
    tray._shortcuts.reload.assert_called_once()
    tray._ensure_main_app.assert_not_called()


def test_shortcuts_can_be_edited_from_the_tray_alone(tray):
    Tray._open_device_shortcuts(tray)
    tray._shortcuts.edit.assert_called_once_with(None)
    tray.is_stopping = lambda: True
    Tray._open_device_shortcuts(tray)
    tray._shortcuts.edit.assert_called_once()
    tray._ensure_main_app.assert_not_called()


def test_clips_on_builds_hidden(tray, monkeypatch):
    monkeypatch.setattr('arctis_sound_manager.gui.clips_setup.clips_active', lambda: True)
    Tray.arm_background_pages(tray)
    tray._ensure_main_app.assert_called_once()


def test_clips_switched_on_later_builds(monkeypatch):
    """The settings watcher notices the flag and asks for the background build."""
    shots = []
    monkeypatch.setattr(systray_app.QTimer, 'singleShot', lambda ms, fn: shots.append(fn))
    t = SimpleNamespace(
        _settings_watcher=MagicMock(files=lambda: ['f']), _update_tray_icon=MagicMock(),
        last_device_status={}, _refresh_chatmix_osd_settings=MagicMock(),
        arm_background_pages=MagicMock())
    Tray._on_settings_file_changed(t, 'f')
    assert shots == [t.arm_background_pages]
    t._main_app = object()          # already built: nothing to schedule
    shots.clear()
    Tray._on_settings_file_changed(t, 'f')
    assert shots == []


def test_arm_does_not_rebuild_or_build_while_stopping(tray, monkeypatch):
    monkeypatch.setattr('arctis_sound_manager.gui.clips_setup.clips_active', lambda: True)
    tray._main_app = object()
    Tray.arm_background_pages(tray)
    del tray._main_app
    tray.is_stopping = lambda: True
    Tray.arm_background_pages(tray)
    tray._ensure_main_app.assert_not_called()


def test_open_builds_on_demand_with_wait_cursor(tray, monkeypatch):
    calls = []
    monkeypatch.setattr(systray_app.QApplication, 'setOverrideCursor', lambda c: calls.append('set'))
    monkeypatch.setattr(systray_app.QApplication, 'restoreOverrideCursor', lambda: calls.append('restore'))
    monkeypatch.setattr(systray_app.QApplication, 'processEvents', lambda *a: None)
    win = MagicMock()
    tray._ensure_main_app.return_value = SimpleNamespace(main_window=win)
    Tray.open_main_window(tray)
    assert calls == ['set', 'restore']
    win.show.assert_called_once()


def test_paths_that_touch_the_window_work_without_it(monkeypatch):
    t = SimpleNamespace(logger=MagicMock(), tray_icon=MagicMock(), menu_setup=MagicMock(),
                        _staleness_timer=MagicMock(), is_stopping=lambda: False)
    # sonar preset applied from the tray menu: no page to notify
    Tray._on_sonar_preset_applied(t, True, 'game', 'x')
    t.logger.warning.assert_not_called()
    # restart on an upgrade: no window to ask, restarts directly
    import arctis_sound_manager.runtime_staleness as rs
    called = []
    monkeypatch.setattr(rs, 'restart_gui', lambda: called.append(1))
    Tray.restart_on_new_code(t, 'upgraded')
    assert called == [1]
