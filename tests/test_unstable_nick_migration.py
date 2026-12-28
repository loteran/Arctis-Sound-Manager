# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later
"""A saved output stored as an unstable nick is pinned to its node.name (#413).

Before #413 a picker could store "USB Audio #2" — a nick WirePlumber hands out
in node order — as the setting itself. The lists now key those sinks by
node.name, so the old value matched no entry and the picker showed nothing
chosen. The daemon pins it once to the sink that carries the nick now.
"""
from __future__ import annotations

from types import SimpleNamespace

from arctis_sound_manager.pw_utils import migrate_unstable_sink_ids


def _sink(name: str, nick: str) -> SimpleNamespace:
    return SimpleNamespace(name=name, description=name,
                           proplist={"node.name": name, "node.nick": nick})


SINKS = [
    _sink("alsa_output.usb-card.analog-stereo", "USB Audio"),
    _sink("alsa_output.usb-card.iec958-stereo", "USB Audio #1"),
    _sink("alsa_output.usb-card.speakers", "USB Audio #2"),
    _sink("alsa_output.pci-hdmi", "HDMI 0"),
]


def test_suffixed_nick_is_pinned_to_its_sink():
    out = migrate_unstable_sink_ids({"external_output_device": "USB Audio #2"}, SINKS)
    assert out == {"external_output_device": "alsa_output.usb-card.speakers"}


def test_bare_shared_base_nick_is_pinned_when_one_sink_carries_it():
    out = migrate_unstable_sink_ids({"generic_output_device": "USB Audio"}, SINKS)
    assert out == {"generic_output_device": "alsa_output.usb-card.analog-stereo"}


def test_stable_nick_and_node_names_are_left_alone():
    sinks = [*SINKS, _sink("alsa_output.pci-spdif.iec958-stereo", "ALC892 Digital")]
    values = {"external_output_device": "ALC892 Digital",
              "redirect_audio_on_disconnect_device": "alsa_output.usb-card.speakers"}
    assert migrate_unstable_sink_ids(values, sinks) == {}


def test_nick_carried_by_several_sinks_is_left_alone():
    sinks = [_sink("a", "USB Audio"), _sink("b", "USB Audio")]
    assert migrate_unstable_sink_ids({"external_output_device": "USB Audio"}, sinks) == {}


def test_nick_no_longer_present_is_left_alone():
    assert migrate_unstable_sink_ids({"external_output_device": "USB Audio #5"}, SINKS) == {}


# ── HDMI: one output, two nicks ("Q95A" with the TV on, "HDMI 0" without) ─────

TV = "alsa_output.pci-0000_09_00.1.hdmi-surround71"
KEY = "external_output_device"


def test_hdmi_nick_is_pinned_while_it_still_matches():
    assert migrate_unstable_sink_ids({KEY: "Q95A"}, [_sink(TV, "Q95A")]) == {KEY: TV}


def test_stale_hdmi_nick_is_pinned_from_what_it_last_resolved_to():
    out = migrate_unstable_sink_ids({KEY: "Q95A"}, [_sink(TV, "HDMI 0")], {"Q95A": TV})
    assert out == {KEY: TV}


def test_hdmi_nick_is_pinned_before_the_sink_appears_at_login():
    assert migrate_unstable_sink_ids({KEY: "HDMI 0"}, [], {"HDMI 0": TV}) == {KEY: TV}


def test_absent_non_hdmi_device_is_not_rewritten():
    speaker = "alsa_output.pci-0000_0b_00.4.iec958-stereo"
    assert migrate_unstable_sink_ids({KEY: "ALC892"}, [], {"ALC892": speaker}) == {}


def _engine(monkeypatch, tmp_path, sinks, built_for, built_target):
    """A CoreEngine reduced to the migration, over a settings file in tmp_path."""
    from unittest.mock import MagicMock

    import pulsectl

    from arctis_sound_manager import settings as settings_mod
    from arctis_sound_manager import sonar_to_pipewire as s2p
    from arctis_sound_manager.core import CoreEngine

    monkeypatch.setattr(settings_mod, "SETTINGS_FOLDER", tmp_path)
    pulse = MagicMock()
    pulse.__enter__.return_value.sink_list.return_value = sinks
    monkeypatch.setattr(pulsectl, "Pulse", lambda *a, **k: pulse)
    monkeypatch.setattr(s2p, "remembered_output_target", lambda: (built_for, built_target))
    synced = []
    monkeypatch.setattr(s2p, "_sync_output_setting_snapshot", lambda: synced.append(1))
    engine = CoreEngine.__new__(CoreEngine)
    engine.logger = MagicMock()
    engine.remember_disconnect_node = MagicMock()
    engine.general_settings = settings_mod.GeneralSettings()
    engine.general_settings.external_output_device = "Q95A"
    engine.general_settings.write_to_file()
    return engine, synced


def test_daemon_saves_the_pin_without_rebuilding_the_conf(monkeypatch, tmp_path):
    from arctis_sound_manager.settings import GeneralSettings
    engine, synced = _engine(monkeypatch, tmp_path, [_sink(TV, "HDMI 0")], "Q95A", TV)
    engine._migrate_unstable_output_ids()
    assert engine.general_settings.external_output_device == TV
    assert GeneralSettings.read_from_file().external_output_device == TV
    assert synced == [1]
    assert engine._sink_ids_migrated is True


def test_daemon_tries_again_when_the_saved_sink_was_not_there_yet(monkeypatch, tmp_path):
    sinks = []
    engine, _ = _engine(monkeypatch, tmp_path, sinks, "", "")
    engine._migrate_unstable_output_ids()
    assert engine._sink_ids_migrated is False
    sinks.append(_sink(TV, "Q95A"))
    engine._migrate_unstable_output_ids()
    assert engine.general_settings.external_output_device == TV


def test_passthrough_finds_the_tv_whatever_its_nick_or_profile(monkeypatch):
    from arctis_sound_manager import external_output as eo
    monkeypatch.setattr(eo, "load_output_passthrough", lambda: True)
    monkeypatch.setattr(eo, "read_external_output_setting", lambda: TV)
    for nick in ("Q95A", "HDMI 0"):
        assert eo.passthrough_sink_name([_sink(TV, nick)]) == TV
    stereo = TV.replace("surround71", "stereo")
    assert eo.passthrough_sink_name([_sink(stereo, "HDMI 0")]) == stereo
