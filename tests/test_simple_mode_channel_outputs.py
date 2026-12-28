# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""Simple (non-Sonar) mode honours the per-channel output choice (#483)."""
import logging
from unittest.mock import patch

from arctis_sound_manager.core_loopbacks import LoopbacksMixin
from arctis_sound_manager.loopback_manager import make_specs

DEST = "arctis_sound_manager.sonar_to_pipewire.channel_destination"


class _Manager:
    def __init__(self, specs):
        self._specs = {s.channel: s for s in specs}

    def specs(self):
        return dict(self._specs)


class _Engine(LoopbacksMixin):
    def __init__(self, specs):
        self.logger = logging.getLogger("test")
        self.loopback_manager = _Manager(specs)


def _specs(sonar=False, destination=None):
    return make_specs(sonar=sonar, physical_game="hs.game", physical_chat="hs.chat",
                      aux=True, destination=destination)


def test_simple_mode_aims_at_the_chosen_output():
    chosen = {"aux": "usb.speakers"}
    targets = {s.channel: s.target for s in _specs(destination=lambda c: chosen.get(c, ""))}
    assert targets == {"game": "hs.game", "chat": "hs.chat",
                       "media": "hs.game", "aux": "usb.speakers"}


def test_sonar_mode_ignores_the_destination():
    specs = _specs(sonar=True, destination=lambda c: "usb.speakers")
    assert all(s.target.startswith("effect_input.") for s in specs)


def test_retarget_follows_a_new_choice_and_falls_back():
    engine = _Engine(_specs())
    headset = {"chat": "hs.chat"}
    with patch(DEST, lambda c, data=None: "usb.speakers" if c == "media"
               else headset.get(c, "hs.game")):
        assert [s.channel for s in engine.retarget_simple_loopbacks([])] == ["media"]
        assert engine.retarget_simple_loopbacks([]) == []
    # The chosen device is gone: channel_destination() answers the headset.
    with patch(DEST, lambda c, data=None: headset.get(c, "hs.game")):
        assert [s.target for s in engine.retarget_simple_loopbacks([])] == ["hs.game"]


def test_retarget_leaves_sonar_loopbacks_and_unknown_targets_alone():
    engine = _Engine(_specs(sonar=True))
    with patch(DEST, lambda c, data=None: "usb.speakers"):
        assert engine.retarget_simple_loopbacks([]) == []
    engine = _Engine(_specs())
    with patch(DEST, lambda c, data=None: ""):
        assert engine.retarget_simple_loopbacks([]) == []
