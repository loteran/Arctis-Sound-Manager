# SPDX-License-Identifier: GPL-3.0-or-later
"""Device hotkeys work on the Sonar channel, never on a system default."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from arctis_sound_manager import device_cycle as dc
from arctis_sound_manager.gui import channel_outputs as co

from tests.test_pw_utils import _port, _link as _port_link

HEADSET = "alsa_output.usb-SteelSeries"
CHAT = "alsa_output.usb-SteelSeries.pro-output-0"
HDMI = "alsa_output.card.hdmi-stereo"
BT = "bluez_output.earbuds.1"
MIC = "alsa_input.headset"
DESK = "alsa_input.desk"


def _device(name, label, **props):
    return SimpleNamespace(name=name, description=label,
                           proplist={"node.name": name, "node.description": label, **props})


def _link(graph, output, sink):
    """Replace the outgoing links of one simulated playback node."""
    nodes = {o["info"]["props"]["node.name"]: o["id"] for o in graph
             if o["type"].endswith(":Node")}
    if output not in nodes:
        nodes[output] = max(nodes.values()) + 1
        graph.append({"type": "PipeWire:Interface:Node", "id": nodes[output],
                      "info": {"props": {"node.name": output}}})
    graph[:] = [o for o in graph
                if o["info"]["props"].get("link.output.node") != nodes[output]]
    if sink in nodes:
        out, inp = 1000 + nodes[output], 2000 + nodes[sink]
        known = {obj.get("id") for obj in graph}
        if out not in known:
            graph.append(_port(out, nodes[output], "out", "FL"))
        if inp not in known:
            graph.append(_port(inp, nodes[sink], "in", "FL"))
        graph.append(_port_link(3000 + nodes[output], nodes[output], out, nodes[sink], inp))


@pytest.fixture
def audio(monkeypatch, tmp_path):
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
        status={},
        calls=[],
        graph=[{"type": "PipeWire:Interface:Node", "id": i,
                "info": {"props": {"node.name": name}}} for i, name in enumerate(
                    [MIC, DESK, *(f"effect_input.sonar-{c}-eq" for c in dc.CHANNELS),
                     HEADSET, HDMI, BT])])
    a.graph.extend([_port(100, 0, "out", "MONO"), _port(101, 1, "out", "MONO"),
                    _port(200, 2, "in", "MONO"), _port_link(300, 0, 100, 2, 200)])
    pulse = SimpleNamespace(sink_list=lambda: a.sinks, source_list=lambda: a.sources)
    monkeypatch.setattr(dc.shared_pulse, "connection", lambda: nullcontext(pulse))
    monkeypatch.setattr(dc.pw, "pw_dump_or_none", lambda: a.graph)
    monkeypatch.setattr(dc.pw, "ensure_capture_link", Mock(return_value=True))
    monkeypatch.setattr(dc, "_eq_mode", lambda: "sonar")
    monkeypatch.setattr(dc, "load_output_passthrough", lambda: False)
    monkeypatch.setattr(dc.OutputMemory, "save", Mock())

    def call(method, *args):
        if method == "GetSettings":
            return json.dumps(a.settings)
        if method == "GetStatus":
            return json.dumps(a.status)
        a.calls.append((method, *args))
        if method == "SetSetting":
            a.settings["general"][args[0]] = json.loads(args[1])
        elif method == "ApplyChannelOutputs":
            saved = co.load_channel_outputs()
            for ch in ("game", "chat", "media", "aux"):
                device = a.settings.get("physical_out")
                if ch == "chat":
                    device = a.settings.get("physical_out_chat", device)
                _link(a.graph, f"effect_output.sonar-{ch}-eq", saved.get(ch, device))
            output = dc.pick_external_sink(a.sinks, a.settings["general"].get("external_output_device"))
            _link(a.graph, dc.pw.SONAR_OUTPUT_NODE, output.name if output else None)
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
    assert audio.calls[-2:] == [("SetSetting", "external_output_device", f'"{HDMI}"'),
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


def test_aliases_are_deduplicated_in_order_even_with_an_offline_choice():
    old = HDMI.replace("stereo", "surround71")
    assert dc.resolve_devices("game", [old, "missing", "", HDMI], ["", HDMI]) == [
        HDMI, "missing", ""]


@pytest.mark.parametrize("value", ["off", "offline"])
def test_usb_receiver_is_not_an_available_headset_if_powered_down(audio, value):
    audio.status = {"headset": {"headset_power_status": {"value": value}}}
    audio.settings.update(physical_in=MIC, physical_out_chat=CHAT)
    audio.settings["general"].update(micro_input_source=DESK, external_output_device=HDMI)
    audio.sinks.append(_device(CHAT, "Chat PCM"))
    audio.graph.append({"type": "PipeWire:Interface:Node", "id": 80,
                        "info": {"props": {"node.name": CHAT}}})
    co.save_channel_outputs({"game": HDMI, "chat": HDMI})
    for channel in ("game", "chat"):
        assert dc.cycle_device(channel, [HDMI, "", BT]) == "Buds"
    assert dc.cycle_device("output", [HDMI, HEADSET, CHAT, BT]) == "Buds"
    with pytest.raises(dc.RemoteError, match="no other"):
        dc.cycle_device("micro", [DESK, MIC])
    dc.pw.ensure_capture_link.assert_not_called()


def test_unknown_power_does_not_hide_the_active_headset(audio):
    audio.status = {"headset": {"headset_power_status": {"value": "standby"}}}
    other = _device("alsa_output.usb-SteelSeries-Other", "Other headset")
    audio.sinks.insert(0, other)
    audio.graph.append({"type": "PipeWire:Interface:Node", "id": 80,
                        "info": {"props": {"node.name": other.name}}})
    co.save_channel_outputs({"game": HDMI})
    assert dc.cycle_device("game", [HDMI, ""]) == "Arctis"


def test_dual_pcm_chat_waits_for_its_own_node(audio):
    audio.settings["physical_out_chat"] = CHAT
    audio.sinks.append(_device(CHAT, "Chat PCM"))
    co.save_channel_outputs({"chat": HDMI})
    with pytest.raises(dc.RemoteError, match="no other"):
        dc.cycle_device("chat", [HDMI, ""])
    assert co.load_channel_outputs() == {"chat": HDMI}
    assert not audio.calls
    audio.graph.append({"type": "PipeWire:Interface:Node", "id": 80,
                        "info": {"props": {"node.name": CHAT}}})
    assert dc.cycle_device("chat", [HDMI, ""]) == "Chat PCM"
    assert co.load_channel_outputs() == {}


def test_daemon_reports_all_three_node_names_even_without_hid_settings(monkeypatch, tmp_path):
    from arctis_sound_manager import device_state, settings
    from arctis_sound_manager.dbus_service import ArctisManagerDbusSettingsService

    monkeypatch.setattr(settings, "SETTINGS_FOLDER", tmp_path)
    monkeypatch.setattr(device_state, "get_physical_out_game", lambda: HEADSET)
    monkeypatch.setattr(device_state, "get_physical_out_chat", lambda: CHAT)
    monkeypatch.setattr(device_state, "get_physical_in", lambda: MIC)
    engine = SimpleNamespace(general_settings=settings.GeneralSettings(),
                             device_config=object(), device_settings=None)
    service = ArctisManagerDbusSettingsService(engine)
    payload = json.loads(service.get_settings.__wrapped__(service))
    assert payload["physical_out"] == HEADSET
    assert payload["physical_out_chat"] == CHAT
    assert payload["physical_in"] == MIC


def test_disconnected_pin_survives_while_pulse_still_lists_it(audio):
    co.save_channel_outputs({"media": HDMI})
    audio.graph = [o for o in audio.graph if o["info"]["props"].get("node.name") != HDMI]
    with pytest.raises(dc.RemoteError, match="no other"):
        dc.cycle_device("media", ["", HDMI])
    assert co.load_channel_outputs() == {"media": HDMI}
    assert not audio.calls


def test_generic_default_is_current_before_first_override(audio):
    audio.sinks.pop(0)
    audio.settings.update(physical_out=HDMI, generic_device={"output": "TV", "input": ""})
    assert dc.cycle_device("chat", [HDMI, BT]) == "Buds"
    assert co.load_channel_outputs() == {"chat": BT}


@pytest.mark.parametrize("passthrough, expected", [(False, "TV"), (True, "Buds")])
def test_automatic_output_follows_live_link_unless_bypassed(audio, monkeypatch, passthrough, expected):
    _link(audio.graph, dc.pw.SONAR_OUTPUT_NODE, BT)
    monkeypatch.setattr(dc, "load_output_passthrough", lambda: passthrough)
    assert dc.cycle_device("output", [BT, HDMI]) == expected


def test_missing_chat_link_restores_only_chat_and_reapplies(audio, monkeypatch):
    co.save_channel_outputs({"chat": HDMI})
    original = dc._call
    applies = []

    def request(method, *args):
        if method == "ApplyChannelOutputs":
            saved = co.load_channel_outputs()
            applies.append(saved)
            if len(applies) == 1:
                # Another GUI edit while waiting. The daemon acknowledges
                # the pass but did not make the requested Chat link.
                co.save_channel_outputs({**saved, "game": BT})
                return True
        return original(method, *args)

    monkeypatch.setattr(dc, "_call", request)
    with pytest.raises(dc.RemoteError, match="could not link chat"):
        dc.cycle_device("chat", [HDMI, ""])
    assert applies == [{}, {"chat": HDMI, "game": BT}]
    assert co.load_channel_outputs() == applies[-1]
    assert dc._linked_to("chat", HDMI, audio.graph)


def test_failed_apply_does_not_pollute_output_memory(audio, monkeypatch):
    audio.settings["general"]["external_output_device"] = "Screen"
    original = dc._call

    def request(method, *args):
        if method == "ApplyChannelOutputs":
            raise dc.RemoteError("denied")
        return original(method, *args)

    monkeypatch.setattr(dc, "_call", request)
    with pytest.raises(dc.RemoteError, match="denied"):
        dc.cycle_device("output", [HDMI, BT])
    assert audio.settings["general"]["external_output_device"] == "Screen"
    dc.OutputMemory.save.assert_not_called()


def test_failed_microphone_link_restores_auto_and_original_link(audio):
    dc.pw.ensure_capture_link.return_value = False
    with pytest.raises(dc.RemoteError, match="could not link microphone"):
        dc.cycle_device("micro", [MIC, DESK])
    assert audio.settings["general"]["micro_input_source"] == "__auto__"
    assert dc.pw.capture_route(audio.graph, "effect_input.sonar-micro-eq") == {(MIC, "MONO", "MONO")}


@pytest.mark.parametrize("stage", [
    "virtual-surround-7.1-hesuvi", "sonar-game-downmix", "sonar-game-surround-levels"])
def test_verify_the_active_path_through_its_dsp_stage(audio, stage):
    audio.graph.append({"type": "PipeWire:Interface:Node", "id": 80,
                        "info": {"props": {"node.name": f"effect_input.{stage}"}}})
    _link(audio.graph, "effect_output.sonar-game-eq", f"effect_input.{stage}")
    _link(audio.graph, f"effect_output.{stage}", HDMI)
    assert dc._linked_to("game", HDMI, audio.graph)
    assert not dc._linked_to("game", BT, audio.graph)
    audio.graph[-1]["info"]["state"] = "error"
    assert not dc._linked_to("game", HDMI, audio.graph)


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
    bus.call.return_value.body = ["{}"]
    assert dc._call("GetStatus") == "{}"
    msg = bus.call.await_args.args[0]
    assert msg.interface == dc.constants.DBUS_STATUS_INTERFACE_NAME
    assert msg.path == dc.constants.DBUS_STATUS_OBJECT_PATH
    assert bus.disconnect.call_count == 3


def test_graph_unavailable_once_does_not_redirect_automatic_output(audio, monkeypatch):
    _link(audio.graph, dc.pw.SONAR_OUTPUT_NODE, BT)
    snapshots = iter([audio.graph, None, audio.graph])
    monkeypatch.setattr(dc.pw, "pw_dump_or_none", lambda: next(snapshots))
    assert dc.cycle_device("output", [BT, HEADSET]) == "Arctis"
    assert audio.settings["general"]["external_output_device"] == HEADSET


def test_output_rollback_respects_new_gui_choice(audio, monkeypatch):
    settings = audio.settings["general"]
    settings["external_output_device"] = "Screen"
    original = dc._call

    def call(method, *args):
        if method == "ApplyChannelOutputs" and settings["external_output_device"] == BT:
            settings["external_output_device"] = HEADSET
        return original(method, *args)

    monkeypatch.setattr(dc, "_call", call)
    with pytest.raises(dc.RemoteError):
        dc.cycle_device("output", [HDMI, BT])
    assert settings["external_output_device"] == HEADSET


def test_failed_auto_output_switch_keeps_actual_device(audio, monkeypatch):
    # HDMI just came online while a different device was still playing.
    settings = audio.settings["general"]
    settings["external_output_device"] = None
    _link(audio.graph, dc.pw.SONAR_OUTPUT_NODE, BT)
    original = dc._call

    def call(method, *args):
        if method == "ApplyChannelOutputs" and settings["external_output_device"] == HEADSET:
            return True  # daemon acknowledges the pass but the new link failed
        return original(method, *args)

    monkeypatch.setattr(dc, "_call", call)
    with pytest.raises(dc.RemoteError):
        dc.cycle_device("output", [BT, HEADSET])
    assert settings["external_output_device"] is None
    assert dc.pw.loopback_link_target(dc.pw.SONAR_OUTPUT_NODE, audio.graph) == BT


def test_stereo_link_requires_both_channels_on_each_stage(audio):
    graph = audio.graph
    playback = "effect_output.sonar-chat-eq"
    _link(graph, playback, BT)
    left = graph[-1]["info"]["props"]
    play, sink = left["link.output.node"], left["link.input.node"]
    left.update({"link.output.port": 100, "link.input.port": 200})
    for node, direction, base in ((play, "out", 100), (sink, "in", 200)):
        for i, channel in enumerate(("FL", "FR")):
            graph.append({"type": "PipeWire:Interface:Port", "id": base + i, "info": {
                "props": {"node.id": node, "port.direction": direction, "audio.channel": channel}}})
    assert not dc._linked_to("chat", BT, graph)
    right = {**left, "link.output.port": 101, "link.input.port": 201}
    graph.append({"type": "PipeWire:Interface:Link", "info": {"props": right}})
    assert dc._linked_to("chat", BT, graph)
    right["link.input.port"] = 200
    assert not dc._linked_to("chat", BT, graph)


def test_daemon_guard_does_not_replace_a_newer_pick(tmp_path, monkeypatch):
    from arctis_sound_manager import settings
    from arctis_sound_manager.dbus_service import ArctisManagerDbusSettingsService as Service

    monkeypatch.setattr(settings, "SETTINGS_FOLDER", tmp_path)
    gs = settings.GeneralSettings(micro_input_source=DESK)
    service = Service(SimpleNamespace(general_settings=gs))

    def restore(*args):
        return asyncio.run(Service.restore_device_setting.__wrapped__(*args))

    msg = json.dumps({"expected": MIC, "previous": "__auto__"})
    assert not restore(service, "micro_input_source", msg)
    assert gs.micro_input_source == DESK
    assert not restore(service, "theme", msg)
    assert not restore(service, "micro_input_source", json.dumps({"expected": DESK, "previous": 1}))
    assert restore(service, "micro_input_source",
                   json.dumps({"expected": DESK, "previous": MIC}))
    assert gs.micro_input_source == MIC
    assert settings.GeneralSettings.read_from_file().micro_input_source == MIC


def test_unverifiable_link_without_port_metadata_is_not_a_success(audio):
    _link(audio.graph, "effect_output.sonar-chat-eq", BT)
    graph = [row for row in audio.graph if not row["type"].endswith(":Port")]
    graph[-1]["info"]["props"].pop("link.output.port", None)
    graph[-1]["info"]["props"].pop("link.input.port", None)
    assert not dc._linked_to("chat", BT, graph)


@pytest.mark.parametrize("undo", [False, True])
def test_mic_shortcut_preserves_gui_theme(monkeypatch, tmp_path, undo):
    from arctis_sound_manager import settings
    from arctis_sound_manager.dbus_service import ArctisManagerDbusSettingsService as Service

    monkeypatch.setattr(settings, "SETTINGS_FOLDER", tmp_path)
    gs = settings.GeneralSettings(micro_input_source=MIC)
    gs.write_to_file()
    service = Service(SimpleNamespace(general_settings=gs, oled_manager=None))
    if undo:
        assert Service.set_setting.__wrapped__(service, "micro_input_source", json.dumps(DESK))
    gui = settings.GeneralSettings.read_from_file()
    gui.theme = "aurora"
    gui.write_to_file()
    if undo:
        request = json.dumps({"expected": DESK, "previous": MIC})
        assert asyncio.run(Service.restore_device_setting.__wrapped__(
            service, "micro_input_source", request))
    else:
        assert Service.set_setting.__wrapped__(service, "micro_input_source", json.dumps(DESK))
    saved = settings.GeneralSettings.read_from_file()
    assert saved.theme == "aurora"
    assert saved.micro_input_source == (MIC if undo else DESK)


def test_automatic_restore_rejects_a_virtual_channel(audio, monkeypatch, tmp_path):
    from arctis_sound_manager import external_output, sonar_to_pipewire as sonar

    monkeypatch.setattr(sonar, "_CONF_DIR", tmp_path)
    monkeypatch.setattr(sonar, "_read_external_output_setting", lambda: "")
    monkeypatch.setattr(external_output, "load_output_passthrough", lambda: False)
    monkeypatch.setattr(sonar, "_regenerate_eq_conf", Mock())
    monkeypatch.setattr(dc.pw, "retarget_output", Mock())
    for sink in audio.sinks:
        sink.channel_count = 2
    sonar.restore_automatic_output("Arctis_Game")
    dc.pw.retarget_output.assert_not_called()
    sonar._regenerate_eq_conf.assert_not_called()
    sonar.restore_automatic_output(BT)
    dc.pw.retarget_output.assert_called_once_with(BT)


def test_objects_listed_without_their_info_are_ignored(audio):
    _link(audio.graph, "effect_output.sonar-chat-eq", HDMI)
    audio.graph += [{"id": 900, "type": "PipeWire:Interface:Link"},
                    {"id": 901, "type": "PipeWire:Interface:Node"}]

    assert dc._linked_to("chat", HDMI, audio.graph)
    assert dc._mic_source(audio.graph, "effect_input.sonar-micro-eq") == MIC
