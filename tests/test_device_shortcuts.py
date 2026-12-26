# SPDX-License-Identifier: GPL-3.0-or-later
"""The mixer, tray and desktop command share the same saved actions."""
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from arctis_sound_manager import device_shortcuts as ds
from arctis_sound_manager.gui import shortcut_controller as sc
from arctis_sound_manager.scripts import cli


@pytest.fixture(autouse=True)
def config(monkeypatch, tmp_path):
    monkeypatch.setattr(ds, "CONFIG_FILE", tmp_path / "shortcuts.json")
    return {"micro": {"devices": ["desk", "headset"], "key": "F16"},
            "game": {"devices": ["", "usb"], "key": ""}}


def test_cli_uses_saved_order_even_without_a_preferred_key(config, monkeypatch, capsys):
    ds.save_shortcuts(config)
    assert ds.load_shortcuts() == config
    cycle = Mock(return_value="Speakers")
    monkeypatch.setattr(ds, "cycle_device", cycle)
    monkeypatch.setattr(sys, "argv", ["asm-cli", "cycle", "game"])
    with pytest.raises(SystemExit) as result:
        cli.main()
    assert result.value.code == 0
    cycle.assert_called_once_with("game", ["", "usb"])
    assert "game: Speakers" in capsys.readouterr().out


@pytest.mark.parametrize("data", ["", "null", "[]", '{"game":{"devices":"bad"}}',
                                  '{"game":{"devices":["usb","usb"]}}'])
def test_unconfigured_command_never_calls_audio(data, monkeypatch, capsys):
    ds.CONFIG_FILE.write_text(data)
    cycle = Mock()
    monkeypatch.setattr(ds, "cycle_device", cycle)
    monkeypatch.setattr(sys, "argv", ["asm-cli", "cycle", "game"])
    with pytest.raises(SystemExit) as result:
        cli.main()
    assert result.value.code == 2
    assert "Device shortcuts" in capsys.readouterr().err
    cycle.assert_not_called()


def test_bad_entry_does_not_replace_saved_shortcuts(config):
    ds.save_shortcuts(config)
    for entry in ({"devices": ["a", "b"], "key": "F16"},
                  {"devices": ["a", "a"]}, {"devices": [None]}, {"devices": ["a"]}):
        with pytest.raises(ValueError):
            ds.save_shortcuts({**config, "game": entry})
        assert ds.load_shortcuts() == config


@pytest.mark.parametrize(("key", "trigger"), [
    ("F16", "F16"), ("Launch (7)", "XF86Launch7"), ("Ctrl+Shift+M", "CTRL+SHIFT+m"),
    ("Meta+F8", "LOGO+F8"), ("Alt+Space", "ALT+space"), ("Ctrl+3", "CTRL+3"),
    ("Tools", "XF86Tools"), ("Microphone Mute", "XF86AudioMicMute"),
    ("Touchpad Toggle", "XF86TouchpadToggle"), ("Touchpad On", "XF86TouchpadOn"),
    ("Ctrl+Touchpad Off", "CTRL+XF86TouchpadOff"),
    ("F1, F2", ""), ("D", ""), ("Shift+A", ""), ("not a shortcut", ""),
])
def test_preferred_trigger(key, trigger):
    assert ds.portal_trigger(key) == trigger


@pytest.fixture
def controller(monkeypatch):
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    portal = Mock()
    monkeypatch.setattr(sc, "GlobalShortcuts", portal)
    manager = sc.ShortcutController(app)
    yield manager, portal
    manager.close()
    manager.deleteLater()


def test_tray_registers_only_requested_keys_and_uses_granted_names(controller, config, monkeypatch):
    manager, portal = controller
    manager.reload()
    portal.assert_not_called()
    ds.save_shortcuts(config)
    portal.return_value.current_trigger.return_value = "F18"
    cycle = Mock(return_value="Desk")
    monkeypatch.setattr(sc, "cycle_configured", cycle)
    pool = Mock()
    monkeypatch.setattr(sc.QThreadPool, "globalInstance", lambda: pool)
    manager.reload()
    assert manager.triggers() == {"micro": "F18"}
    actions = portal.call_args.args[0]
    assert set(actions) == {"cycle-micro"}
    activate = actions["cycle-micro"][2]
    changed = []
    manager.switched.connect(changed.append)
    activate()
    activate()
    pool.start.assert_called_once()
    pool.start.call_args.args[0]()
    cycle.assert_called_once_with("micro")
    assert changed == ["micro"]
    config["micro"]["devices"].reverse()
    ds.save_shortcuts(config)
    manager.reload(retry=True)
    portal.assert_called_once()
    ds.save_shortcuts({})
    manager.reload()
    portal.return_value.close.assert_called_once()
    assert manager.triggers() is None


def test_cancel_add_keeps_clips_and_explicit_save_can_retry(controller, config):
    manager, portal = controller
    clips, cancelled, combined = Mock(), Mock(), Mock()
    cancelled.bind.return_value = False
    portal.side_effect = [clips, cancelled, combined]
    clip = Mock()
    manager.set_clip(clip)
    manager.reload()
    ds.save_shortcuts(config)
    manager.reload()
    clips.close.assert_not_called()
    manager.reload(retry=True)
    clips.close.assert_called_once()
    actions = portal.call_args.args[0]
    assert set(actions) == {"save-clip", "cycle-micro"}
    actions["save-clip"][2]()
    clip.assert_called_once()
    manager.set_clip(None)
    actions["save-clip"][2]()
    clip.assert_called_once()


@pytest.mark.parametrize("replacement", ["F17", ""])
def test_cancel_rebind_keeps_only_unchanged_actions(controller, config, monkeypatch, replacement):
    manager, portal = controller
    active, cancelled = Mock(), Mock()
    active.current_trigger.side_effect = {"save-clip": "Alt+F", "cycle-micro": "F16",
                                          "cycle-game": "F18"}.get
    portal.side_effect = [active, cancelled]
    saved, cycled = [], []
    monkeypatch.setattr(manager, "_cycle", cycled.append)
    manager.set_clip(lambda: saved.append("clip"))
    config["game"]["key"] = "F18"
    ds.save_shortcuts(config)
    manager.reload()
    actions = portal.call_args.args[0]

    def decline():
        # A portal prompt runs a nested event loop. Stale activations can
        # arrive while it is open, as well as after the user dismisses it.
        actions["cycle-micro"][2]()
        actions["save-clip"][2]()
        return False

    cancelled.bind.side_effect = decline
    config["micro"]["key"] = replacement
    ds.save_shortcuts(config)
    manager.reload(retry=True)
    manager.reload()
    assert manager.triggers() == {"game": "F18"}
    assert manager.current_trigger() == "Alt+F"
    assert manager.current_trigger("cycle-micro") is None
    actions["cycle-micro"][2]()
    actions["cycle-game"][2]()
    actions["save-clip"][2]()
    assert saved == ["clip", "clip"]
    assert cycled == ["game"]

    # Even when the edit only removed one action, explicit Save must retry
    # so the desktop can release the obsolete binding.
    replacement_session = Mock()
    replacement_session.current_trigger.side_effect = {"cycle-game": "F19"}.get
    portal.side_effect = [replacement_session]
    manager.reload(retry=True)
    assert manager.triggers() == {"game": "F19"}
    actions["cycle-game"][2]()
    portal.call_args.args[0]["cycle-game"][2]()
    assert cycled == ["game", "game"]


def test_cancel_add_clips_does_not_show_game_as_a_registered_clip_key(controller, config):
    from PySide6.QtWidgets import QLabel, QPushButton
    from arctis_sound_manager.gui.clips_page import ClipsPage

    manager, portal = controller
    active, cancelled = Mock(), Mock()
    active.current_trigger.side_effect = {"cycle-game": "Alt+F"}.get
    cancelled.bind.return_value = False
    portal.side_effect = [active, cancelled]
    config["game"]["key"] = "Alt+F"
    ds.save_shortcuts({"game": config["game"]})
    manager.reload()
    manager.set_clip(Mock())
    manager.reload()
    assert manager.triggers() == {"game": "Alt+F"}
    page = SimpleNamespace(_shortcut=manager, _shortcut_btn=QPushButton(), _shortcut_lbl=QLabel())
    ClipsPage._update_shortcut_label(page)
    assert not page._shortcut_btn.isEnabled()
    assert page._shortcut_lbl.text() != sc.I18n.translate("ui", "clips_shortcut_pending")


def test_repeated_edit_reuses_the_open_dialog(controller, monkeypatch):
    from arctis_sound_manager import device_cycle
    from arctis_sound_manager.gui.device_shortcuts_dialog import DeviceShortcutsDialog

    manager, _ = controller
    opened = []

    def edit_again(dialog):
        opened.append(dialog)
        if len(opened) == 1:
            manager.edit(None)
        return dialog.DialogCode.Rejected

    monkeypatch.setattr(device_cycle, "device_options", lambda channel: [])
    monkeypatch.setattr(DeviceShortcutsDialog, "exec", edit_again)
    manager.edit(None)
    assert len(opened) == 1
    manager.edit(None)
    assert len(opened) == 2
    assert opened[1] is not opened[0]


def test_clip_reassigned_by_desktop_frees_the_default_key(controller, config):
    manager, portal = controller
    active, combined = Mock(), Mock()
    active.current_trigger.return_value = "Shift+F18"
    portal.side_effect = [active, combined]
    manager.set_clip(Mock())
    manager.reload()
    assert manager._clip_trigger() == "SHIFT+F18"
    config["game"]["key"] = "Alt+F"
    ds.save_shortcuts({"game": config["game"]})
    manager.reload()
    actions = portal.call_args.args[0]
    assert actions["save-clip"][1] == "SHIFT+F18"
    assert actions["cycle-game"][1] == "ALT+f"
