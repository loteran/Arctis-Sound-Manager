"""Output passthrough, stuck passthrough sinks, device identity, card profiles."""
from types import SimpleNamespace

import pytest

from arctis_sound_manager import external_output as eo
from arctis_sound_manager.pw_utils import (device_identity, resolve_device_name)
from arctis_sound_manager.scripts import video_router as vr

HDMI = "alsa_output.pci-0000_09_00.1.hdmi-stereo"
HDMI71 = "alsa_output.pci-0000_09_00.1.hdmi-surround-71"


def _sink(name, nick="", **props):
    return SimpleNamespace(name=name, proplist={"node.nick": nick, **props}, index=1)


# ── identity ────────────────────────────────────────────────────────────────

def test_identity_survives_profile_change():
    assert device_identity(HDMI) == device_identity(HDMI71)
    assert device_identity(HDMI) == device_identity("alsa_output.pci-0000_09_00.1.hdmi-surround71")


def test_identity_keeps_other_connectors_apart():
    assert device_identity(HDMI) != device_identity(HDMI + "-extra1")
    assert device_identity("Arctis_Game") is None


def test_resolve_prefers_exact_then_nick_then_identity():
    cands = [(HDMI71, "Q95A")]
    assert resolve_device_name(HDMI, cands) == HDMI71
    assert resolve_device_name("Q95A", cands) == HDMI71
    assert resolve_device_name(HDMI71, cands) == HDMI71
    assert resolve_device_name("Arctis_Game", cands) is None
    # a different connector is not the same device
    assert resolve_device_name(HDMI + "-extra1", cands) is None


def test_resolve_ambiguous_answers_none():
    cands = [(HDMI71, ""), ("alsa_output.pci-0000_09_00.1.hdmi-surround71", "")]
    assert resolve_device_name(HDMI, cands) is None


def test_router_pin_follows_profile_and_is_not_pruned():
    sinks = [_sink(HDMI71, "Q95A")]
    assert vr._resolve_pin(HDMI, sinks) == HDMI71
    assert vr._resolve_pin("Arctis_Game", sinks) == "Arctis_Game"
    assert vr._resolve_pin(None, sinks) is None
    pruned, dropped = vr._prune_dead_overrides({"SMPlayer": HDMI}, {HDMI71})
    assert dropped == [] and pruned == {"SMPlayer": HDMI}


def test_live_channel_sinks_resolves_renamed_device(tmp_path, monkeypatch):
    f = tmp_path / "out.json"
    f.write_text('{"game": "%s"}' % HDMI)
    monkeypatch.setattr(vr, "CHANNEL_OUTPUTS_FILE", f)
    assert vr.live_channel_sinks({HDMI71}) == {"Arctis_Game"}


# ── pick sink ───────────────────────────────────────────────────────────────

def test_pick_external_sink_by_nick_name_and_renamed():
    s = _sink(HDMI71, "Q95A")
    assert eo.pick_external_sink([s], "Q95A") is s
    assert eo.pick_external_sink([s], HDMI71) is s
    assert eo.pick_external_sink([s], HDMI) is s          # old name, new profile
    assert eo.pick_external_sink([s], "Other") is None
    assert eo.pick_external_sink([s], "") is s            # auto-detect
    hs = _sink("alsa_output.usb-SteelSeries_Arctis", **{"device.vendor.id": "0x1038"})
    assert eo.pick_external_sink([hs], "") is None


def test_passthrough_flag_and_sink(tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    s = _sink(HDMI, "Q95A")
    assert eo.passthrough_sink_name([s]) is None
    eo.save_output_passthrough(True)
    monkeypatch.setattr(eo, "read_external_output_setting", lambda: "Q95A")
    assert eo.load_output_passthrough() is True
    assert eo.passthrough_sink_name([s]) == HDMI
    assert eo.passthrough_sink_name([]) is None            # TV off


# ── router: which sink a stream belongs on ──────────────────────────────────

@pytest.fixture(autouse=True)
def _clean_moved():
    vr._passthrough_moved.clear()
    yield
    vr._passthrough_moved.clear()


def test_on_moves_output_streams_to_device():
    f = vr._output_passthrough_target
    assert f("a", vr.OUTPUT_EQ_SINK, "Arctis_Game", True, HDMI) == HDMI    # pinned
    assert f("b", None, vr.OUTPUT_EQ_SINK, True, HDMI) == HDMI              # sitting
    assert f("c", None, None, True, HDMI, hinted=True) == HDMI              # encoded-only
    assert f("d", None, "Arctis_Game", True, HDMI) is None                  # untouched
    assert f("e", "Arctis_Media", vr.OUTPUT_EQ_SINK, True, HDMI) == "Arctis_Media"


def test_on_keeps_moved_stream_on_device_but_not_foreign_ones():
    f = vr._output_passthrough_target
    assert f("k", None, HDMI, True, HDMI) is None       # nobody put it there
    f("k", None, vr.OUTPUT_EQ_SINK, True, HDMI)
    assert f("k", None, HDMI, True, HDMI) == HDMI       # ours: no adoption


def test_on_with_device_absent_leaves_streams_on_eq():
    assert vr._output_passthrough_target("a", None, vr.OUTPUT_EQ_SINK, True, None) is None


def test_off_returns_moved_streams_to_eq():
    f = vr._output_passthrough_target
    f("k", None, vr.OUTPUT_EQ_SINK, True, HDMI)
    assert f("k", None, HDMI, False, None) == vr.OUTPUT_EQ_SINK
    # the user moved it elsewhere meanwhile: forgotten, not dragged back
    f("j", None, vr.OUTPUT_EQ_SINK, True, HDMI)
    assert f("j", None, "Arctis_Chat", False, None) is None
    assert "j" not in vr._passthrough_moved


def test_on_stream_not_read_as_manual_move_nor_saved():
    # an Output EQ placement is never saved as an override (nothing to remember)
    assert vr._override_target(vr.OUTPUT_EQ_SINK) is None


# ── stuck sinks ─────────────────────────────────────────────────────────────

def _graph(mode="passthrough", linked_from=None, position=("FL", "FR", "FC", "LFE", "RL", "RR", "SL", "SR")):
    data = [
        {"id": 50, "type": "PipeWire:Interface:Node", "info": {
            "props": {"media.class": "Audio/Sink", "node.name": HDMI, "audio.position": "FL,FR"},
            "params": {
                "PortConfig": [{"direction": "Input", "mode": mode}],
                "EnumPortConfig": [
                    {"direction": "Input", "mode": "passthrough"},
                    {"direction": "Input", "mode": "dsp",
                     "format": {"rate": 48000, "position": list(position)}}],
            }}},
        {"id": 60, "type": "PipeWire:Interface:Node", "info": {
            "props": {"media.class": "Stream/Output/Audio", "node.name": "mpv"}}},
        {"id": 61, "type": "PipeWire:Interface:Node", "info": {
            "props": {"media.class": "Stream/Output/Audio",
                      "node.name": "effect_output.sonar-output-eq"}}},
    ]
    if linked_from:
        data.append({"id": 90, "type": "PipeWire:Interface:Link",
                     "info": {"output-node-id": linked_from, "input-node-id": 50}})
    return data


def test_state_classification():
    assert eo.passthrough_state(_graph(), HDMI) == "stuck"
    assert eo.passthrough_state(_graph(linked_from=61), HDMI) == "stuck"   # ASM only
    assert eo.passthrough_state(_graph(linked_from=60), HDMI) == "active"  # mpv
    assert eo.passthrough_state(_graph(mode="dsp"), HDMI) == "none"
    assert eo.passthrough_state(_graph(), "gone") == "none"


def test_reset_plays_silence_through_wireplumber_once_with_backoff(monkeypatch):
    calls = []
    monkeypatch.setattr(eo, "_pw_run", lambda argv, **k: calls.append((argv, k)))
    eo._reset_state.clear()
    t = [1000.0]
    monkeypatch.setattr(eo.time, "monotonic", lambda: t[0])
    assert eo.reset_stuck_sinks(_graph(), {HDMI}) == 1
    argv, kw = calls[0]
    assert argv[:4] == ["pw-cat", "-p", "--raw", "--target"] and argv[4] == HDMI
    assert argv[-1] == "-" and len(kw["input"]) == 19200 and kw["timeout"] == 3
    t[0] += 5
    assert eo.reset_stuck_sinks(_graph(), {HDMI}) == 0   # inside the pause
    t[0] += 30
    assert eo.reset_stuck_sinks(_graph(), {HDMI}) == 1
    t[0] += 30
    assert eo.reset_stuck_sinks(_graph(), {HDMI}) == 0   # the pause grew
    assert eo.reset_stuck_sinks(_graph(mode="dsp"), {HDMI}) == 0
    assert HDMI not in eo._reset_state                    # recovered: forgotten


def test_reset_never_touches_an_active_bitstream(monkeypatch):
    calls = []
    monkeypatch.setattr(eo, "_pw_run", lambda argv, **k: calls.append(argv))
    assert eo.reset_stuck_sinks(_graph(linked_from=60), {HDMI}) == 0
    assert calls == []


def test_destroy_links_from_node(monkeypatch):
    calls = []
    monkeypatch.setattr(eo, "_pw_run", lambda argv, **k: calls.append(argv))
    data = _graph(linked_from=61)
    assert eo.destroy_links_from(data, "effect_output.sonar-output-eq") == 1
    assert calls == [["pw-cli", "destroy", "90"]]


# ── card profiles ───────────────────────────────────────────────────────────

def test_profile_channels():
    assert eo.profile_channels("output:hdmi-stereo") == 2
    assert eo.profile_channels("output:hdmi-surround") == 6
    assert eo.profile_channels("output:hdmi-surround71") == 8
    assert eo.profile_channels("output:analog-surround-71+input:analog-stereo") == 8
    assert eo.profile_channels("off") is None


def test_pick_wider_profile():
    profs = [("off", True), ("output:hdmi-stereo", True), ("output:hdmi-surround", True),
             ("output:hdmi-surround71", True), ("output:hdmi-surround71-extra1", True),
             ("pro-audio", True)]
    assert eo.pick_wider_profile(profs, "output:hdmi-stereo") == "output:hdmi-surround71"
    assert eo.pick_wider_profile(profs, "output:hdmi-surround71") is None
    # unavailable profiles (no ELD for it) are never chosen
    profs[3] = ("output:hdmi-surround71", False)
    assert eo.pick_wider_profile(profs, "output:hdmi-stereo") == "output:hdmi-surround"
    # S/PDIF encoders and other connectors are never a "wider" layout
    assert eo.pick_wider_profile([("output:iec958-ac3-surround-51", True)],
                                 "output:iec958-stereo") is None


class _Card:
    def __init__(self, name, active, profiles, vendor="", index=7):
        self.name, self.index = name, index
        self.proplist = {"device.vendor.id": vendor}
        self.profile_active = SimpleNamespace(name=active)
        self.profile_list = [SimpleNamespace(name=n, available=a) for n, a in profiles]
        self.port_list = []


class _Pulse:
    def __init__(self, sinks, cards):
        self._s, self._c, self.set = sinks, cards, []

    def sink_list(self): return self._s
    def card_list(self): return self._c
    def card_profile_set(self, card, name): self.set.append((card.name, name))


def _tv(card_vendor=""):
    sink = _sink(HDMI, "Q95A")
    sink.card = 7
    card = _Card("alsa_card.pci-0000_09_00.1", "output:hdmi-stereo",
                 [("output:hdmi-stereo", 1), ("output:hdmi-surround71", 1)], card_vendor)
    return sink, card


def test_widen_switches_once_and_skips_arctis_and_bitstream():
    eo._profile_attempts.clear()
    sink, card = _tv()
    p = _Pulse([sink], [card])
    assert eo.widen_card_profiles(p, ["Q95A"]) == [(HDMI, "output:hdmi-surround71")]
    assert p.set == [("alsa_card.pci-0000_09_00.1", "output:hdmi-surround71")]
    # the user puts it back by hand: not undone
    assert eo.widen_card_profiles(p, ["Q95A"]) == []

    eo._profile_attempts.clear()
    sink, card = _tv("0x1038")
    assert eo.widen_card_profiles(_Pulse([sink], [card]), ["Q95A"]) == []

    sink, card = _tv()
    assert eo.widen_card_profiles(_Pulse([sink], [card]), ["Q95A"],
                                  data=_graph(linked_from=60)) == []


def test_setting_defaults_on_and_is_declared():
    from arctis_sound_manager.settings import GeneralSettings
    assert GeneralSettings().external_max_channels is True
    assert any(c.name == "external_max_channels" for c in GeneralSettings.settings_config)


# ── the Output hop ──────────────────────────────────────────────────────────

def _hop_env(monkeypatch, tmp_path, passthrough, data):
    from arctis_sound_manager import pw_utils
    from arctis_sound_manager import sonar_to_pipewire as stp
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    if passthrough:
        eo.save_output_passthrough(True)
    linked = []
    monkeypatch.setattr(pw_utils, "ensure_loopback_link",
                        lambda a, b, data=None, outcome=None: linked.append((a, b)) or True)
    monkeypatch.setattr(stp, "_get_configured_external_output", lambda: HDMI)
    monkeypatch.setattr(stp, "channel_destination", lambda c, d=None: "")
    monkeypatch.setattr(stp, "_get_physical_out_game", lambda: "")
    monkeypatch.setattr(stp, "_get_physical_out_chat", lambda: "")
    monkeypatch.setattr(stp, "spatial_channels", lambda: ())
    destroyed = []
    monkeypatch.setattr(eo, "_pw_run", lambda argv, **k: destroyed.append(argv))
    return stp, linked, destroyed


def test_passthrough_has_no_output_hop_and_cuts_the_old_link(monkeypatch, tmp_path):
    data = _graph(mode="dsp", linked_from=61)
    data[0]["info"]["props"]["node.name"] = HDMI
    stp, linked, destroyed = _hop_env(monkeypatch, tmp_path, True, data)
    assert stp.ensure_physical_output_links(data) == {}      # no hop, so no fail tick
    assert linked == []
    assert ["pw-cli", "destroy", "90"] in destroyed


def test_without_passthrough_the_hop_is_kept(monkeypatch, tmp_path):
    data = _graph(mode="dsp")
    stp, linked, _ = _hop_env(monkeypatch, tmp_path, False, data)
    assert stp.ensure_physical_output_links(data) == {"output": True}
    assert linked == [("effect_output.sonar-output-eq", HDMI)]


def test_active_bitstream_is_not_a_failed_hop(monkeypatch, tmp_path):
    data = _graph(linked_from=60)
    stp, linked, destroyed = _hop_env(monkeypatch, tmp_path, False, data)
    assert stp.ensure_physical_output_links(data) == {}
    assert linked == [] and destroyed == []


def test_stuck_sink_is_reset_by_the_watchdog_path(monkeypatch, tmp_path):
    data = _graph()
    stp, linked, ran = _hop_env(monkeypatch, tmp_path, False, data)
    eo._reset_state.clear()
    assert stp.ensure_physical_output_links(data) == {}
    assert ran and ran[0][:4] == ["pw-cat", "-p", "--raw", "--target"]


def test_new_strings_exist_in_en_ini():
    from pathlib import Path
    import arctis_sound_manager
    ini = (Path(arctis_sound_manager.__file__).parent / "lang" / "en.ini").read_text()
    assert "external_max_channels =" in ini
    assert "bitstream" in ini.split("output_passthrough_hint =")[1].split("\n")[0]


def test_passthrough_follows_the_device_only_for_streams_still_on_our_route():
    choose = vr._output_passthrough_target
    other = "bluez_output.earbuds.1"
    for key in ("ours", "manual", "pinned"):
        assert choose(key, None, vr.OUTPUT_EQ_SINK, True, HDMI) == HDMI
    assert choose("ours", None, HDMI, True, other) == other
    assert choose("ours", None, other, False, None) == vr.OUTPUT_EQ_SINK
    assert choose("manual", None, "Arctis_Chat", True, other) is None
    assert choose("pinned", "Arctis_Game", HDMI, True, other) == "Arctis_Game"
    assert choose("unrelated", None, HDMI, True, other) is None


@pytest.mark.parametrize("device", [None, "bluez_output.earbuds.1"])
def test_unlinked_native_output_can_be_retargeted_during_pause(device):
    choose = vr._output_passthrough_target
    key = ("pw", 123, "movie", "4")
    assert choose(key, None, vr.OUTPUT_EQ_SINK, True, HDMI) == HDMI
    assert choose(key, None, None, device is not None, device) == (device or vr.OUTPUT_EQ_SINK)


@pytest.mark.parametrize("reuse_between_ticks", [False, True])
def test_passthrough_tracks_each_stream_across_ticks(monkeypatch, reuse_between_ticks):
    """Same app, including overlapping PA and native IDs, plus unrelated audio."""
    from tests.test_video_router import _FakePulse, _FakeSink, _FakeSinkInput

    eq = _FakeSink(1, vr.OUTPUT_EQ_SINK)
    tv = _FakeSink(2, HDMI)
    bt = _FakeSink(3, "bluez_output.earbuds.1")
    app = "Movie Player"
    pa = [_FakeSinkInput(i, sink=1 if i in (7, 8) else 2,
                         proplist={"application.name": app}) for i in (7, 8, 9)]
    pulse = _FakePulse([eq, tv, bt], pa, default_sink_name=tv.name)
    native = [{"id": i, "app_name": app, "props": {},
               "sink_name": eq.name if i in (8, 9) else tv.name} for i in (7, 8, 9)]

    def move_native(stream_id, target):
        next(s for s in native if s["id"] == stream_id)["sink_name"] = target
        return True

    for attr in ("_pa_placed", "_native_placed", "_native_targeted", "_pending_moves",
                 "_move_times", "_last_channel"):
        monkeypatch.setattr(vr, attr, {})
    monkeypatch.setattr(vr, "_pa_seen_streams", set())
    monkeypatch.setattr(vr, "NATIVE_INTERVAL", 0)
    monkeypatch.setattr(vr, "_last_native_check", 0)
    monkeypatch.setattr(vr, "get_headset_power", lambda: vr.HeadsetPower.ON)
    monkeypatch.setattr(vr, "get_native_streams", lambda: native)
    monkeypatch.setattr(vr, "move_native_stream", move_native)
    monkeypatch.setattr(vr, "_route_capture_streams", lambda *_: None)
    monkeypatch.setattr(vr, "load_overrides", lambda: {})
    monkeypatch.setattr(vr, "save_overrides", lambda _: pytest.fail("unexpected pin"))

    def tick(device):
        monkeypatch.setattr(vr, "load_output_passthrough", lambda: device is not None)
        monkeypatch.setattr(vr, "passthrough_sink_name", lambda _: device.name)
        vr._process_tick(pulse)
        assert not vr._pending_moves

    tick(tv)
    assert [s.sink for s in pa] == [2, 2, 2]
    assert [s["sink_name"] for s in native] == [HDMI, HDMI, HDMI]
    # A paused native player can lose its links without losing its stream.
    native[1]["sink_name"] = None
    tick(tv)
    assert native[1]["sink_name"] is None  # no redundant target request
    native[1]["sink_name"] = HDMI
    for device in (bt, bt, None):
        tick(device)
        target = device or eq
        assert [s.sink for s in pa] == [target.index, target.index, 2]
        assert [s["sink_name"] for s in native] == [HDMI, target.name, target.name]

    # A new stream reusing a vanished stream's id is not ours.
    tick(tv)
    pa.clear()
    native.clear()
    if not reuse_between_ticks:
        tick(tv)
    props = {"object.serial": "200"} if reuse_between_ticks else {}
    pa.append(_FakeSinkInput(7, sink=2, proplist={"application.name": app, **props}))
    native.append({"id": 8, "app_name": app, "props": props, "sink_name": HDMI})
    tick(bt)
    assert pa[0].sink == 2 and native[0]["sink_name"] == HDMI
