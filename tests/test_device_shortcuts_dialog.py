# SPDX-License-Identifier: GPL-3.0-or-later
"""The shortcut editor works on a draft, including devices that are offline."""

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog

from arctis_sound_manager import device_cycle, device_shortcuts
from arctis_sound_manager.gui.device_shortcuts_dialog import DeviceShortcutsDialog
from arctis_sound_manager.remote_control import RemoteError


@pytest.fixture
def editor(monkeypatch):
    QApplication.instance() or QApplication([])
    saved, visited = [], []
    cfg = {"game": {"devices": ["", "hdmi"], "key": "Ctrl+F8"}}
    monkeypatch.setattr(device_shortcuts, "load_shortcuts", lambda: cfg.copy())
    monkeypatch.setattr(device_shortcuts, "save_shortcuts", saved.append)

    def options(channel):
        visited.append(channel)
        if channel == "micro":
            return [("mic-a", "Desk mic"), ("mic-b", "USB headset")]
        return [("", "Headset"), ("usb", "Speakers")]

    monkeypatch.setattr(device_cycle, "device_options", options)
    dialog = DeviceShortcutsDialog(triggers={"game": "Ctrl+F9"}, configure=lambda: True)
    yield dialog, saved, visited
    dialog.deleteLater()


def test_tabs_keep_unsaved_order_and_an_offline_device(editor):
    dialog, saved, visited = editor
    assert visited == ["micro"]
    for row in (0, 1):
        dialog._list.item(row).setCheckState(Qt.CheckState.Checked)
    dialog._list.setCurrentRow(1)
    dialog._move(-1)
    QTest.keyClick(dialog._key, Qt.Key.Key_F16)
    dialog._tabs.setCurrentIndex(device_cycle.CHANNELS.index("game"))
    assert "Ctrl+F9" in dialog._active.text()
    assert dialog._list.item(1).checkState() == Qt.CheckState.Checked
    dialog._tabs.setCurrentIndex(0)
    assert dialog._list.item(0).text() == "USB headset"
    assert not saved
    dialog.accept()
    assert dialog.result() == QDialog.DialogCode.Accepted
    assert saved == [{"micro": {"devices": ["mic-b", "mic-a"], "key": "F16"},
                      "game": {"devices": ["", "hdmi"], "key": "Ctrl+F8"}}]


def test_reject_incomplete_or_duplicate_shortcut_then_allow_command_only(editor):
    dialog, saved, _ = editor
    dialog._list.item(0).setCheckState(Qt.CheckState.Checked)
    dialog.accept()
    assert not saved
    dialog._list.item(1).setCheckState(Qt.CheckState.Checked)
    dialog._key.setKeySequence(QKeySequence("Ctrl+F8"))
    dialog.accept()
    assert not saved
    dialog._key.setKeySequence(QKeySequence("S"))
    dialog.accept()
    assert not saved
    dialog._key.clear()
    dialog.accept()
    assert saved[0]["micro"] == {"devices": ["mic-a", "mic-b"], "key": ""}


def test_disable_removes_only_the_selected_channel(editor):
    dialog, saved, _ = editor
    dialog._tabs.setCurrentIndex(device_cycle.CHANNELS.index("game"))
    dialog._clear()
    dialog.accept()
    assert saved == [{}]


def test_desktop_rebind_updates_only_the_active_label(editor):
    dialog, saved, visited = editor
    dialog._key.setKeySequence(QKeySequence("F16"))
    dialog._list.item(0).setCheckState(Qt.CheckState.Checked)
    dialog.update_triggers({"micro": "F19"})
    assert "F19" in dialog._active.text()
    assert dialog._key.keySequence() == QKeySequence("F16")
    assert dialog._list.item(0).checkState() == Qt.CheckState.Checked
    dialog.update_triggers(None)
    assert "F19" not in dialog._active.text()
    assert visited == ["micro"]
    assert not saved


def test_cancel_after_switching_does_not_save(editor):
    dialog, saved, _ = editor
    dialog._tabs.setCurrentIndex(device_cycle.CHANNELS.index("game"))
    dialog._clear()
    dialog._tabs.setCurrentIndex(device_cycle.CHANNELS.index("media"))
    assert dialog._command.text() == "asm-cli cycle media"
    dialog.reject()
    assert not saved


def test_refresh_during_audio_outage_keeps_the_saved_list(editor, monkeypatch):
    def offline(_channel):
        raise RemoteError("No audio service")

    dialog, saved, _ = editor
    monkeypatch.setattr(device_cycle, "device_options", offline)
    dialog._tabs.setCurrentIndex(device_cycle.CHANNELS.index("game"))
    assert dialog._error.text()
    dialog.accept()
    assert saved == [{"game": {"devices": ["", "hdmi"], "key": "Ctrl+F8"}}]


def test_save_failure_keeps_the_editor_open(editor, monkeypatch):
    def denied(_cfg):
        raise OSError("read-only")

    dialog, _, _ = editor
    monkeypatch.setattr(device_shortcuts, "save_shortcuts", denied)
    dialog.accept()
    assert dialog._error.text()
    assert dialog.result() != QDialog.DialogCode.Accepted


def test_clips_shortcut_conflict_is_explained(editor):
    dialog, saved, _ = editor
    dialog._clip_trigger = "ALT+f"
    dialog._tabs.setCurrentIndex(1)
    dialog._key.setKeySequence(QKeySequence("Alt+F"))
    dialog.accept()
    assert not saved
    assert "Alt+F" in dialog._error.text()


def test_clips_enabled_later_does_not_block_a_reassigned_shortcut(editor, monkeypatch):
    config = {"game": {"devices": ["", "usb"], "key": "Alt+F"}}
    monkeypatch.setattr(device_shortcuts, "load_shortcuts", lambda: config)
    dialog = DeviceShortcutsDialog(triggers={"game": "F18"}, clip_trigger="ALT+f")
    dialog._tabs.setCurrentIndex(device_cycle.CHANNELS.index("game"))
    dialog._list.setCurrentRow(1)
    dialog._move(-1)
    dialog._tabs.setCurrentIndex(0)
    dialog.accept()
    _, saved, _ = editor
    assert saved == [{"game": {"devices": ["usb", ""], "key": "Alt+F"}}]
    dialog.deleteLater()


def test_profile_rename_keeps_order_and_a_different_offline_connector(editor, monkeypatch):
    dialog, saved, _ = editor
    old = "alsa_output.card.hdmi-surround71"
    hdmi = "alsa_output.card.hdmi-stereo"
    offline = old + "-extra1"
    dialog._draft["game"]["devices"] = [old, offline, "", hdmi]
    monkeypatch.setattr(device_cycle, "device_options", lambda ch: [("", "Arctis"), (hdmi, "TV")])
    dialog._tabs.setCurrentIndex(device_cycle.CHANNELS.index("game"))
    assert dialog._list.count() == 3
    assert dialog._list.item(0).text() == "TV"
    assert dialog._list.item(0).checkState() == Qt.CheckState.Checked
    assert offline in dialog._list.item(1).text()
    dialog.accept()
    assert saved[0]["game"]["devices"] == [hdmi, offline, ""]


def test_two_profiles_of_one_device_are_not_a_pair_even_on_an_unvisited_tab(editor, monkeypatch):
    dialog, saved, _ = editor
    hdmi = "alsa_output.card.hdmi-stereo"
    dialog._draft["game"]["devices"] = [hdmi.replace("stereo", "surround71"), hdmi]
    monkeypatch.setattr(device_cycle, "device_options", lambda ch: [("", "Arctis"), (hdmi, "TV")])
    dialog.accept()
    assert not saved
    assert dialog._channel == "game"
    assert dialog._error.text()
    assert dialog._list.count() == 2
    assert dialog._list.item(0).text() == "TV"
    dialog._list.item(1).setCheckState(Qt.CheckState.Checked)
    dialog.accept()
    assert saved[0]["game"]["devices"] == [hdmi, ""]


def test_settings_opens_editor_and_cancel_leaves_disk_untouched(monkeypatch, tmp_path):
    from unittest.mock import Mock
    from PySide6.QtCore import QTimer
    from arctis_sound_manager.gui import events_section as events
    from arctis_sound_manager.gui.device_page import DevicePage
    from arctis_sound_manager.gui.shortcut_controller import ShortcutController

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(events.DbusWrapper, "request_list_options", Mock())
    monkeypatch.setattr(events.QEventsSection, "_read_autostart", staticmethod(lambda: True))
    monkeypatch.setattr(device_cycle, "device_options", lambda ch: [])
    monkeypatch.setattr(device_shortcuts, "CONFIG_FILE", tmp_path / "shortcuts.json")
    page = DevicePage()
    manager = ShortcutController(page)
    page.sig_device_shortcuts.connect(lambda: manager.edit(page))
    opened = []

    def dismiss():
        dlg = app.activeModalWidget()
        opened.append(isinstance(dlg, DeviceShortcutsDialog))
        if dlg:
            dlg.reject()

    QTimer.singleShot(0, dismiss)
    page._device_shortcuts_btn.click()
    assert opened == [True]
    assert not device_shortcuts.CONFIG_FILE.exists()
    page.deleteLater()
