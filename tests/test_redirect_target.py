# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later
"""Headset off: the sound goes where the user chose, never to a random sink.

What happened on the maintainer's machine: the disconnect device was saved as
"HDMI 0" — the nick the TV's HDMI sink carries when PipeWire creates it with
the TV off. With the TV on the same sink is nicked "Q95A", so the redirect
logged "Sink HDMI 0 not found" and did nothing. Quitting the tray then
restored a default captured hours earlier (the motherboard S/PDIF jack,
nothing plugged in), and the router moved every stream on an Arctis channel to
that default: no sound on the TV.
"""
from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from arctis_sound_manager import redirect_target as rt

HDMI_71 = "alsa_output.pci-0000_09_00.1.hdmi-surround71"
HDMI_ST = "alsa_output.pci-0000_09_00.1.hdmi-stereo"
SPDIF = "alsa_output.pci-0000_0b_00.4.iec958-stereo"
HEADSET = "alsa_output.usb-SteelSeries_Arctis_Nova_Pro_Wireless-00.analog-stereo"


def _sink(name, nick="", index=0, vendor="", priority=0):
    return SimpleNamespace(name=name, index=index, description=name, proplist={
        "node.name": name, "node.nick": nick,
        "device.vendor.id": vendor, "device.priority": str(priority)})


def _graph():
    return [
        _sink(HDMI_71, "Q95A", 1, priority=700),
        _sink(SPDIF, "ALC892 Digital", 2, priority=900),
        _sink(HEADSET, "Arctis Nova Pro Wireless", 3, vendor="0x1038", priority=1000),
        _sink("Arctis_Media", "", 4),
    ]


# ── the pure resolver ───────────────────────────────────────────────────────

def test_the_saved_nick_is_used_when_it_matches():
    t = rt.resolve_redirect_target(device="Q95A", sinks=_graph())
    assert t == rt.RedirectTarget(HDMI_71, rt.SOURCE_DEVICE)
    assert t.is_users_choice


def test_a_stale_nick_falls_back_on_the_remembered_node():
    t = rt.resolve_redirect_target(device="HDMI 0", sinks=_graph(),
                                   remembered_node=HDMI_71, remembered_for="HDMI 0")
    assert t == rt.RedirectTarget(HDMI_71, rt.SOURCE_REMEMBERED)


def test_the_remembered_node_survives_a_card_profile_switch():
    """Remembered under hdmi-stereo, the card now on hdmi-surround71."""
    t = rt.resolve_redirect_target(device="HDMI 0", sinks=_graph(),
                                   remembered_node=HDMI_ST, remembered_for="HDMI 0")
    assert t == rt.RedirectTarget(HDMI_71, rt.SOURCE_REMEMBERED)


def test_a_node_remembered_for_another_device_is_ignored():
    t = rt.resolve_redirect_target(device="HDMI 0", sinks=_graph(),
                                   remembered_node=HDMI_71, remembered_for="Speakers",
                                   external_device="")
    assert t.source == rt.SOURCE_AUTO


def test_an_unresolved_device_falls_back_on_the_output_channels_device():
    """The case that silenced the TV: never "do nothing", never S/PDIF."""
    t = rt.resolve_redirect_target(device="HDMI 0", sinks=_graph(), external_device="Q95A")
    assert t == rt.RedirectTarget(HDMI_71, rt.SOURCE_OUTPUT)
    assert not t.is_users_choice


def test_an_output_device_that_is_the_headset_is_not_a_fallback():
    t = rt.resolve_redirect_target(device="HDMI 0", sinks=_graph(),
                                   external_device="Arctis Nova Pro Wireless")
    assert t == rt.RedirectTarget(SPDIF, rt.SOURCE_AUTO)


def test_the_last_resort_never_picks_the_headset_or_asm_sinks():
    sinks = [_sink(HEADSET, "Arctis", vendor="0x1038", priority=5000),
             _sink("Arctis_Media"), _sink("effect_input.sonar-output-eq")]
    assert rt.resolve_redirect_target(device="HDMI 0", sinks=sinks) == rt.RedirectTarget(None)


def test_resolve_for_settings_reads_a_dict_or_an_object():
    d = {"redirect_audio_on_disconnect_device": "HDMI 0", "external_output_device": "Q95A"}
    assert rt.resolve_for_settings(d, _graph()).sink == HDMI_71
    o = SimpleNamespace(**d)
    assert rt.resolve_for_settings(o, _graph()).sink == HDMI_71


def test_read_redirect_settings_from_the_file(tmp_path, monkeypatch):
    from arctis_sound_manager import settings as settings_mod
    monkeypatch.setattr(settings_mod, "SETTINGS_FOLDER", tmp_path)
    assert rt.read_redirect_settings() == {}
    (tmp_path / "general_settings.yaml").write_text(
        "redirect_audio_on_disconnect: true\n"
        "redirect_audio_on_disconnect_device: HDMI 0\n"
        "external_output_device: Q95A\ntheme: x\n")
    got = rt.read_redirect_settings()
    assert got["redirect_audio_on_disconnect"] is True
    assert got["external_output_device"] == "Q95A"
    assert "theme" not in got


# ── PulseAudioManager.redirect_audio finds a renamed sink ───────────────────

def test_redirect_audio_follows_a_profile_switch():
    from arctis_sound_manager.pactl import PulseAudioManager
    found = PulseAudioManager._find_redirect_sink(_graph(), HDMI_ST)
    assert found.name == HDMI_71


def test_redirect_audio_still_takes_the_first_of_a_shared_nick():
    from arctis_sound_manager.pactl import PulseAudioManager
    sinks = [_sink("a.one", "USB Audio"), _sink("a.two", "USB Audio")]
    assert PulseAudioManager._find_redirect_sink(sinks, "USB Audio").name == "a.one"


# ── the daemon ──────────────────────────────────────────────────────────────

def _engine(*, device="HDMI 0", external="Q95A", default="Arctis_Media", sinks=None):
    from arctis_sound_manager.core import CoreEngine
    engine = CoreEngine.__new__(CoreEngine)
    engine.logger = MagicMock()
    engine.general_settings = SimpleNamespace(
        redirect_audio_on_disconnect=True,
        redirect_audio_on_disconnect_device=device,
        redirect_audio_on_disconnect_node=None,
        redirect_audio_on_disconnect_node_for=None,
        external_output_device=external)
    pa = MagicMock()
    pa.sink_list_wrapper.return_value = _graph() if sinks is None else sinks
    pa.get_default_device.return_value = _sink(default)
    engine.pa_audio_manager = pa
    return engine, pa


def test_disconnect_with_a_stale_device_goes_to_the_output_device_and_says_so():
    engine, pa = _engine()
    engine.redirect_audio_on_disconnect()
    pa.redirect_audio.assert_called_once_with(HDMI_71)
    assert engine.logger.warning.call_count == 1
    assert "HDMI 0" in engine.logger.warning.call_args.args[1]
    # Said once per device, not on every disconnect.
    engine.redirect_audio_on_disconnect()
    assert engine.logger.warning.call_count == 1


def test_disconnect_with_nothing_in_the_graph_keeps_the_saved_name_for_the_retries():
    engine, pa = _engine(sinks=[])
    engine.redirect_audio_on_disconnect()
    pa.redirect_audio.assert_called_once_with("HDMI 0")


def test_a_resolved_device_is_remembered_by_node_name(tmp_path, monkeypatch):
    from arctis_sound_manager import settings as settings_mod
    from arctis_sound_manager.settings import GeneralSettings
    monkeypatch.setattr(settings_mod, "SETTINGS_FOLDER", tmp_path)
    gs = GeneralSettings()
    gs.redirect_audio_on_disconnect = True
    gs.redirect_audio_on_disconnect_device = "Q95A"
    gs.write_to_file()

    engine, pa = _engine(device="Q95A")
    engine.general_settings = gs
    engine.redirect_audio_on_disconnect()

    pa.redirect_audio.assert_called_once_with(HDMI_71)
    on_disk = GeneralSettings.read_from_file()
    assert on_disk.redirect_audio_on_disconnect_node == HDMI_71
    assert on_disk.redirect_audio_on_disconnect_node_for == "Q95A"


def test_nothing_is_remembered_over_a_device_changed_meanwhile(tmp_path, monkeypatch):
    from arctis_sound_manager import settings as settings_mod
    from arctis_sound_manager.settings import GeneralSettings
    monkeypatch.setattr(settings_mod, "SETTINGS_FOLDER", tmp_path)
    gs = GeneralSettings()
    gs.redirect_audio_on_disconnect_device = "Speakers"
    gs.write_to_file()

    engine, _ = _engine(device="Q95A")
    engine.remember_disconnect_node(_graph())
    assert GeneralSettings.read_from_file().redirect_audio_on_disconnect_node is None


def test_an_off_headset_at_start_moves_the_default_off_a_sink_nobody_chose():
    engine, pa = _engine(default=SPDIF)
    engine.redirect_audio_on_disconnect(at_start=True)
    pa.redirect_audio.assert_called_once_with(HDMI_71)


def test_a_later_disconnect_leaves_an_output_chosen_by_hand():
    engine, pa = _engine(default=SPDIF)
    engine.redirect_audio_on_disconnect()
    pa.redirect_audio.assert_not_called()


def test_the_first_offline_redirect_of_a_run_is_the_start_one(monkeypatch):
    from arctis_sound_manager import core_redirect
    from arctis_sound_manager.core import CoreEngine
    timers = []

    class _Timer:
        def __init__(self, delay, fn):
            self.fn = fn
            self.daemon = False
            timers.append(self)

        def start(self):
            pass

    monkeypatch.setattr(core_redirect.threading, "Timer", _Timer)
    monkeypatch.setattr(core_redirect, "get_queue",
                        lambda: SimpleNamespace(run=lambda fn, timeout=None: fn()))
    engine = CoreEngine.__new__(CoreEngine)
    engine._stopping = False
    engine._offline_redirect_timer = None
    engine._offline_redirect_at_start = True
    engine.is_device_online = MagicMock(return_value=False)
    engine.redirect_audio_on_disconnect = MagicMock()

    engine._schedule_offline_redirect()
    timers[-1].fn()
    engine._schedule_offline_redirect()
    timers[-1].fn()

    assert [c.kwargs for c in engine.redirect_audio_on_disconnect.call_args_list] == [
        {"at_start": True}, {"at_start": False}]


def test_seeing_the_headset_on_disarms_the_start_redirect():
    from arctis_sound_manager.core import CoreEngine
    engine = MagicMock()
    engine._offline_redirect_at_start = True
    engine.device_config.online_status.status_variable = "headset_power_status"
    engine.is_device_online.return_value = True
    CoreEngine.on_device_status_changed(engine, "headset_power_status", 1)
    assert engine._offline_redirect_at_start is False


# ── settings sanity: a notice, never an erase ───────────────────────────────

def test_sanity_reports_but_keeps_a_device_that_matches_nothing():
    from arctis_sound_manager import settings_sanity
    from arctis_sound_manager.settings import GeneralSettings
    gs = GeneralSettings()
    gs.redirect_audio_on_disconnect = True
    gs.redirect_audio_on_disconnect_device = "HDMI 0"
    ids = [(s.name, s.proplist["node.nick"]) for s in _graph()]
    findings = settings_sanity.check(gs, headset_names=set(), connected_device_ids=set(),
                                     available_sinks=set(), sink_ids=ids)
    mine = [f for f in findings if f.key == "redirect_audio_on_disconnect_device"]
    assert len(mine) == 1 and mine[0].action == "kept"
    assert not settings_sanity.apply(gs, mine)
    assert gs.redirect_audio_on_disconnect_device == "HDMI 0"

    gs.redirect_audio_on_disconnect_node, gs.redirect_audio_on_disconnect_node_for = HDMI_ST, "HDMI 0"
    findings = settings_sanity.check(gs, headset_names=set(), connected_device_ids=set(),
                                     available_sinks=set(), sink_ids=ids)
    assert not [f for f in findings if f.key == "redirect_audio_on_disconnect_device"]


# ── the router ──────────────────────────────────────────────────────────────

def _router_tick(settings, default):
    from arctis_sound_manager.power_status import HeadsetPower
    from arctis_sound_manager.scripts import video_router
    sinks = [_sink(HDMI_71, "Q95A", 1), _sink(SPDIF, "ALC892 Digital", 2),
             _sink("Arctis_Media", "", 4)]
    si = SimpleNamespace(index=10, sink=4, proplist={"application.name": "Microsoft Edge"})
    moves = []
    pulse = MagicMock()
    pulse.sink_list.return_value = sinks
    pulse.sink_input_list.return_value = [si]
    pulse.server_info.return_value = SimpleNamespace(default_sink_name=default)
    pulse.sink_input_move.side_effect = lambda i, t: moves.append((i, t))
    with patch.object(video_router, "get_headset_power", return_value=HeadsetPower.OFF), \
         patch.object(video_router, "ensure_card_profile", return_value=False), \
         patch.object(video_router, "live_channel_sinks", return_value=set()), \
         patch.object(video_router, "get_native_streams", return_value=[]), \
         patch.object(rt, "read_redirect_settings", return_value=settings):
        video_router._process_tick(pulse)
    return moves


def test_router_moves_headset_off_streams_to_the_redirect_target_not_the_default():
    moves = _router_tick({"redirect_audio_on_disconnect": True,
                          "redirect_audio_on_disconnect_device": "HDMI 0",
                          "external_output_device": "Q95A"}, default=SPDIF)
    assert moves == [(10, 1)]


def test_router_redirects_even_when_the_default_is_an_arctis_channel():
    moves = _router_tick({"redirect_audio_on_disconnect": True,
                          "redirect_audio_on_disconnect_device": "Q95A"},
                         default="Arctis_Media")
    assert moves == [(10, 1)]


def test_router_keeps_following_the_default_with_the_redirect_off():
    moves = _router_tick({"redirect_audio_on_disconnect": False,
                          "redirect_audio_on_disconnect_device": "Q95A"}, default=SPDIF)
    assert moves == [(10, 2)]


# ── the tray's quit path ────────────────────────────────────────────────────

def _quit(gs, previous=SPDIF):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6")
    from arctis_sound_manager.gui import systray_app
    from arctis_sound_manager.gui.systray_app import QSystrayApp

    class _Tray:
        _stopping = False
        _previous_default_sink = previous
        logger = MagicMock()
        app = MagicMock()

        def is_stopping(self):
            return self._stopping

    pulse = MagicMock()
    pulse.__enter__.return_value.sink_list.return_value = _graph()
    with patch("arctis_sound_manager.settings.GeneralSettings.read_from_file", return_value=gs), \
         patch("pulsectl.Pulse", return_value=pulse), \
         patch.object(systray_app.sc, "stop", return_value=True), \
         patch.object(systray_app.subprocess, "run") as run:
        QSystrayApp.sig_stop(_Tray())
    return [c.args[0] for c in run.call_args_list if c.args and c.args[0][:2] == ["pactl", "set-default-sink"]]


def test_quit_never_restores_a_stale_default_when_the_redirect_is_on():
    from arctis_sound_manager.settings import GeneralSettings
    gs = GeneralSettings()
    gs.redirect_audio_on_disconnect = True
    gs.redirect_audio_on_disconnect_device = "HDMI 0"
    gs.external_output_device = "Q95A"
    assert _quit(gs) == [["pactl", "set-default-sink", HDMI_71]]


def test_quit_restores_the_previous_default_with_the_redirect_off():
    from arctis_sound_manager.settings import GeneralSettings
    gs = GeneralSettings()
    gs.redirect_audio_on_disconnect = False
    assert _quit(gs) == [["pactl", "set-default-sink", SPDIF]]
