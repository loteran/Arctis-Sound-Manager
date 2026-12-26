# SPDX-License-Identifier: GPL-3.0-or-later
"""Native shortcuts, without a desktop session, config file or hyprctl."""
import json
from unittest.mock import Mock

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence
from PySide6.QtNetwork import QLocalSocket
from PySide6.QtWidgets import QApplication

from arctis_sound_manager import device_cycle, device_shortcuts as cfg
from arctis_sound_manager.gui import hyprland_shortcuts as hypr
from arctis_sound_manager.gui import shortcut_controller as sc
from arctis_sound_manager.gui.device_shortcuts_dialog import DeviceShortcutsDialog


def entry(key, direct=True):
    data = {"devices": ["desk", "headset"], "key": key}
    if direct:
        data["hyprland"] = True
    return data


def binding(key="", code=0, mods=0, **extra):
    return {"key": key, "keycode": code, "modmask": mods, **extra}


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(cfg, "CONFIG_FILE", tmp_path / "shortcuts.json")
    monkeypatch.setattr(hypr, "_ctl", Mock(return_value="ok"))
    manager = hypr.HyprlandShortcuts(str(tmp_path / "socket"), app)
    sock = Mock()
    sock.state.return_value = QLocalSocket.LocalSocketState.ConnectedState
    manager._socket = sock
    yield manager
    manager.close()
    manager.deleteLater()


@pytest.mark.parametrize("preferred,existing", [
    ("F16", binding(code=194)), ("F16", binding("XF86Launch7")),
    ("Launch (7)", binding("F16")), ("F20", binding("XF86AudioMicMute")),
    ("Ctrl+F8", binding("F8", mods=4)), ("Ctrl+F8", binding(code=74, mods=4)),
    ("Ctrl+Space", binding(code=65, mods=4)),
    ("Ctrl+PgUp", binding("Page_Up", mods=4)),
    ("Alt+PgDown", binding("Page_Down", mods=8)),
    ("F11", binding("L1")), ("Ctrl+G", binding("U0067", mods=4)),
    ("Launch (7)", binding("XF86_Launch7")), ("F16", binding("XF86_Launch7")),
    ("Microphone Mute", binding("XF86_AudioMicMute")),
    ("Ctrl+G", binding(code=42, mods=4)), ("Ctrl+Right", binding(code=114, mods=4)),
    ("Touchpad Toggle", binding(code=199)), ("Microphone Mute", binding("F20")),
    ("Microphone Mute", binding(code=256)), ("Tools", binding(code=179)),
    ("Meta+K", binding("k", mods=64)), ("Alt+F", binding("F", mods=8)),
])
def test_existing_desktop_binding_is_never_replaced(preferred, existing):
    assert list(hypr._conflicts({"micro": preferred}, [existing])) == ["micro"]


def test_separate_modifiers_but_same_function_key_alias():
    assert not list(hypr._conflicts({"game": "Ctrl+F16"}, [binding(code=194, ignore_mods=False)]))
    assert list(hypr._conflicts({"micro": "F16", "game": "Launch (7)"}, [])) == ["game"]


def test_only_validated_chords_and_known_actions_enter_lua(desktop):
    hypr._replace({"micro": "F16", "game": "Ctrl+Shift+G"})
    command, code = hypr._ctl.call_args.args
    assert command == "eval"
    assert 'hl.bind("code:194"' in code and 'hl.dsp.event("asm-cycle-micro")' in code
    assert '"CTRL + SHIFT + g"' in code
    assert ":remove()" in code and "hl.unbind" not in code and "exec" not in code
    for invalid in [{"other": "F18"}, {"game": 'F8"); bogus()'}]:
        with pytest.raises(ValueError):
            hypr._replace(invalid)
    hypr._ctl.assert_called_once()


def test_broken_bind_listing_and_unsupported_lua_fail_closed(desktop):
    hypr._ctl.return_value = "{"
    assert desktop.check({"game": entry("F16")})[0] == "game"
    hypr._ctl.side_effect = ["[]", "unknown command"]
    assert desktop.check({"game": entry("F16")})[0] == "game"


def test_reloading_a_desktop_with_a_new_conflict_preserves_other_keys(desktop, monkeypatch):
    game = binding("F8", mods=4, description=hypr._PREFIX + "game", dispatcher="HL.Dispatcher(event)")
    mic = binding(code=194, description=hypr._PREFIX + "micro", dispatcher="HL.Dispatcher(event)")
    rows = Mock(side_effect=[[], [mic, game], [binding(code=194)], [game, binding(code=194)]])
    monkeypatch.setattr(hypr, "_binds", rows)
    messages, fired = [], []
    desktop.notify.connect(messages.append)
    desktop.activated.connect(fired.append)
    keys = {"micro": "F16", "game": "Ctrl+F8"}
    desktop.apply(keys)
    assert desktop.active == keys
    desktop.apply(keys)
    assert rows.call_count == 2
    desktop._restore()
    assert desktop.active == {"game": "Ctrl+F8"}
    assert "F16" in messages[0]
    desktop._socket.canReadLine.side_effect = [True, True, True, True, False]
    desktop._socket.readLine.side_effect = [
        b"custom>>asm-cycle-micro\n", b"custom>>asm-cycle-game\n",
        b"custom>>unrelated-event\n", b"configreloaded>>\n"]
    desktop._events()
    assert fired == ["game"] and desktop._retry.isActive()
    desktop.close()
    assert not desktop._retry.isActive() and not desktop.active
    assert "hl.bind(" not in hypr._ctl.call_args.args[1]


def test_opt_in_excludes_the_channel_from_the_portal(desktop, monkeypatch):
    monkeypatch.setattr(sc, "socket_path", lambda: "/unused")
    monkeypatch.setattr(sc, "HyprlandShortcuts", lambda *_: desktop)
    portal = Mock()
    monkeypatch.setattr(sc, "GlobalShortcuts", portal)
    desktop.apply = Mock()
    cfg.save_shortcuts({"game": entry("Ctrl+F8", False), "micro": entry("F16")})
    controller = sc.ShortcutController(QApplication.instance())
    try:
        controller.reload()
        desktop.apply.assert_called_once_with({"micro": "F16"}, force=False)
        assert set(portal.call_args.args[0]) == {"cycle-game"}
    finally:
        controller.close()


def test_conflict_keeps_editor_open_and_cancel_does_not_write(desktop, monkeypatch):
    monkeypatch.setattr(hypr, "_binds", lambda: [binding(code=194)])
    monkeypatch.setattr(device_cycle, "device_options", lambda ch: [("desk", "Desk"), ("headset", "Mic")])
    dlg = DeviceShortcutsDialog(check_hyprland=desktop.check)
    assert not dlg._direct.isChecked()
    dlg._direct.setChecked(True)
    for i in (0, 1):
        dlg._list.item(i).setCheckState(Qt.CheckState.Checked)
    dlg._key.setKeySequence(QKeySequence("F16"))
    dlg._tabs.setCurrentIndex(1)
    assert not dlg._direct.isChecked()
    dlg.accept()
    assert dlg._tabs.currentIndex() == 0 and dlg._direct.isChecked()
    assert "F16" in dlg._error.text()
    dlg.reject()
    assert not cfg.CONFIG_FILE.exists()


def test_checkbox_is_optional_per_channel_and_can_be_cleared(desktop, monkeypatch):
    monkeypatch.setattr(hypr, "_binds", lambda: [])
    monkeypatch.setattr(device_cycle, "device_options", lambda ch: [("desk", "Desk"), ("headset", "Mic")])
    cfg.save_shortcuts({"micro": entry("F16"), "chat": entry("F8", False)})
    dlg = DeviceShortcutsDialog(check_hyprland=desktop.check)
    assert dlg._direct.isChecked()
    dlg._clear()
    dlg.accept()
    assert cfg.load_shortcuts() == {"chat": entry("F8", False)}


@pytest.mark.parametrize("mods", [0, 8])
@pytest.mark.parametrize("field", ["ignoreMods", "ignore_mods"])
def test_unknown_ignore_mods_can_hide_a_conflict_even_with_modifiers(desktop, mods, field):
    hypr._ctl.return_value = json.dumps([binding("F8", mods=mods)])
    expected = ("game", hypr._busy("Ctrl+F8"))
    assert desktop.check({"game": entry("Ctrl+F8")}) == expected
    hypr._ctl.return_value = json.dumps([binding("F8", mods=mods, **{field: True})])
    assert desktop.check({"game": entry("Ctrl+F8")}) == expected
    hypr._ctl.side_effect = [json.dumps([binding("F8", mods=mods, **{field: False})]), "ok"]
    assert desktop.check({"game": entry("Ctrl+F8")}) is None


def test_numeric_binding_uses_the_desktop_keymap(desktop):
    def query(*args):
        if args == ("-j", "binds"):
            return json.dumps([binding(code=29, mods=4)])
        if args == ("-j", "devices"):
            return json.dumps({"keyboards": [{"layout": "de"}]})
        assert args[0] == "eval"
        return "ok"

    hypr._ctl.side_effect = query
    assert desktop.check({"game": entry("Ctrl+Z")})[0] == "game"
    assert desktop.check({"game": entry("Ctrl+Y")}) is None


def test_verification_failure_releases_then_restores_the_binding(desktop, monkeypatch):
    mic = binding(code=194, description=hypr._PREFIX + "micro", dispatcher="HL.Dispatcher(event)")
    rows = Mock(side_effect=[[], RuntimeError("interrupted read"), [], [mic]])
    monkeypatch.setattr(hypr, "_binds", rows)
    desktop.apply({"micro": "F16"})
    assert not desktop.active
    assert "hl.bind(" not in hypr._ctl.call_args.args[1]
    assert desktop._retry.isActive()
    desktop._restore()
    assert desktop.active == {"micro": "F16"}
    assert not desktop._retry.isActive()


def test_connection_error_retries_are_limited_and_a_new_save_can_recover(desktop, monkeypatch):
    desktop._socket.state.return_value = QLocalSocket.LocalSocketState.UnconnectedState
    desktop._socket.waitForConnected.return_value = False
    desktop.apply({"micro": "F16"})
    assert desktop._retry.isActive()
    for _ in range(10):
        if not desktop._retry.isActive():
            break
        desktop._restore()
    assert not desktop._retry.isActive()
    desktop._socket.waitForConnected.return_value = True
    mic = binding(code=194, description=hypr._PREFIX + "micro", dispatcher="HL.Dispatcher(event)")
    monkeypatch.setattr(hypr, "_binds", Mock(side_effect=[[], [mic]]))
    desktop.apply({"micro": "F16"})
    assert desktop.active == {"micro": "F16"}


def test_only_the_owner_can_remove_live_bindings(desktop, monkeypatch):
    mic = binding(code=194, description=hypr._PREFIX + "micro", dispatcher="HL.Dispatcher(event)")
    monkeypatch.setattr(hypr, "_binds", lambda: [mic])
    installed = {}

    def replace(keys):
        installed.clear()
        installed.update(keys)

    monkeypatch.setattr(hypr, "_replace", replace)
    desktop.apply({"micro": "F16"})
    assert installed == {"micro": "F16"}
    another = hypr.HyprlandShortcuts(desktop.path, QApplication.instance())
    another._socket = desktop._socket
    another.apply({})
    another.apply({"game": "F17"})
    another.close()
    assert installed == {"micro": "F16"}
    desktop.close()
    assert not installed


@pytest.mark.parametrize("failures,needs_restart", [(1, False), (2, True)])
def test_failed_cleanup_can_be_recovered_on_empty_startup(desktop, monkeypatch, failures,
                                                          needs_restart):
    mic = binding(code=194, description=hypr._PREFIX + "micro", dispatcher="HL.Dispatcher(event)")
    monkeypatch.setattr(hypr, "_binds", lambda: [mic])
    installed = {}

    def replace(keys):
        nonlocal failures
        if not keys and failures:
            failures -= 1
            raise RuntimeError("interrupted cleanup")
        installed.clear()
        installed.update(keys)

    monkeypatch.setattr(hypr, "_replace", replace)
    desktop.apply({"micro": "F16"})
    assert installed
    desktop.apply({})
    assert bool(installed) == needs_restart
    restarted = hypr.HyprlandShortcuts(desktop.path, QApplication.instance())
    restarted.apply({})
    assert not installed
    check = Mock()
    monkeypatch.setattr(hypr, "_replace", check)
    restarted.apply({})
    check.assert_not_called()
    restarted.close()


@pytest.mark.parametrize("keyboards", [None, [], ["bad"], [{"layout": 1}]])
def test_unreadable_keyboard_details_do_not_approve_a_numeric_collision(desktop, keyboards):
    hypr._ctl.side_effect = [
        json.dumps([binding(code=42, mods=4)]), json.dumps({"keyboards": keyboards})]
    assert desktop.check({"game": entry("Ctrl+G")})[0] == "game"
