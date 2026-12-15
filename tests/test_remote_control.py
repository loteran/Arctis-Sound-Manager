"""asm-cli preset / route / repair (remote_control): what the Decky plugin and
shortcuts drive ASM with, without its window."""
from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from arctis_sound_manager import remote_control as rc  # noqa: E402


# ── presets ──────────────────────────────────────────────────────────────────

def test_apply_preset_rejects_unknown_channel():
    with pytest.raises(rc.RemoteError, match="unknown channel"):
        rc.apply_preset("bass", "Flat")


def test_apply_preset_needs_sonar_mode():
    with patch.object(rc, "_eq_mode", return_value="custom"):
        with pytest.raises(rc.RemoteError, match="Sonar mode"):
            rc.apply_preset("game", "Flat")


def test_apply_preset_rejects_unknown_preset():
    with patch.object(rc, "_eq_mode", return_value="sonar"), \
         patch("arctis_sound_manager.gui.sonar_page._list_presets", return_value={}):
        with pytest.raises(rc.RemoteError, match="no preset named"):
            rc.apply_preset("game", "Nope")


def _fake_worker(ok: bool):
    class W:
        def __init__(self, *a, **k):
            self.done = MagicMock()
            self._cb = None
            self.done.connect.side_effect = lambda cb, *_: setattr(self, "_cb", cb)

        def run(self):
            self._cb(ok)
    return W


@pytest.mark.parametrize("ok", [True, False])
def test_apply_preset_runs_the_worker_synchronously(tmp_path, ok):
    sp = "arctis_sound_manager.gui.sonar_page"
    with patch.object(rc, "_eq_mode", return_value="sonar"), \
         patch(f"{sp}._list_presets", return_value={"Palworld": tmp_path / "p.json"}), \
         patch(f"{sp}._parse_preset", return_value=[]), \
         patch(f"{sp}._load_macro", return_value={}), \
         patch(f"{sp}._set_active_preset") as set_active, \
         patch(f"{sp}.apply_preset_spatial_tuning", return_value=False), \
         patch(f"{sp}._ApplyWorker", _fake_worker(ok)):
        if ok:
            rc.apply_preset("game", "Palworld")
        else:
            with pytest.raises(rc.RemoteError, match="could not be applied"):
                rc.apply_preset("game", "Palworld")
    set_active.assert_called_once_with("game", "Palworld")


def test_presets_state_lists_every_channel():
    sp = "arctis_sound_manager.gui.sonar_page"
    with patch.object(rc, "_eq_mode", return_value="sonar"), \
         patch(f"{sp}._active_preset_name", side_effect=lambda ch: f"A-{ch}"), \
         patch(f"{sp}._load_favorites", side_effect=lambda ch: ["x", ""]):
        state = rc.presets_state()
    assert state["mode"] == "sonar"
    assert list(state["channels"]) == list(rc.PRESET_CHANNELS)
    assert state["channels"]["chat"] == {"active": "A-chat", "favorites": ["x"]}


# ── routing ──────────────────────────────────────────────────────────────────

CHANNELS = {"game": "Arctis_Game", "chat": "Arctis_Chat", "media": "Arctis_Media"}


class _Pulse:
    def __init__(self, sinks, inputs):
        self.sinks, self.inputs, self.moves = sinks, inputs, []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def sink_list(self):
        return self.sinks

    def sink_input_list(self):
        return self.inputs

    def sink_input_move(self, si, target):
        self.moves.append((si, target))


def _si(index, sink, **props):
    return SimpleNamespace(index=index, sink=sink, proplist=props)


def _pulse():
    sinks = [SimpleNamespace(index=1, name="Arctis_Game"),
             SimpleNamespace(index=2, name="Arctis_Chat"),
             SimpleNamespace(index=3, name="Arctis_Media"),
             SimpleNamespace(index=9, name="alsa_output.hdmi")]
    inputs = [
        _si(10, 3, **{"application.name": "Firefox", "application.process.binary": "firefox"}),
        _si(11, 3, **{"application.name": "Firefox", "application.process.binary": "firefox"}),
        _si(12, 9, **{"application.name": "Chromium", "application.process.binary": "vesktop"}),
        _si(13, 1, **{"application.name": "", "node.name": "Arctis_Game_sink_out"}),
        _si(14, 1, **{"application.name": "x", "node.name": "effect_output.sonar-game-eq"}),
    ]
    return _Pulse(sinks, inputs)


def _routing(pulse, overrides):
    vr = "arctis_sound_manager.scripts.video_router"
    return (patch("pulsectl.Pulse", return_value=pulse),
            patch("arctis_sound_manager.channel_control.CHANNELS", CHANNELS),
            patch(f"{vr}.load_overrides", return_value=overrides),
            patch(f"{vr}.save_overrides"))


def test_list_streams_one_entry_per_app_and_skips_asm_own_streams():
    pulse = _pulse()
    p1, p2, p3, p4 = _routing(pulse, {"Chromium|vesktop": "Arctis_Chat"})
    with p1, p2, p3, p4:
        streams = rc.list_streams()
    assert streams == [
        {"app": "Firefox", "key": "Firefox", "channel": "media", "saved": None},
        {"app": "Chromium", "key": "Chromium|vesktop", "channel": None, "saved": "chat"},
    ]


def test_route_moves_every_stream_of_the_app_and_saves_it():
    pulse = _pulse()
    overrides = {}
    p1, p2, p3, p4 = _routing(pulse, overrides)
    with p1, p2, p3, p4 as save:
        moved = rc.route("Firefox", "game")
    assert moved == 2
    assert pulse.moves == [(10, 1), (11, 1)]
    save.assert_called_once_with({"Firefox": "Arctis_Game"})


def test_route_uses_the_composite_key_for_generic_names():
    pulse = _pulse()
    p1, p2, p3, p4 = _routing(pulse, {})
    with p1, p2, p3, p4 as save:
        rc.route("Chromium|vesktop", "chat")
    save.assert_called_once_with({"Chromium|vesktop": "Arctis_Chat"})


def test_route_saves_even_when_the_app_is_not_playing():
    pulse = _pulse()
    p1, p2, p3, p4 = _routing(pulse, {})
    with p1, p2, p3, p4 as save:
        assert rc.route("Steam", "game") == 0
    save.assert_called_once_with({"Steam": "Arctis_Game"})


def test_route_rejects_unknown_channel():
    with patch("arctis_sound_manager.channel_control.CHANNELS", CHANNELS):
        with pytest.raises(rc.RemoteError, match="unknown channel"):
            rc.route("Firefox", "bass")


# ── repair ───────────────────────────────────────────────────────────────────

def test_repair_reports_a_daemon_that_does_not_answer():
    with patch("arctis_sound_manager.gui.dbus_wrapper.call_status_method", return_value=None):
        assert rc.repair_audio()["ok"] is False


def test_repair_passes_the_daemon_answer_through():
    answer = {"ok": True, "steps": ["filter-chain", "wireplumber"], "error": None}
    with patch("arctis_sound_manager.gui.dbus_wrapper.call_status_method", return_value=answer):
        assert rc.repair_audio() == answer
