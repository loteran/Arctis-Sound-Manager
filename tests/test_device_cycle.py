# SPDX-License-Identifier: GPL-3.0-or-later
"""Device hotkeys work on the Sonar channel, never on a system default."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from arctis_sound_manager import device_cycle as dc
from arctis_sound_manager.gui import channel_outputs as co

HEADSET = "alsa_output.usb-SteelSeries"
HDMI = "alsa_output.card.hdmi-stereo"
BT = "bluez_output.earbuds.1"
MIC = "alsa_input.headset"
DESK = "alsa_input.desk"


def _device(name, label, **props):
    return SimpleNamespace(name=name, description=label,
                           proplist={"node.name": name, "node.description": label, **props})


@pytest.fixture
def audio(monkeypatch, tmp_path):
    import json
    from contextlib import nullcontext

    monkeypatch.setattr(co, "CHANNEL_OUTPUTS_FILE", tmp_path / "outputs.json")
    monkeypatch.setattr(dc, "_LOCK", tmp_path / "cycle.lock")
    a = SimpleNamespace(
        sources=[_device(MIC, "Headset mic"), _device(DESK, "Desk mic"),
                 _device("effect_output.sonar-micro-eq", "Processed"),
                 _device("recording.monitor", "Monitor"),
                 _device(HDMI, "Speakers", **{"media.class": "Audio/Sink"})],
        sinks=[_device(HEADSET, "Arctis"), _device(HDMI, "TV", **{"node.nick": "Screen"}),
               _device(BT, "Buds"), _device("Arctis_Game", "Game")],
        settings={"physical_out": HEADSET, "general": {"micro_input_source": "__auto__"}},
        calls=[],
        graph=[{"type": "PipeWire:Interface:Node", "id": i,
                "info": {"props": {"node.name": name}}} for i, name in enumerate(
                    [MIC, DESK, *(f"effect_input.sonar-{c}-eq" for c in dc.CHANNELS),
                     HEADSET, HDMI, BT])])
    a.graph.append({"type": "PipeWire:Interface:Link",
                    "info": {"props": {"link.input.node": 2, "link.output.node": 0}}})
    pulse = SimpleNamespace(sink_list=lambda: a.sinks, source_list=lambda: a.sources)
    monkeypatch.setattr(dc.shared_pulse, "connection", lambda: nullcontext(pulse))
    monkeypatch.setattr(dc.pw, "pw_dump_or_none", lambda: a.graph)
    monkeypatch.setattr(dc.pw, "ensure_capture_link", Mock(return_value=True))
    monkeypatch.setattr(dc, "_eq_mode", lambda: "sonar")
    monkeypatch.setattr(dc.OutputMemory, "save", Mock())

    def call(method, *args):
        if method == "GetSettings":
            return json.dumps(a.settings)
        a.calls.append((method, *args))
        if method == "SetSetting":
            a.settings["general"][args[0]] = json.loads(args[1])
        return True
    monkeypatch.setattr(dc, "_call", call)
    return a


def test_only_physical_choices(audio):
    assert dc.device_options("micro") == [(MIC, "Headset mic"), (DESK, "Desk mic")]
    assert dc.device_options("chat") == [("", "Arctis"), (HDMI, "TV"), (BT, "Buds")]
    assert dc.device_options("output") == [(HEADSET, "Arctis"), (HDMI, "TV"), (BT, "Buds")]
    audio.sinks.pop(0)
    assert "" not in dict(dc.device_options("media"))


@pytest.mark.parametrize("channel", ["game", "chat", "media", "aux"])
def test_cycle_is_ordered_keeps_other_channels_and_wraps_to_headset(audio, channel):
    co.save_channel_outputs({"other": BT})
    ids = ["", "Arctis_Game", "unplugged", BT, BT, HDMI]
    assert dc.cycle_device(channel, ids) == "Buds"
    assert co.load_channel_outputs() == {channel: BT, "other": BT}
    assert dc.cycle_device(channel, ids) == "TV"
    assert dc.cycle_device(channel, ids) == "Arctis"
    assert co.load_channel_outputs() == {"other": BT}
    assert audio.calls == [("ApplyChannelOutputs",)] * 3


def test_micro_follows_actual_auto_link_and_applies_immediately(audio):
    assert dc.cycle_device("micro", [MIC, DESK]) == "Desk mic"
    assert audio.calls == [("SetSetting", "micro_input_source", f'"{DESK}"')]
    dc.pw.ensure_capture_link.assert_called_once_with(DESK, "effect_input.sonar-micro-eq")
    assert dc.cycle_device("micro", [MIC, DESK]) == "Headset mic"


def test_output_maps_nick_to_real_id_and_persists_canonical_choice(audio):
    audio.settings["general"]["external_output_device"] = "Screen"
    assert dc.cycle_device("output", [HDMI, BT]) == "Buds"
    assert dc.cycle_device("output", [HDMI, BT]) == "TV"
    assert audio.calls[-2:] == [("SetSetting", "external_output_device", '"Screen"'),
                                ("ApplyChannelOutputs",)]
    assert co.load_channel_outputs() == {}


def test_no_alternative_or_absent_chain_changes_nothing(audio):
    for channel, devices in [("micro", [MIC, HDMI, "recording.monitor"]),
                             ("game", ["", "offline"]), ("other", [BT, HDMI])]:
        with pytest.raises(dc.RemoteError):
            dc.cycle_device(channel, devices)
    audio.graph.clear()
    with pytest.raises(dc.RemoteError):
        dc.cycle_device("aux", ["", BT])
    assert not audio.calls
    assert not co.CHANNEL_OUTPUTS_FILE.exists()


def test_unavailable_daemon_does_not_change_other_routes(audio, monkeypatch):
    co.save_channel_outputs({"chat": BT})
    monkeypatch.setattr(dc, "_call", Mock(side_effect=dc.RemoteError("offline")))
    with pytest.raises(dc.RemoteError, match="offline"):
        dc.cycle_device("game", ["", HDMI])
    assert co.load_channel_outputs() == {"chat": BT}


def test_cannot_select_an_absent_headset(audio):
    co.save_channel_outputs({"chat": BT})
    audio.settings.pop("physical_out")
    assert dc.cycle_device("chat", [BT, "", HDMI]) == "TV"


def test_same_connector_after_changing_the_card_profile(audio):
    previous = HDMI.replace("stereo", "surround71")
    assert dc.cycle_device("game", ["", previous]) == "TV"
    assert co.load_channel_outputs() == {"game": HDMI}


def test_unplug_during_enumeration_or_ambiguous_mic_never_pins_it(audio):
    audio.graph.append(audio.graph[1])
    with pytest.raises(dc.RemoteError):
        dc.cycle_device("micro", [MIC, DESK])
    audio.graph = [node for node in audio.graph if node.get("id") != 1]
    with pytest.raises(dc.RemoteError):
        dc.cycle_device("micro", [MIC, DESK])
    assert not audio.calls


def test_calls_wait_for_dbus_and_report_a_refused_setting(monkeypatch):
    from unittest.mock import AsyncMock
    from dbus_next.aio import message_bus
    from dbus_next.constants import MessageType

    bus = Mock()
    bus.connect = AsyncMock(return_value=bus)
    bus.call = AsyncMock(return_value=SimpleNamespace(
        message_type=MessageType.METHOD_RETURN, body=[False]))
    monkeypatch.setattr(message_bus, "MessageBus", lambda: bus)
    with pytest.raises(dc.RemoteError, match="SetSetting"):
        dc._call("SetSetting", "micro_input_source", f'"{DESK}"')
    msg = bus.call.await_args.args[0]
    assert msg.interface == dc.constants.DBUS_SETTINGS_INTERFACE_NAME
    assert msg.signature == "ss"
    assert msg.body == ["micro_input_source", f'"{DESK}"']
    bus.call.return_value.body = [True]
    assert dc._call("ApplyChannelOutputs") is True
    assert bus.call.await_args.args[0].interface == dc.constants.DBUS_CONFIG_INTERFACE_NAME
    assert bus.disconnect.call_count == 2
