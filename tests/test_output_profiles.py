"""A profile per output device, applied by asm-router when the output changes."""
import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from arctis_sound_manager import output_profiles as op

HDMI = ("alsa_output.hdmi", "TV")
HEADSET = ("alsa_output.usb-SteelSeries", "Arctis Nova Pro Wireless")


@pytest.fixture
def files(tmp_path, monkeypatch):
    monkeypatch.setattr(op, "CONFIG_FILE", tmp_path / "output_profiles.json")
    monkeypatch.setattr(op, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(op, "CFG", tmp_path)
    return tmp_path


class Harness:
    def __init__(self, active=None, profiles=("Speakers", "Headset", "Default")):
        self.out = None
        self.applied = []
        self.active = active
        self.runner = op.OutputProfileRunner(
            output=lambda: self.out, apply=self._apply, active_profile=lambda: self.active,
            profile_names=lambda: list(profiles))

    def _apply(self, name):
        self.applied.append(name)
        self.active = name
        return True

    def settle(self, out, t0=0.0):
        self.out = out
        self.runner.tick(now=t0)
        self.runner.tick(now=t0 + op.SETTLE_SECONDS + 0.1)


def configure(**kw):
    cfg = op.load_config()
    cfg.update(kw)
    op.save_config(cfg)


def test_off_by_default(files):
    assert op.load_config()["enabled"] is False
    op.set_output_profile(HDMI[0], HDMI[1], "Speakers")
    h = Harness()
    h.settle(HDMI)
    assert h.applied == []


def test_applies_the_profile_of_the_new_output_once_settled(files):
    configure(enabled=True)
    op.set_output_profile(HDMI[0], HDMI[1], "Speakers")
    op.set_output_profile(HEADSET[0], HEADSET[1], "Headset")
    h = Harness()
    h.out = HDMI
    h.runner.tick(now=0)
    h.runner.tick(now=1)                       # not settled yet
    assert h.applied == []
    h.runner.tick(now=op.SETTLE_SECONDS + 0.1)
    assert h.applied == ["Speakers"]
    assert op.read_state()["event"]["profile"] == "Speakers"
    h.settle(HEADSET, t0=10)
    assert h.applied == ["Speakers", "Headset"]


def test_a_flap_shorter_than_the_settle_time_does_nothing(files):
    configure(enabled=True)
    op.set_output_profile(HDMI[0], HDMI[1], "Speakers")
    op.set_output_profile(HEADSET[0], HEADSET[1], "Headset")
    h = Harness(active="Headset")
    h.settle(HEADSET)
    h.out = HDMI
    h.runner.tick(now=10)
    h.out = HEADSET                              # headset back within a second
    h.runner.tick(now=11)
    h.runner.tick(now=11 + op.SETTLE_SECONDS + 0.1)
    assert h.applied == []


def test_manual_choice_stays_until_the_output_changes(files):
    configure(enabled=True)
    op.set_output_profile(HDMI[0], HDMI[1], "Speakers")
    h = Harness()
    h.settle(HDMI)
    h.active = "Headset"                         # picked by hand
    for t in range(20, 40, 2):
        h.runner.tick(now=t)
    assert h.applied == ["Speakers"]


def test_fallback_for_unknown_outputs_and_none_without_it(files):
    configure(enabled=True)
    h = Harness()
    h.settle(HDMI)
    assert h.applied == []
    op.set_fallback("Default")
    h.settle(HEADSET, t0=10)
    assert h.applied == ["Default"]


def test_a_restart_on_the_same_output_applies_nothing(files):
    configure(enabled=True)
    op.set_output_profile(HDMI[0], HDMI[1], "Speakers")
    Harness().settle(HDMI)
    h2 = Harness(active="Headset")                # new process, user's choice active
    h2.settle(HDMI)
    assert h2.applied == []


def test_deleted_profile_is_not_applied(files):
    configure(enabled=True)
    op.set_output_profile(HDMI[0], HDMI[1], "Gone")
    h = Harness()
    h.settle(HDMI)
    assert h.applied == []


def sink(name, desc, vendor=""):
    return SimpleNamespace(name=name, description=desc, proplist={"device.vendor.id": vendor})


def fake_pulse(default, sinks):
    return SimpleNamespace(server_info=lambda: SimpleNamespace(default_sink_name=default),
                           sink_list=lambda: sinks)


def test_active_output_physical_default(files):
    sinks = [sink("Arctis_Game", "Game"), sink(*HDMI), sink(HEADSET[0], HEADSET[1], "0x1038")]
    assert op.active_output(fake_pulse(HDMI[0], sinks)) == HDMI


def test_active_output_follows_the_game_channel(files):
    sinks = [sink("Arctis_Game", "Game"), sink(*HDMI), sink(HEADSET[0], HEADSET[1], "0x1038")]
    assert op.active_output(fake_pulse("Arctis_Game", sinks)) == HEADSET
    (files / "channel_output_devices.json").write_text(json.dumps({"game": HDMI[0]}))
    assert op.active_output(fake_pulse("Arctis_Game", sinks)) == HDMI


def test_config_tolerates_garbage(files):
    op.CONFIG_FILE.write_text("{nope")
    assert op.load_config()["enabled"] is False
    op.CONFIG_FILE.write_text(json.dumps({"enabled": True, "outputs": {"x": "bad"}, "fallback": 3}))
    cfg = op.load_config()
    assert cfg["outputs"] == {} and cfg["fallback"] is None


def test_automatic_subset_leaves_routing_dac_and_cards_alone():
    from arctis_sound_manager.profile_manager import Profile
    from arctis_sound_manager.remote_control import automatic_subset
    p = Profile(name="Speakers", presets={"game": "A", "chat": "B"},
                macros={"game": {}, "chat": {}}, spatial_audio={}, volumes={"game": 50},
                dac={"oled_brightness": 3}, output_devices={"game": "hdmi"},
                channels={"aux": True})
    sub = automatic_subset(p, include_volumes=True, game_running=False)
    assert sub.output_devices == {} and sub.dac == {} and sub.channels == {}
    assert sub.volumes == {"game": 50} and sub.presets == {"game": "A", "chat": "B"}
    sub = automatic_subset(p, include_volumes=False, game_running=True)
    assert sub.volumes == {} and "game" not in sub.presets and "game" not in sub.macros
    assert p.output_devices == {"game": "hdmi"}           # the saved profile is untouched


def test_apply_with_cli_runs_asm_cli_profile_auto(monkeypatch):
    seen = {}
    monkeypatch.setattr(op.subprocess, "run", lambda cmd, **kw: seen.setdefault("cmd", cmd)
                        and subprocess.CompletedProcess(cmd, 0, "", ""))
    assert op.apply_with_cli("Speakers") is True
    assert seen["cmd"] == [sys.executable, "-m", "arctis_sound_manager.scripts.cli",
                           "profile", "Speakers", "--auto"]


def test_module_does_not_import_qt():
    code = ("import sys; import arctis_sound_manager.output_profiles; "
            "sys.exit(1 if any(m.startswith('PySide6') for m in sys.modules) else 0)")
    assert subprocess.run([sys.executable, "-c", code]).returncode == 0


def test_router_starts_the_runner(monkeypatch):
    from arctis_sound_manager.scripts import video_router as vr
    started = []
    monkeypatch.setattr("arctis_sound_manager.output_profiles.start_thread",
                        lambda: started.append(True))
    vr._start_output_profile_runner()
    assert started == [True]
