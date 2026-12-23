"""The automatic game preset runs without a window (asm-router), so it also
works in the Steam Deck's Game Mode where there is no tray (#325)."""
import json
import subprocess
import sys

import pytest

from arctis_sound_manager import game_preset_runner as gpr
from arctis_sound_manager import game_presets as gp

RL = gp.DetectedGame("steam:252950", "Rocket League", 1234)


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setattr(gp, "CONFIG_FILE", tmp_path / "game_presets.json")
    gp.set_enabled(True)
    return tmp_path


class Harness:
    def __init__(self, tmp_path, presets=("Rocket League", "Flat"), current="Flat",
                 mode="sonar", apply_ok=True):
        self.game = None
        self.current = current
        self.applied: list[str] = []
        self.apply_ok = apply_ok
        self.mode = mode

        def apply(name):
            self.applied.append(name)
            if self.apply_ok:
                self.current = name
            return self.apply_ok

        self.runner = gpr.GamePresetRunner(
            detect=lambda: self.game, apply=apply, list_presets=lambda: list(presets),
            current_preset=lambda: self.current, eq_mode=lambda: self.mode,
            lock_file=tmp_path / "lock", state_file=tmp_path / "state.json")
        self.state_file = tmp_path / "state.json"

    def state(self):
        return gpr.read_state(self.state_file)


def test_applies_the_game_preset_and_tells_the_tray(cfg):
    h = Harness(cfg)
    h.game = RL
    h.runner.tick(now=0)
    assert h.applied == ["Rocket League"]
    st = h.state()
    assert st["game"] == {"key": RL.key, "title": "Rocket League"}
    assert st["event"]["kind"] == "applied" and st["event"]["preset"] == "Rocket League"
    h.runner.tick(now=5)
    assert h.applied == ["Rocket League"]          # once, not every tick


def test_disabled_does_nothing(cfg):
    gp.set_enabled(False)
    h = Harness(cfg)
    h.game = RL
    h.runner.tick(now=0)
    assert h.applied == [] and not h.state_file.exists()


def test_custom_eq_mode_does_nothing(cfg):
    h = Harness(cfg, mode="custom")
    h.game = RL
    h.runner.tick(now=0)
    assert h.applied == []


def test_manual_change_during_the_game_is_remembered(cfg):
    h = Harness(cfg)
    h.game = RL
    h.runner.tick(now=0)
    h.current = "Flat"                               # the user picks another one
    h.runner.tick(now=5)
    assert gp.get_association(RL.key) == (True, "Flat")
    assert h.state()["event"]["kind"] == "remembered"
    h.runner.tick(now=10)
    assert h.applied == ["Rocket League"]           # remembering applies nothing


def test_choice_from_the_tray_menu_is_applied_on_next_tick(cfg):
    h = Harness(cfg, presets=("Rocket League", "Flat", "Shooter"))
    h.game = RL
    h.runner.tick(now=0)
    gp.set_association(RL.key, RL.title, "Shooter")  # what the tray menu writes
    h.runner.tick(now=5)
    assert h.applied == ["Rocket League", "Shooter"]


def test_failed_apply_is_not_remembered(cfg):
    h = Harness(cfg, apply_ok=False)
    h.game = RL
    h.runner.tick(now=0)
    h.runner.tick(now=5)
    assert gp.get_association(RL.key) == (False, None)
    assert h.state()["event"] is None


def test_game_closing_clears_the_state(cfg):
    h = Harness(cfg)
    h.game = RL
    h.runner.tick(now=0)
    h.game = None
    h.runner.tick(now=5)
    assert h.state()["game"] is None


def test_only_one_process_acts(cfg):
    a, b = Harness(cfg), Harness(cfg)
    b.runner._lock_file = a.runner._lock_file
    a.game = b.game = RL
    a.runner.tick(now=0)
    b.runner.tick(now=0)
    assert a.applied == ["Rocket League"] and b.applied == []
    a.runner.close()                                  # the acting one exits
    b.runner.tick(now=5)
    assert b.applied == ["Rocket League"]


def test_apply_with_cli_runs_asm_cli_preset(monkeypatch):
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(gpr.subprocess, "run", fake_run)
    assert gpr.apply_with_cli("Rocket League") is True
    assert seen["cmd"] == [sys.executable, "-m", "arctis_sound_manager.scripts.cli",
                           "preset", "game", "Rocket League"]


def test_apply_with_cli_failure(monkeypatch):
    monkeypatch.setattr(gpr.subprocess, "run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 2, "", "no preset"))
    assert gpr.apply_with_cli("Nope") is False


def test_read_state_tolerates_garbage(tmp_path):
    f = tmp_path / "s.json"
    f.write_text("{not json")
    assert gpr.read_state(f) == {"game": None, "event": None}
    f.write_text(json.dumps(["x"]))
    assert gpr.read_state(f) == {"game": None, "event": None}


def test_runner_module_does_not_import_qt():
    code = ("import sys; import arctis_sound_manager.game_preset_runner; "
            "sys.exit(1 if any(m.startswith('PySide6') for m in sys.modules) else 0)")
    assert subprocess.run([sys.executable, "-c", code]).returncode == 0


def test_router_starts_the_runner(monkeypatch):
    from arctis_sound_manager.scripts import video_router as vr
    started = []
    monkeypatch.setattr("arctis_sound_manager.game_preset_runner.start_thread",
                        lambda: started.append(True))
    vr._start_game_preset_runner()
    assert started == [True]


def test_tray_view_shows_the_game_and_only_new_events(tmp_path, monkeypatch, cfg):
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from arctis_sound_manager.gui.game_preset_watcher import GamePresetWatcher

    state = tmp_path / "state.json"
    monkeypatch.setattr(gpr, "STATE_FILE", state)
    state.write_text(json.dumps({"game": None, "event": {"seq": 3, "kind": "applied", "preset": "Old"}}))

    w = GamePresetWatcher(start_fallback_runner=False)
    got = []
    w.notify.connect(got.append)
    w._poll()
    assert got == [] and w.current_game is None       # done before the tray: not news

    state.write_text(json.dumps({"game": {"key": RL.key, "title": RL.title},
                                 "event": {"seq": 4, "kind": "applied", "preset": "Rocket League"}}))
    w._poll()
    assert w.current_game.key == RL.key and w.current_game.title == "Rocket League"
    assert len(got) == 1 and "Rocket League" in got[0]
    w._poll()
    assert len(got) == 1
