"""Automatic ducking: Game/Media/Aux go down while Chat speaks, on top of the
ChatMix level, which every reader keeps seeing unchanged."""
import json
import threading
from array import array
from types import SimpleNamespace

import pytest

from arctis_sound_manager import ducking, pactl
from arctis_sound_manager.pactl import mix_to_volume


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    f = tmp_path / "ducking.json"
    monkeypatch.setattr(ducking, "STATE_FILE", f)
    return f


class Vol:
    def __init__(self, v):
        self.value_flat = v


class FakeStream:
    def __init__(self, name, vol, sink=0, corked=False):
        self.proplist = {"node.name": name}
        self.volume = Vol(vol)
        self.sink = sink
        self.corked = corked


class FakePulse:
    def __init__(self, streams, chat_index=7):
        self.streams = streams
        self.chat = SimpleNamespace(index=chat_index)

    def sink_input_list(self):
        return list(self.streams)

    def volume_set_all_chans(self, si, v):
        si.volume = Vol(v)

    def get_sink_by_name(self, name):
        assert name == ducking.CHAT_SINK
        return self.chat


def mix_streams(game=100, chat=100, media=100):
    return [FakeStream("Arctis_Game_sink_out", mix_to_volume(game)),
            FakeStream("Arctis_Chat_sink_out", mix_to_volume(chat)),
            FakeStream("Arctis_Media_sink_out", mix_to_volume(media))]


def chunk(peak):
    return array("h", [peak, -peak] * 200).tobytes()


def test_peak_db():
    assert ducking.peak_db(chunk(0)) == -120.0
    assert ducking.peak_db(chunk(32767)) == pytest.approx(0, abs=0.01)
    assert ducking.peak_db(chunk(328)) == pytest.approx(-40, abs=0.1)
    assert ducking.peak_db(b"") == -120.0


def test_factor_is_the_cubic_root_of_the_gain():
    f = ducking.db_to_volume_factor(-12)
    assert f ** 3 == pytest.approx(10 ** (-12 / 20))
    assert ducking.db_to_volume_factor(0) == 1.0


def test_envelope_goes_down_fast_holds_then_comes_back_slowly():
    env = ducking.Envelope()
    dt = ducking.CHUNK_SECONDS
    t = 0.0
    for _ in range(int(ducking.ATTACK_SECONDS / dt) + 1):
        env.step(True, t, 12, dt)
        t += dt
    assert env.db == -12
    env.step(False, t + 0.3, 12, dt)                 # within the hold
    assert env.db == -12
    t = t + ducking.HOLD_SECONDS + 0.01
    env.step(False, t, 12, dt)
    assert -12 < env.db < 0                          # releasing, not jumping
    for i in range(int(ducking.RELEASE_SECONDS / dt) + 2):
        env.step(False, t + i * dt, 12, dt)
    assert env.db == 0


def test_ducking_scales_only_game_media_aux_and_keeps_chatmix():
    pulse = FakePulse(mix_streams(game=60, chat=100, media=100))
    eng = ducking.DuckingEngine(lambda: None)
    f = ducking.db_to_volume_factor(-12)
    eng._set(pulse, f)
    game, chat, media = pulse.streams
    assert game.volume.value_flat == pytest.approx(mix_to_volume(60) * f)
    assert media.volume.value_flat == pytest.approx(f)
    assert chat.volume.value_flat == pytest.approx(1.0)
    # Every ChatMix reader still sees the user's mix.
    assert pactl.mix_stream_levels(pulse) == {"game": 60, "chat": 100, "media": 100, "aux": None}
    eng._set(pulse, 1.0)
    assert game.volume.value_flat == pytest.approx(mix_to_volume(60))
    assert ducking.read_factor() == 1.0


def test_chatmix_written_while_ducked_keeps_the_dip():
    pulse = FakePulse(mix_streams())
    eng = ducking.DuckingEngine(lambda: None)
    f = ducking.db_to_volume_factor(-12)
    eng._set(pulse, f)
    pactl.apply_mix_to_streams(pulse, 40, 100, ["game"])     # the dial turns
    game, chat, media = pulse.streams
    assert game.volume.value_flat == pytest.approx(mix_to_volume(40) * f)
    assert media.volume.value_flat == pytest.approx(f)        # untouched: already right
    eng._set(pulse, 1.0)
    assert game.volume.value_flat == pytest.approx(mix_to_volume(40))


def test_a_dip_left_by_a_crash_is_undone(state):
    f = ducking.db_to_volume_factor(-20)
    state.write_text(json.dumps({"factor": f, "changed_at": 0}))
    pulse = FakePulse([FakeStream("Arctis_Game_sink_out", f)])
    ducking.DuckingEngine(lambda: None).recover(pulse)
    assert pulse.streams[0].volume.value_flat == pytest.approx(1.0)
    assert ducking.read_factor() == 1.0


def test_tiny_moves_are_not_written():
    pulse = FakePulse(mix_streams())
    eng = ducking.DuckingEngine(lambda: None)
    eng._set(pulse, ducking.db_to_volume_factor(-0.1))
    assert eng._factor == 1.0
    eng._set(pulse, ducking.db_to_volume_factor(-3))
    assert eng._factor < 1.0


def test_chat_is_playing_ignores_paused_and_other_sinks():
    pulse = FakePulse([FakeStream("discord", 1.0, sink=7, corked=True),
                       FakeStream("game", 1.0, sink=3)])
    assert ducking.chat_is_playing(pulse) is False
    pulse.streams.append(FakeStream("discord", 1.0, sink=7))
    assert ducking.chat_is_playing(pulse) is True


def test_read_factor_tolerates_garbage(state):
    state.write_text("nope")
    assert ducking.read_factor() == 1.0
    state.write_text(json.dumps({"factor": 5}))
    assert ducking.read_factor() == 1.0


def test_settings_default_off_and_amount_clamped():
    from arctis_sound_manager.settings import GeneralSettings
    gs = GeneralSettings()
    assert gs.ducking_enabled is False and gs.ducking_amount_db == 12
    assert GeneralSettings(ducking_enabled=True).to_dict()["ducking_enabled"] is True
    eng = ducking.DuckingEngine(lambda: SimpleNamespace(ducking_enabled=True, ducking_amount_db=99))
    assert eng._enabled_and_amount() == (True, ducking.AMOUNT_RANGE[1])


def test_engine_stays_idle_when_disabled(monkeypatch):
    """Disabled: no recorder is ever started."""
    started = []
    monkeypatch.setattr(ducking.Meter, "start", lambda self: started.append(1) or False)
    pulse = FakePulse(mix_streams() + [FakeStream("discord", 1.0, sink=7)])
    import pulsectl
    monkeypatch.setattr(pulsectl, "Pulse", lambda name: SimpleNamespace(
        sink_input_list=pulse.sink_input_list, get_sink_by_name=pulse.get_sink_by_name,
        volume_set_all_chans=pulse.volume_set_all_chans, close=lambda: None))
    stop = threading.Event()
    eng = ducking.DuckingEngine(lambda: SimpleNamespace(ducking_enabled=False, ducking_amount_db=12))
    t = threading.Thread(target=eng.run, args=(stop,))
    t.start()
    stop.wait(0.3)
    stop.set()
    t.join(3)
    assert started == [] and not t.is_alive()


def test_dbus_setters_validate(tmp_path):
    import logging
    from unittest.mock import MagicMock, patch

    from arctis_sound_manager.dbus_service import ArctisManagerDbusSettingsService as Svc
    from arctis_sound_manager.settings import GeneralSettings
    set_setting = Svc.set_setting.__dict__["__DBUS_METHOD"].fn
    svc = Svc.__new__(Svc)
    svc.core_engine = MagicMock()
    svc.logger = logging.getLogger("test_ducking")
    with patch("arctis_sound_manager.settings.SETTINGS_FOLDER", tmp_path):
        svc.core_engine.general_settings = GeneralSettings()
        assert set_setting(svc, "ducking_enabled", "true") is True
        assert set_setting(svc, "ducking_enabled", "1") is False
        assert set_setting(svc, "ducking_amount_db", "20") is True
        assert set_setting(svc, "ducking_amount_db", "99") is False
        assert set_setting(svc, "ducking_amount_db", "true") is False
    gs = svc.core_engine.general_settings
    assert gs.ducking_enabled is True and gs.ducking_amount_db == 20
