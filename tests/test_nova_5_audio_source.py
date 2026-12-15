# SPDX-License-Identifier: GPL-3.0-or-later
"""
Nova 5: the audio source, what the headset's QuickSwitch button toggles.
0xaa <source> sets it, 0xab reads it back at byte 1, and the dongle pushes
0xaa <source> 0x03 on interface 5 when the button changes it. Seen on a
0x2232 (dongle firmware 0.1.22.0, headset 1.7): at 0 (2.4 GHz) the headset
withdraws A2DP, so Bluetooth media stops, and the dongle's USB microphone
carries signal; at 1 (Bluetooth) A2DP plays alongside the dongle and the
dongle's USB microphone is digitally silent.

The button changes the source behind ASM's back, so the setting is not
replayed at power-on: the last value picked in ASM would undo it.
"""
from __future__ import annotations

import threading
from unittest.mock import MagicMock

from ruamel.yaml import YAML

from arctis_sound_manager.config import DeviceConfiguration, parsed_status
from arctis_sound_manager.core import CoreEngine
from arctis_sound_manager.settings import DeviceSettings
from tests.test_status_untagged_replies import DEVICES_DIR, _make_engine, _read

_yaml = YAML(typ="safe")


def _nova_5() -> DeviceConfiguration:
    return DeviceConfiguration(_yaml.load(DEVICES_DIR / "nova_5.yaml"))


def _setting(cfg: DeviceConfiguration, name: str):
    return next(c for section in cfg.settings.values() for c in section if c.name == name)


def test_audio_source_sends_audio_mode():
    setting = _setting(_nova_5(), "audio_source")

    assert sorted(setting.values_mapping) == [0, 1]
    assert CoreEngine._resolve_update_sequence(MagicMock(), setting, 1) == [0xAA, 1]
    assert CoreEngine._resolve_update_sequence(MagicMock(), setting, 0) == [0xAA, 0]


def test_audio_source_is_an_audio_setting_that_switches_connection():
    """Same place and note as the GameBuds' audio source: switching to the
    dongle stops Bluetooth media, switching to Bluetooth takes the
    microphone off the dongle."""
    cfg = _nova_5()
    assert "audio_source" in [c.name for c in cfg.settings["audio"]]
    assert _setting(cfg, "audio_source").effect == "switches_connection"


def test_the_readback_reply_sets_the_status():
    engine = _make_engine(_nova_5())
    _read(engine, [0xab, 0x01])
    assert parsed_status(engine.device_status, engine.device_config)["audio_source"] == "audio_source_bluetooth"
    _read(engine, [0xab, 0x00])
    assert parsed_status(engine.device_status, engine.device_config)["audio_source"] == "audio_source_dongle"


def test_the_quickswitch_push_sets_the_status():
    engine = _make_engine(_nova_5())
    _read(engine, [0xab, 0x00])
    _read(engine, [0xaa, 0x01, 0x03])
    assert parsed_status(engine.device_status, engine.device_config)["audio_source"] == "audio_source_bluetooth"
    _read(engine, [0xaa, 0x00, 0x03])
    assert parsed_status(engine.device_status, engine.device_config)["audio_source"] == "audio_source_dongle"


def test_the_source_is_asked_with_every_status_request():
    cfg = _nova_5()
    assert cfg.status.extra_requests == [0xab]
    assert "audio_source" in cfg.status.representation["wireless"]


def test_an_untouched_setting_adopts_the_headset_audio_source():
    cfg = _nova_5()
    engine = MagicMock()
    engine.device_config = cfg
    engine.device_settings = DeviceSettings(0x1038, 0x2232)
    engine.logger = MagicMock()
    engine._readback_done = threading.Event()
    engine._readback_pending = set(range(len(cfg.settings_readback)))

    CoreEngine._absorb_settings_readback(engine, [0xab, 0x01] + [0] * 62)

    assert engine.device_settings.settings["audio_source"] == 1


def _replay_engine(cfg: DeviceConfiguration, ds: DeviceSettings) -> MagicMock:
    engine = MagicMock()
    engine.device_config = cfg
    engine.device_settings = ds
    engine.logger = MagicMock()
    engine.sent = []
    engine.get_command_endpoint_address.return_value = 0
    engine.send_command.side_effect = lambda cmd, endpoint: engine.sent.append(list(cmd))
    engine._resolve_update_sequence = lambda c, v: CoreEngine._resolve_update_sequence(engine, c, v)
    engine._send_setting = lambda c, v: CoreEngine._send_setting(engine, c, v)
    return engine


def test_power_on_does_not_replay_the_audio_source():
    """The headset's button may have changed it since: replaying the value
    picked in ASM would switch the source back."""
    cfg = _nova_5()
    ds = DeviceSettings(cfg.vendor_id, cfg.product_ids[0])
    for name, value in (("audio_source", 1), ("wireless_mode", 0)):
        ds.settings[name] = value
        ds._user_chosen.add(name)
    engine = _replay_engine(cfg, ds)

    CoreEngine._replay_settings_missing_from_init(engine)

    assert [0xAA, 1] not in engine.sent
    # The rest of the replay is unchanged: wireless_mode, also outside
    # device_init, still goes out.
    assert [0x35, 0] in engine.sent, engine.sent


def test_the_source_is_not_part_of_device_init():
    init = _nova_5().device_init or []
    assert not any(frame and frame[0] == 0xAA for frame in init)
    assert "settings.audio_source" not in [b for frame in init for b in frame]
