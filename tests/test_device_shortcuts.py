# SPDX-License-Identifier: GPL-3.0-or-later
"""The mixer, tray and desktop command share the same saved actions."""
import sys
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
