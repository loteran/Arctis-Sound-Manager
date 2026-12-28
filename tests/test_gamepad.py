# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later
"""The DualSense: its two levels, and streams that stay on it."""
from types import SimpleNamespace

import pytest

from arctis_sound_manager import gamepad
from arctis_sound_manager.gamepad import Level


def _sink(volume=(1.0, 1.0, 1.0, 1.0), *, name="alsa_output.pad", index=65,
          vendor="0x054c", product="0x0ce6", mute=False):
    return SimpleNamespace(index=index, name=name, mute=mute, description=name,
                           volume=SimpleNamespace(values=list(volume)),
                           proplist={"device.vendor.id": vendor, "device.product.id": product})


class _Pulse:
    def __init__(self, *sinks):
        self.sinks = list(sinks)

    def sink_list(self):
        return self.sinks

    def volume_set(self, sink, volume):
        sink.volume.values = list(volume.values)

    def mute(self, sink, muted):
        sink.mute = muted


@pytest.fixture(autouse=True)
def _levels_file(tmp_path, monkeypatch):
    monkeypatch.setattr(gamepad, "LEVELS_FILE", tmp_path / "gamepad_volumes.json")


def test_known_by_its_usb_id():
    pad, headset = _sink(), _sink(product="0x0e53")
    assert gamepad.is_gamepad(pad) and gamepad.is_gamepad(_sink(product="0x0df2"))
    assert not gamepad.is_gamepad(headset) and not gamepad.is_gamepad(SimpleNamespace())
    stereo = _sink((1.0, 1.0))
    assert gamepad.gamepad_sink([headset, stereo, pad]) is pad
    assert gamepad.gamepad_sink([headset, stereo]) is stereo
    assert gamepad.gamepad_sink([headset]) is None


def test_a_stream_that_asks_for_it():
    sinks = [_sink(), _sink(name="tv", index=7, vendor="0x1")]
    for target in ("alsa_output.pad", "65", 65):
        assert gamepad.asks_for_gamepad({"target.object": target}, sinks) == "alsa_output.pad"
    assert gamepad.asks_for_gamepad({"target.object": "tv"}, sinks) is None
    assert gamepad.asks_for_gamepad({}, sinks) is None


def test_one_pair_leaves_the_other():
    pad = _sink((0.5, 0.7, 0.3, 0.4))
    gamepad.set_part(_Pulse(pad), "speaker", volume=20)
    assert pad.volume.values == [0.2, 0.2, 0.3, 0.4]
    gamepad.set_part(_Pulse(pad), "haptics", muted=True)
    assert pad.volume.values == [0.2, 0.2, 0.0, 0.0]
    # Muted, it keeps the level it had, and gets it back.
    assert gamepad.levels_of(pad, gamepad.read_levels())["haptics"] == Level(35, True)
    gamepad.set_part(_Pulse(pad), "haptics", muted=False)
    assert pad.volume.values == [0.2, 0.2, 0.35, 0.35]


def test_two_channels_have_a_single_level():
    pad = _sink((1.0, 1.0))
    gamepad.set_part(_Pulse(pad), "speaker", volume=20)
    assert pad.volume.values == [1.0, 1.0]
    gamepad.set_part(_Pulse(pad), "all", volume=20)
    assert pad.volume.values == [0.2, 0.2]


def test_unmuting_one_part_of_a_muted_sink_leaves_the_other_silent():
    pad = _sink((0.8, 0.8, 0.6, 0.6), mute=True)
    gamepad.set_part(_Pulse(pad), "speaker", muted=False)
    assert not pad.mute and pad.volume.values == [0.8, 0.8, 0.0, 0.0]


def test_the_router_gives_a_replugged_controller_its_levels(monkeypatch):
    from arctis_sound_manager.scripts import video_router
    monkeypatch.setattr(video_router, "_gamepad_index", None)
    pad = _sink()
    pulse = _Pulse(pad)
    video_router._follow_gamepad(pulse, pulse.sinks)
    gamepad.set_part(pulse, "speaker", volume=30)
    gamepad.set_part(pulse, "haptics", muted=True)
    # Changed elsewhere while it is there: not ours to undo.
    pad.volume.values = [0.9, 0.9, 0.0, 0.0]
    video_router._follow_gamepad(pulse, pulse.sinks)
    assert pad.volume.values == [0.9, 0.9, 0.0, 0.0]
    video_router._follow_gamepad(pulse, [])
    back = _sink(index=80)
    video_router._follow_gamepad(pulse, [back])
    assert back.volume.values == [0.3, 0.3, 0.0, 0.0]


def test_the_router_treats_it_as_a_pin_whatever_its_name():
    from arctis_sound_manager.scripts.video_router import _pinned_sink
    sinks = [_sink(), _sink(name="alsa_output.dac", index=7, vendor="0x1"),
             _sink(name="soundboard", index=8, vendor="")]
    by_name = {s.name: s.index for s in sinks}
    assert _pinned_sink({"target.object": "alsa_output.pad"}, sinks, by_name) == "alsa_output.pad"
    assert _pinned_sink({"target.object": "alsa_output.dac"}, sinks, by_name) is None
    assert _pinned_sink({"target.object": "soundboard"}, sinks, by_name) == "soundboard"


def test_a_pin_of_the_game_leaves_its_controller_stream(monkeypatch):
    pulsectl = pytest.importorskip("pulsectl")
    from arctis_sound_manager import pw_utils
    moved = []
    game = {"application.name": "Game", "application.process.binary": "game"}
    streams = [SimpleNamespace(index=1, sink=65, proplist=game | {"target.object": "alsa_output.pad"}),
               SimpleNamespace(index=2, sink=7, proplist=game)]

    class Pulse(_Pulse):
        def __init__(self, *_):
            super().__init__(_sink(), _sink(name="tv", index=7, vendor="0x1"),
                             _sink(name="Arctis_Game", index=9, vendor=""))

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def sink_input_list(self):
            return streams

        def sink_input_move(self, index, sink):
            moved.append((index, sink))

    monkeypatch.setattr(pulsectl, "Pulse", Pulse)
    monkeypatch.setattr(pw_utils, "_load_overrides", lambda: {"Game|game": "Arctis_Game"})
    assert pw_utils.reapply_routing_overrides(0.0) == 1
    assert moved == [(2, 9)]


def test_the_card_follows_the_controller(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    widgets = pytest.importorskip("PySide6.QtWidgets")
    app = widgets.QApplication.instance() or widgets.QApplication([])
    from arctis_sound_manager.gui import home_page
    from arctis_sound_manager.settings import GeneralSettings
    store = GeneralSettings()
    monkeypatch.setattr(GeneralSettings, "read_from_file", staticmethod(lambda: store))
    monkeypatch.setattr(GeneralSettings, "write_to_file", lambda self: None)
    page = home_page.HomePage()
    card = page._gamepad_card
    assert card.isHidden()

    pad = _sink((0.4, 0.4, 0.8, 0.8))
    pulse = _Pulse(pad)
    pulse.sink_input_list = lambda: [
        SimpleNamespace(index=1, sink=65, proplist={"application.name": "Satisfactory"})]
    page._pulse = pulse
    page._poll_gamepad(pulse, pulse.sinks)
    assert not card.isHidden()
    assert {p: c.slider.value() for p, c in card._columns.items()} == {"speaker": 40, "haptics": 80}
    assert card._apps_area.count() == 1
    assert pad.volume.values == [0.4, 0.4, 0.8, 0.8]      # showing is not setting

    card._columns["speaker"].slider.setValue(10)
    card._columns["haptics"].mute.click()
    assert pad.volume.values == [0.1, 0.1, 0.0, 0.0]
    page._poll_gamepad(pulse, pulse.sinks)
    assert card._columns["haptics"].slider.value() == 80 and card._columns["haptics"].mute.isChecked()

    page._set_channel_visible("gamepad", False)
    assert card.isHidden() and store.hidden_channels == ["gamepad"]
    page._poll_gamepad(pulse, pulse.sinks)
    assert card.isHidden()
    page._set_channel_visible("gamepad", True)
    assert not card.isHidden()
    page._poll_gamepad(pulse, [])
    assert card.isHidden()
    app.processEvents()


def test_the_channels_menu_has_it_only_for_those_who_have_one(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    widgets = pytest.importorskip("PySide6.QtWidgets")
    app = widgets.QApplication.instance() or widgets.QApplication([])
    from arctis_sound_manager.gui.profile_bar import ProfileBar
    bar = ProfileBar()
    hidden = set()
    monkeypatch.setattr(bar, "_read_hidden", lambda: hidden)

    def rows():
        return [a.defaultWidget().property("channel") for a in bar._build_channels_menu().actions()]

    assert "gamepad" not in rows()
    bar.gamepad_present = True
    assert rows()[-1] == "gamepad" and len(rows()) == 8
    # Unplugged but hidden: the way to show it again stays.
    bar.gamepad_present = False
    hidden.add("gamepad")
    assert rows()[-1] == "gamepad"
    app.processEvents()
