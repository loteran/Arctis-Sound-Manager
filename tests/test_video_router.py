# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for video_router — override loading/saving."""

import json
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from arctis_sound_manager.power_status import HeadsetPower
from arctis_sound_manager.pw_utils import app_override_key
from arctis_sound_manager.scripts import video_router
from arctis_sound_manager.scripts.video_router import (
    load_overrides,
    save_overrides,
    _auto_route,
    _is_flapping,
    _move_times,
    _confirm_manual_move,
    _lookup_override,
    _pending_moves,
    _pa_placed,
    _native_placed,
    _process_tick,
)


# ── _auto_route (issue #64: browsers, incl. LibreWolf, must go to Media) ──────

def test_auto_route_librewolf_to_media():
    assert _auto_route("LibreWolf", {}) == "Arctis_Media"


def test_auto_route_firefox_to_media():
    assert _auto_route("Firefox", {}) == "Arctis_Media"


def test_auto_route_game_binary_to_game():
    assert _auto_route("RocketLeague.exe",
                       {"application.process.binary": "wine64-preloader"}) == "Arctis_Game"


def test_auto_route_chat_app_to_chat():
    assert _auto_route("Discord", {}) == "Arctis_Chat"


def test_auto_route_unknown_returns_none():
    assert _auto_route("SomeRandomApp", {}) is None


def _fake_environ(tmp_path, monkeypatch, content: bytes) -> str:
    """Point /proc/<pid>/environ reads at a file holding *content*."""
    import builtins
    env = tmp_path / "environ"
    env.write_bytes(content)
    real_open = builtins.open
    monkeypatch.setattr(
        builtins, "open",
        lambda path, *a, **k: real_open(env if str(path) == "/proc/4242/environ" else path, *a, **k))
    return "4242"


def test_auto_route_native_steam_game_to_game(tmp_path, monkeypatch):
    # Discussion #265: TF2 is a native Linux game, no Wine binary to go by.
    pid = _fake_environ(tmp_path, monkeypatch, b"HOME=/home/u\0SteamGameId=440\0SteamAppId=440\0")
    assert _auto_route("Team Fortress 2", {
        "application.process.binary": "tf_linux64",
        "application.process.id": pid,
    }) == "Arctis_Game"


def test_auto_route_process_not_from_steam_is_untouched(tmp_path, monkeypatch):
    pid = _fake_environ(tmp_path, monkeypatch, b"HOME=/home/u\0SteamGameId=0\0")
    assert _auto_route("SomeRandomApp", {"application.process.id": pid}) is None


def test_auto_route_browser_from_steam_keeps_media(tmp_path, monkeypatch):
    pid = _fake_environ(tmp_path, monkeypatch, b"SteamGameId=440\0")
    assert _auto_route("Firefox", {"application.process.id": pid}) == "Arctis_Media"


def test_auto_route_unreadable_pid_returns_none():
    assert _auto_route("SomeRandomApp", {"application.process.id": "not-a-pid"}) is None


def test_auto_route_retries_after_a_transient_environ_read_failure(tmp_path, monkeypatch):
    """A one-off /proc read failure must not disable Steam detection for good.

    BeamNG.drive (native, AppID 284160) is the real-world reproduction; the
    app and binary names below are arbitrary — any non-wine Steam game takes
    the same path.
    """
    import builtins

    env = tmp_path / "environ"
    env.write_bytes(b"SteamGameId=440\0")
    real_open = builtins.open
    attempts = {"n": 0}

    def flaky_open(path, *args, **kwargs):
        if str(path) == "/proc/4242/environ":
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise OSError(13, "Permission denied")
            return real_open(env, *args, **kwargs)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", flaky_open)
    props = {
        "application.process.binary": "SomeNativeGame.x64",
        "application.process.id": "4242",
    }
    assert _auto_route("SomeNativeGame", props) is None
    assert _auto_route("SomeNativeGame", props) == "Arctis_Game"


def test_load_overrides_missing_file():
    with patch("arctis_sound_manager.scripts.video_router.OVERRIDES_FILE", Path("/nonexistent/path.json")):
        assert load_overrides() == {}


def test_load_overrides_valid_json(tmp_path):
    f = tmp_path / "overrides.json"
    f.write_text(json.dumps({"firefox": "Arctis_Game"}))
    with patch("arctis_sound_manager.scripts.video_router.OVERRIDES_FILE", f):
        result = load_overrides()
    assert result == {"firefox": "Arctis_Game"}


def test_load_overrides_invalid_json(tmp_path):
    f = tmp_path / "overrides.json"
    f.write_text("not valid json{{{")
    with patch("arctis_sound_manager.scripts.video_router.OVERRIDES_FILE", f):
        result = load_overrides()
    assert result == {}


def test_save_overrides_atomic(tmp_path):
    f = tmp_path / "overrides.json"
    overrides = {"mpv": "Arctis_Chat", "vlc": "Arctis_Game"}
    with patch("arctis_sound_manager.scripts.video_router.OVERRIDES_FILE", f):
        save_overrides(overrides)
    assert json.loads(f.read_text()) == overrides
    # tmp file should be cleaned up (replaced)
    assert not (tmp_path / "overrides.tmp").exists()


def test_save_then_load_roundtrip(tmp_path):
    f = tmp_path / "overrides.json"
    data = {"app1": "sink1", "app2": "sink2"}
    with patch("arctis_sound_manager.scripts.video_router.OVERRIDES_FILE", f):
        save_overrides(data)
        loaded = load_overrides()
    assert loaded == data


# ── Anti-flap guard (issue #102) ──────────────────────────────────────────────

def test_is_flapping_under_threshold():
    _move_times.clear()
    assert _is_flapping("mpv", now=0.0) is False
    assert _is_flapping("mpv", now=1.0) is False


def test_is_flapping_at_threshold():
    _move_times.clear()
    _is_flapping("mpv", now=0.0)
    _is_flapping("mpv", now=5.0)
    assert _is_flapping("mpv", now=10.0) is True


def test_is_flapping_window_expiry():
    _move_times.clear()
    _is_flapping("mpv", now=0.0)
    _is_flapping("mpv", now=1.0)
    assert _is_flapping("mpv", now=40.0) is False


def test_is_flapping_per_app_isolation():
    _move_times.clear()
    _is_flapping("mpv", now=0.0)
    _is_flapping("mpv", now=1.0)
    assert _is_flapping("firefox", now=2.0) is False


# ── app_override_key (issue #108: Chromium apps sharing application.name) ─────

def test_app_override_key_generic_name_with_binary_is_composite():
    key1 = app_override_key("Chromium", "vesktop")
    key2 = app_override_key("Chromium", "pear-desktop")
    assert key1 == "Chromium|vesktop"
    assert key2 == "Chromium|pear-desktop"
    assert key1 != key2


def test_app_override_key_generic_name_without_binary_falls_back_to_name():
    assert app_override_key("Chromium", "") == "Chromium"


def test_app_override_key_non_generic_name_is_unaffected():
    assert app_override_key("Discord", "discord") == "Discord"
    assert app_override_key("Firefox", "firefox") == "Firefox"


# ── _lookup_override (issue #108: composite key with legacy fallback) ─────────

def test_lookup_override_prefers_composite_key():
    overrides = {"Chromium|vesktop": "Arctis_Chat", "Chromium": "Arctis_Media"}
    key = app_override_key("Chromium", "vesktop")
    assert _lookup_override(overrides, key, "Chromium") == "Arctis_Chat"


def test_lookup_override_falls_back_to_legacy_name():
    """A legacy override ('Chromium': 'Arctis_Media') written before #108
    still applies to an app with no composite entry of its own yet."""
    overrides = {"Chromium": "Arctis_Media"}
    key = app_override_key("Chromium", "pear-desktop")
    assert _lookup_override(overrides, key, "Chromium") == "Arctis_Media"


def test_lookup_override_two_chromium_apps_are_independent():
    overrides = {
        "Chromium|vesktop": "Arctis_Chat",
        "Chromium|pear-desktop": "Arctis_Media",
    }
    vesktop_key = app_override_key("Chromium", "vesktop")
    pear_key = app_override_key("Chromium", "pear-desktop")
    assert _lookup_override(overrides, vesktop_key, "Chromium") == "Arctis_Chat"
    assert _lookup_override(overrides, pear_key, "Chromium") == "Arctis_Media"


def test_lookup_override_non_generic_app_ignores_other_entries():
    overrides = {"Discord": "Arctis_Chat"}
    assert _lookup_override(overrides, "Discord", "Discord") == "Arctis_Chat"
    assert _lookup_override(overrides, "Firefox", "Firefox") is None


# ── _confirm_manual_move stability gate (issue #102 residual gap) ─────────────
# The anti-flap guard (_FLAP_THRESHOLD=3) only fires on the 3rd distinct
# detected move within the flap window, leaving the first one or two flips
# free to be saved immediately as an override. _confirm_manual_move closes
# that gap: a candidate move is only persisted once it has stayed on the
# same target for _STABILITY_DELAY seconds without being displaced again.

def test_confirm_manual_move_not_saved_immediately():
    _pending_moves.clear()
    _move_times.clear()
    overrides = {}
    result = _confirm_manual_move("mpv", "mpv", "Arctis_Media", overrides, now=0.0)
    assert result is False
    assert overrides == {}
    assert "mpv" in _pending_moves


def test_confirm_manual_move_saved_after_stability_delay(tmp_path):
    _pending_moves.clear()
    _move_times.clear()
    overrides = {}
    f = tmp_path / "overrides.json"
    with patch("arctis_sound_manager.scripts.video_router.OVERRIDES_FILE", f):
        assert _confirm_manual_move("mpv", "mpv", "Arctis_Media", overrides, now=0.0) is False
        assert _confirm_manual_move("mpv", "mpv", "Arctis_Media", overrides, now=2.5) is True
    assert overrides == {"mpv": "Arctis_Media"}
    assert "mpv" not in _pending_moves


def test_confirm_manual_move_not_confirmed_before_delay_elapses(tmp_path):
    _pending_moves.clear()
    _move_times.clear()
    overrides = {}
    f = tmp_path / "overrides.json"
    with patch("arctis_sound_manager.scripts.video_router.OVERRIDES_FILE", f):
        assert _confirm_manual_move("mpv", "mpv", "Arctis_Media", overrides, now=0.0) is False
        # Still well under the 2s stability delay.
        assert _confirm_manual_move("mpv", "mpv", "Arctis_Media", overrides, now=1.0) is False
    assert overrides == {}


def test_confirm_manual_move_single_flip_reverted_does_not_save():
    """A flip immediately re-moved back before it stabilizes must not poison
    routing_overrides.json (issue #102)."""
    _pending_moves.clear()
    _move_times.clear()
    overrides = {}
    assert _confirm_manual_move("mpv", "mpv", "Arctis_Chat", overrides, now=0.0) is False
    # The caller detects the app is back on its baseline sink and drops the
    # stale candidate (mirrors the "no drift this tick" branch in the loop).
    _pending_moves.pop("mpv", None)
    assert overrides == {}
    assert "mpv" not in _pending_moves


def test_confirm_manual_move_new_target_before_stability_replaces_pending():
    _pending_moves.clear()
    _move_times.clear()
    overrides = {}
    assert _confirm_manual_move("mpv", "mpv", "Arctis_Media", overrides, now=0.0) is False
    assert _pending_moves["mpv"][0] == "Arctis_Media"
    assert _confirm_manual_move("mpv", "mpv", "Arctis_Chat", overrides, now=0.5) is False
    assert _pending_moves["mpv"][0] == "Arctis_Chat"
    assert overrides == {}


def test_confirm_manual_move_physical_arctis_ignored_immediately():
    _pending_moves.clear()
    overrides = {}
    result = _confirm_manual_move(
        "mpv", "mpv", "SteelSeries_Arctis_Nova_Pro_Wireless", overrides, now=0.0,
    )
    assert result is True
    assert overrides == {}
    assert "mpv" not in _pending_moves


HW = "alsa_output.usb-SteelSeries_Arctis_Nova_Pro_Omni-00.analog-stereo"
SPEAKERS = "alsa_output.pci-0000_10_00.6.analog-stereo"


def test_move_back_to_headset_drops_an_off_headset_pin(tmp_path):
    """#444: Brave pinned to the speakers, moved back onto the headset from
    the desktop's sound settings. The move is the user's and must undo the
    pin, or the router sends Brave back to the speakers a second later."""
    _pending_moves.clear()
    _move_times.clear()
    overrides = {"Brave": SPEAKERS, "Spotify": "Arctis_Media"}
    f = tmp_path / "overrides.json"
    with patch("arctis_sound_manager.scripts.video_router.OVERRIDES_FILE", f):
        assert _confirm_manual_move("Brave", "Brave", HW, overrides, now=0.0) is False
        assert overrides["Brave"] == SPEAKERS  # not before it is stable
        assert _confirm_manual_move("Brave", "Brave", HW, overrides, now=2.5) is True
    assert overrides == {"Spotify": "Arctis_Media"}
    assert json.loads(f.read_text()) == {"Spotify": "Arctis_Media"}
    assert "Brave" not in _pending_moves


def test_move_back_to_headset_drops_the_legacy_name_key_too(tmp_path):
    _pending_moves.clear()
    _move_times.clear()
    key = app_override_key("Chromium", "brave")
    overrides = {"Chromium": SPEAKERS}
    f = tmp_path / "overrides.json"
    with patch("arctis_sound_manager.scripts.video_router.OVERRIDES_FILE", f):
        assert _confirm_manual_move(key, "Chromium", HW, overrides, now=0.0) is False
        assert _confirm_manual_move(key, "Chromium", HW, overrides, now=2.5) is True
    assert overrides == {}


def test_headset_move_with_a_channel_override_is_still_wireplumber():
    """The original rule stands: an app on a channel that lands on the raw
    headset is WirePlumber restoring, not the user."""
    _pending_moves.clear()
    _move_times.clear()
    overrides = {"Brave": "Arctis_Media"}
    assert _confirm_manual_move("Brave", "Brave", HW, overrides, now=0.0) is True
    assert overrides == {"Brave": "Arctis_Media"}
    assert "Brave" not in _pending_moves


def test_confirm_manual_move_flapping_keeps_existing_override():
    _pending_moves.clear()
    _move_times.clear()
    _is_flapping("firefox", now=0.0)
    _is_flapping("firefox", now=1.0)
    overrides = {"firefox": "Arctis_Game"}
    result = _confirm_manual_move("firefox", "firefox", "Arctis_Chat", overrides, now=2.0)
    assert result is True
    assert overrides == {"firefox": "Arctis_Game"}
    assert "firefox" not in _pending_moves


def test_confirm_manual_move_composite_key_independent_pending():
    """Two apps sharing the generic 'Chromium' name (issue #108) must not
    share a pending-move slot once keyed by app_override_key."""
    _pending_moves.clear()
    _move_times.clear()
    overrides = {}
    vesktop_key = app_override_key("Chromium", "vesktop")
    pear_key = app_override_key("Chromium", "pear-desktop")
    assert _confirm_manual_move(vesktop_key, "Chromium", "Arctis_Chat", overrides, now=0.0) is False
    assert _confirm_manual_move(pear_key, "Chromium", "Arctis_Media", overrides, now=0.0) is False
    assert vesktop_key in _pending_moves
    assert pear_key in _pending_moves
    assert _pending_moves[vesktop_key][0] == "Arctis_Chat"
    assert _pending_moves[pear_key][0] == "Arctis_Media"


# ── _process_tick: override sovereignty + online/offline repatriation ────────
#
# Fixes a bug where the router forcibly repatriated every stream off the
# Arctis virtual sinks whenever the default sink wasn't Arctis, ignoring
# saved overrides entirely (routing_overrides.json was never even loaded on
# that path). Repatriation must instead be keyed on the headset's actual
# power state (R2), a saved override must always be enforced (R1), and an
# unreachable/unknown power state must never trigger a move (R3 fail-safe).

class _FakeSink:
    def __init__(self, index: int, name: str):
        self.index = index
        self.name = name


class _FakeSinkInput:
    def __init__(self, index: int, sink: int, proplist: dict):
        self.index = index
        self.sink = sink
        self.proplist = proplist


class _FakeServerInfo:
    def __init__(self, default_sink_name: str):
        self.default_sink_name = default_sink_name


class _FakeCardProfile:
    def __init__(self, name: str):
        self.name = name


class _FakeCard:
    def __init__(self, name: str, active_profile: str | None, available_profiles: list[str]):
        self.name = name
        self.profile_active = _FakeCardProfile(active_profile) if active_profile else None
        self.profile_list = [_FakeCardProfile(p) for p in available_profiles]


class _FakePulse:
    """Minimal stand-in for pulsectl.Pulse covering what _process_tick uses."""

    def __init__(self, sinks: list, sink_inputs: list, default_sink_name: str,
                 cards: list | None = None):
        self._sinks = sinks
        self._sink_inputs = sink_inputs
        self._default_sink_name = default_sink_name
        self._cards = cards or []
        self.moves: list[tuple[int, int]] = []
        self.profile_sets: list[tuple[str, str]] = []

    def sink_list(self):
        return self._sinks

    def sink_input_list(self):
        return self._sink_inputs

    def server_info(self):
        return _FakeServerInfo(self._default_sink_name)

    def card_list(self):
        return self._cards

    def card_profile_set(self, card, profile_name: str):
        self.profile_sets.append((card.name, profile_name))
        card.profile_active = _FakeCardProfile(profile_name)

    def sink_input_move(self, si_index: int, target_index: int):
        self.moves.append((si_index, target_index))
        for si in self._sink_inputs:
            if si.index == si_index:
                si.sink = target_index


@pytest.fixture(autouse=True)
def _reset_router_globals():
    """Isolate module-level tracking state across tests in this file."""
    _pa_placed.clear()
    video_router._pa_seen_streams.clear()
    video_router._last_channel.clear()
    _native_placed.clear()
    _move_times.clear()
    _pending_moves.clear()
    video_router._power_cache = (0.0, HeadsetPower.UNKNOWN)
    # No channel-output stub any more: the router does not enforce a channel's
    # device at all. Sending a channel somewhere moves that channel's own last
    # link, which sonar_to_pipewire owns — see the note in _process_tick.
    with patch.object(video_router, "_last_native_check", 0.0), \
         patch("arctis_sound_manager.scripts.video_router.get_native_streams", return_value=[]):
        yield
    _pa_placed.clear()
    video_router._pa_seen_streams.clear()
    _native_placed.clear()
    _move_times.clear()
    _pending_moves.clear()


def test_tick_online_default_hdmi_override_enforced_not_repatriated():
    """R1: a saved override to Arctis_Chat is enforced even though HDMI is
    the default sink and the headset is online — the app must end up on
    Arctis_Chat, never on the default sink."""
    hdmi = _FakeSink(0, "alsa_output.hdmi-stereo")
    chat = _FakeSink(1, "Arctis_Chat")
    si = _FakeSinkInput(10, sink=hdmi.index, proplist={"application.name": "Discord"})
    pulse = _FakePulse([hdmi, chat], [si], default_sink_name=hdmi.name)

    with patch("arctis_sound_manager.scripts.video_router.get_headset_power",
               return_value=HeadsetPower.ON), \
         patch("arctis_sound_manager.scripts.video_router.load_overrides",
               return_value={"Discord": "Arctis_Chat"}), \
         patch("arctis_sound_manager.scripts.video_router.save_overrides"):
        _process_tick(pulse)

    assert pulse.moves == [(si.index, chat.index)]
    assert si.sink == chat.index


def test_tick_online_default_hdmi_no_override_not_moved():
    """No override, Arctis not default, headset online: the router must
    neither auto-route nor force-move the app anywhere."""
    hdmi = _FakeSink(0, "alsa_output.hdmi-stereo")
    chat = _FakeSink(1, "Arctis_Chat")
    si = _FakeSinkInput(10, sink=hdmi.index, proplist={"application.name": "SomeRandomApp"})
    pulse = _FakePulse([hdmi, chat], [si], default_sink_name=hdmi.name)

    with patch("arctis_sound_manager.scripts.video_router.get_headset_power",
               return_value=HeadsetPower.ON), \
         patch("arctis_sound_manager.scripts.video_router.load_overrides", return_value={}), \
         patch("arctis_sound_manager.scripts.video_router.save_overrides") as mock_save:
        _process_tick(pulse)

    assert pulse.moves == []
    assert si.sink == hdmi.index
    mock_save.assert_not_called()


def test_tick_offline_repatriates_without_writing_override():
    """R2/R5: headset off — an app parked on an Arctis virtual sink is
    pulled onto the default sink, but this is transient: no override is
    written for it."""
    hdmi = _FakeSink(0, "alsa_output.hdmi-stereo")
    chat = _FakeSink(1, "Arctis_Chat")
    si = _FakeSinkInput(10, sink=chat.index, proplist={"application.name": "Discord"})
    pulse = _FakePulse([hdmi, chat], [si], default_sink_name=hdmi.name)

    with patch("arctis_sound_manager.scripts.video_router.get_headset_power",
               return_value=HeadsetPower.OFF), \
         patch("arctis_sound_manager.scripts.video_router.load_overrides") as mock_load, \
         patch("arctis_sound_manager.scripts.video_router.save_overrides") as mock_save:
        _process_tick(pulse)

    assert pulse.moves == [(si.index, hdmi.index)]
    assert si.sink == hdmi.index
    # The OFF path returns before ever touching routing_overrides.json.
    mock_load.assert_not_called()
    mock_save.assert_not_called()


def test_tick_offline_repatriates_media_channel_too():
    """R4: Arctis_Media must be repatriated exactly like Game/Chat — it used
    to be missing from the virtual-sink set, making repatriation asymmetric."""
    hdmi = _FakeSink(0, "alsa_output.hdmi-stereo")
    media = _FakeSink(1, "Arctis_Media")
    si = _FakeSinkInput(10, sink=media.index, proplist={"application.name": "Firefox"})
    pulse = _FakePulse([hdmi, media], [si], default_sink_name=hdmi.name)

    with patch("arctis_sound_manager.scripts.video_router.get_headset_power",
               return_value=HeadsetPower.OFF), \
         patch("arctis_sound_manager.scripts.video_router.load_overrides"), \
         patch("arctis_sound_manager.scripts.video_router.save_overrides"):
        _process_tick(pulse)

    assert pulse.moves == [(si.index, hdmi.index)]


def test_tick_offline_default_is_arctis_sink_moves_nothing():
    """Regression: when the headset is off AND the system default sink is
    ITSELF an Arctis virtual sink (e.g. the user's default is Arctis_Game),
    there is nowhere useful to repatriate to — every Arctis channel is
    equally silent. The router must leave the stream exactly where the user
    placed it (Arctis_Media) instead of bouncing it to the default channel
    (Arctis_Game)."""
    game = _FakeSink(0, "Arctis_Game")
    media = _FakeSink(1, "Arctis_Media")
    si = _FakeSinkInput(10, sink=media.index, proplist={"application.name": "Firefox"})
    pulse = _FakePulse([game, media], [si], default_sink_name=game.name)

    with patch("arctis_sound_manager.scripts.video_router.get_headset_power",
               return_value=HeadsetPower.OFF), \
         patch("arctis_sound_manager.scripts.video_router.load_overrides") as mock_load, \
         patch("arctis_sound_manager.scripts.video_router.save_overrides") as mock_save:
        _process_tick(pulse)

    assert pulse.moves == []
    assert si.sink == media.index
    mock_load.assert_not_called()
    mock_save.assert_not_called()


def test_tick_offline_default_is_physical_arctis_moves_nothing():
    """Same regression guard, but for the physical SteelSeries output as
    default sink (not just a virtual Arctis_* channel)."""
    physical = _FakeSink(0, "alsa_output.usb-SteelSeries_Arctis_Nova_Pro_Wireless-00.analog-stereo")
    chat = _FakeSink(1, "Arctis_Chat")
    si = _FakeSinkInput(10, sink=chat.index, proplist={"application.name": "Discord"})
    pulse = _FakePulse([physical, chat], [si], default_sink_name=physical.name)

    with patch("arctis_sound_manager.scripts.video_router.get_headset_power",
               return_value=HeadsetPower.OFF), \
         patch("arctis_sound_manager.scripts.video_router.load_overrides"), \
         patch("arctis_sound_manager.scripts.video_router.save_overrides"):
        _process_tick(pulse)

    assert pulse.moves == []
    assert si.sink == chat.index


def test_tick_offline_default_hdmi_still_repatriates():
    """The existing repatriation behaviour must be unaffected when the
    default sink is a real non-Arctis output (HDMI) — this is the normal
    case the fix must not regress."""
    hdmi = _FakeSink(0, "alsa_output.hdmi-stereo")
    game = _FakeSink(1, "Arctis_Game")
    si = _FakeSinkInput(10, sink=game.index, proplist={"application.name": "Steam"})
    pulse = _FakePulse([hdmi, game], [si], default_sink_name=hdmi.name)

    with patch("arctis_sound_manager.scripts.video_router.get_headset_power",
               return_value=HeadsetPower.OFF), \
         patch("arctis_sound_manager.scripts.video_router.load_overrides"), \
         patch("arctis_sound_manager.scripts.video_router.save_overrides"):
        _process_tick(pulse)

    assert pulse.moves == [(si.index, hdmi.index)]


def test_tick_unknown_power_status_moves_nothing():
    """R3 fail-safe: when the headset's power state can't be determined
    (daemon down / D-Bus unreachable), the router must not move anything."""
    hdmi = _FakeSink(0, "alsa_output.hdmi-stereo")
    chat = _FakeSink(1, "Arctis_Chat")
    si = _FakeSinkInput(10, sink=chat.index, proplist={"application.name": "Discord"})
    pulse = _FakePulse([hdmi, chat], [si], default_sink_name=hdmi.name)

    with patch("arctis_sound_manager.scripts.video_router.get_headset_power",
               return_value=HeadsetPower.UNKNOWN), \
         patch("arctis_sound_manager.scripts.video_router.load_overrides", return_value={}), \
         patch("arctis_sound_manager.scripts.video_router.save_overrides") as mock_save:
        _process_tick(pulse)

    assert pulse.moves == []
    assert si.sink == chat.index
    mock_save.assert_not_called()


# ── card profile watchdog (silent audio loss when a sound-settings UI ──────
# ── flips the Arctis card's ALSA profile away from analog-stereo) ──────────

_OMNI_CARD_NAME = "alsa_card.usb-SteelSeries_Arctis_Nova_Pro_Wireless-00"
_OMNI_PHYSICAL_SINK = "alsa_output.usb-SteelSeries_Arctis_Nova_Pro_Wireless-00.analog-stereo"


def test_expected_card_profile_picks_the_stereo_io_profile():
    card = _FakeCard(_OMNI_CARD_NAME, "off",
                      ["off", "output:analog-stereo+input:mono-fallback"])
    assert (video_router._expected_card_profile(card)
            == "output:analog-stereo+input:mono-fallback")


def test_expected_card_profile_falls_back_to_sole_non_off_profile():
    """Some model's only non-off profile might not match the
    output:analog-stereo+input:* shape (e.g. a stereo-only mic naming) — if
    it's the only alternative to 'off', it's still the answer."""
    card = _FakeCard("alsa_card.usb-SteelSeries_Arctis_7-00", "off",
                      ["off", "output:analog-stereo+input:analog-stereo"])
    assert (video_router._expected_card_profile(card)
            == "output:analog-stereo+input:analog-stereo")


def test_expected_card_profile_none_when_ambiguous():
    """Two equally plausible non-off profiles and neither is uniquely the
    analog-stereo+input shape: refuse to guess."""
    card = _FakeCard(_OMNI_CARD_NAME, "off",
                      ["off", "pro-audio", "output:iec958-stereo+input:mono-fallback"])
    assert video_router._expected_card_profile(card) is None


def test_ensure_card_profile_noop_when_physical_sink_present():
    """The analog sink is up under whatever profile is active — even if it's
    not the profile this function would have picked, nothing is fought."""
    physical = _FakeSink(2, _OMNI_PHYSICAL_SINK)
    card = _FakeCard(_OMNI_CARD_NAME, "pro-audio",
                      ["off", "pro-audio", "output:analog-stereo+input:mono-fallback"])
    pulse = _FakePulse([physical], [], default_sink_name=physical.name, cards=[card])

    assert video_router.ensure_card_profile(pulse, pulse.sink_list()) is False
    assert pulse.profile_sets == []


def test_ensure_card_profile_restores_when_sink_missing():
    hdmi = _FakeSink(0, "alsa_output.hdmi-stereo")
    card = _FakeCard(_OMNI_CARD_NAME, "off",
                      ["off", "output:analog-stereo+input:mono-fallback"])
    pulse = _FakePulse([hdmi], [], default_sink_name=hdmi.name, cards=[card])

    assert video_router.ensure_card_profile(pulse, pulse.sink_list()) is True
    assert pulse.profile_sets == [(_OMNI_CARD_NAME, "output:analog-stereo+input:mono-fallback")]
    assert card.profile_active.name == "output:analog-stereo+input:mono-fallback"


def test_ensure_card_profile_noop_when_card_absent():
    """Headset unplugged/off — no card to restore a profile on."""
    hdmi = _FakeSink(0, "alsa_output.hdmi-stereo")
    pulse = _FakePulse([hdmi], [], default_sink_name=hdmi.name, cards=[])

    assert video_router.ensure_card_profile(pulse, pulse.sink_list()) is False


def test_ensure_card_profile_noop_when_ambiguous():
    """More than one plausible profile and no confident pick — log and leave
    it, never guess (same fail-safe posture as the rest of this file)."""
    hdmi = _FakeSink(0, "alsa_output.hdmi-stereo")
    card = _FakeCard(_OMNI_CARD_NAME, "off",
                      ["off", "pro-audio", "output:iec958-stereo+input:mono-fallback"])
    pulse = _FakePulse([hdmi], [], default_sink_name=hdmi.name, cards=[card])

    assert video_router.ensure_card_profile(pulse, pulse.sink_list()) is False
    assert pulse.profile_sets == []


def test_ensure_card_profile_noop_when_multiple_arctis_cards():
    """Can't tell which of several matching cards actually lost its sink —
    picking one arbitrarily could restore the wrong device's profile."""
    hdmi = _FakeSink(0, "alsa_output.hdmi-stereo")
    card_a = _FakeCard(_OMNI_CARD_NAME, "off",
                        ["off", "output:analog-stereo+input:mono-fallback"])
    card_b = _FakeCard("alsa_card.usb-SteelSeries_Arctis_7-00", "off",
                        ["off", "output:analog-stereo+input:analog-stereo"])
    pulse = _FakePulse([hdmi], [], default_sink_name=hdmi.name, cards=[card_a, card_b])

    assert video_router.ensure_card_profile(pulse, pulse.sink_list()) is False
    assert pulse.profile_sets == []


def test_tick_restores_card_profile_then_sees_the_recovered_sink():
    """The profile fix runs before the rest of the tick decides what the
    default/Arctis sink is, so a same-tick recovery is visible downstream —
    not just claimed by a docstring, but exercised by mutating sink_list()
    from within the fake's card_profile_set(), the way a real WirePlumber
    reacting to the profile change would (eventually) also expose the sink."""
    physical = _FakeSink(2, _OMNI_PHYSICAL_SINK)
    hdmi = _FakeSink(0, "alsa_output.hdmi-stereo")
    card = _FakeCard(_OMNI_CARD_NAME, "off",
                      ["off", "output:analog-stereo+input:mono-fallback"])
    pulse = _FakePulse([hdmi], [], default_sink_name=hdmi.name, cards=[card])

    original_set = pulse.card_profile_set

    def _restore_and_expose_sink(card_, profile_name):
        original_set(card_, profile_name)
        pulse._sinks.append(physical)

    pulse.card_profile_set = _restore_and_expose_sink

    with patch("arctis_sound_manager.scripts.video_router.get_headset_power",
               return_value=HeadsetPower.ON), \
         patch("arctis_sound_manager.scripts.video_router.load_overrides", return_value={}), \
         patch("arctis_sound_manager.scripts.video_router.save_overrides"):
        _process_tick(pulse)

    assert card.profile_active.name == "output:analog-stereo+input:mono-fallback"
    assert physical in pulse.sink_list()


def test_tick_unknown_power_status_does_not_restore_card_profile():
    """R3 also gates the card profile watchdog: arctis-video-router.service
    only requires pipewire.service, not arctis-manager.service, so the D-Bus
    status daemon can be down while this tick still runs. Restoring the
    profile in that window would fight a possible deliberate manual change
    made while ASM itself can't reason about the headset's state either."""
    hdmi = _FakeSink(0, "alsa_output.hdmi-stereo")
    card = _FakeCard(_OMNI_CARD_NAME, "off",
                      ["off", "output:analog-stereo+input:mono-fallback"])
    pulse = _FakePulse([hdmi], [], default_sink_name=hdmi.name, cards=[card])

    with patch("arctis_sound_manager.scripts.video_router.get_headset_power",
               return_value=HeadsetPower.UNKNOWN), \
         patch("arctis_sound_manager.scripts.video_router.load_overrides", return_value={}), \
         patch("arctis_sound_manager.scripts.video_router.save_overrides"):
        _process_tick(pulse)

    assert pulse.profile_sets == []
    assert card.profile_active.name == "off"


def test_get_headset_power_caches_within_ttl():
    """get_headset_power() must not re-query D-Bus on every call within the
    cache TTL, so the router doesn't hammer the daemon every tick."""
    from unittest.mock import AsyncMock

    video_router._power_cache = (0.0, HeadsetPower.UNKNOWN)
    with patch("arctis_sound_manager.scripts.video_router._fetch_headset_power_async",
               new_callable=AsyncMock, return_value=HeadsetPower.ON) as mock_fetch:
        first = video_router.get_headset_power()
        second = video_router.get_headset_power()

    assert first == HeadsetPower.ON
    assert second == HeadsetPower.ON
    mock_fetch.assert_called_once()


def test_get_headset_power_unreachable_daemon_is_unknown():
    """Any failure querying D-Bus (timeout, daemon down, malformed reply)
    resolves to UNKNOWN, never to a guessed ON/OFF."""
    from unittest.mock import AsyncMock

    video_router._power_cache = (0.0, HeadsetPower.UNKNOWN)
    with patch("arctis_sound_manager.scripts.video_router._fetch_headset_power_async",
               new_callable=AsyncMock, side_effect=TimeoutError("no reply")):
        result = video_router.get_headset_power(force=True)

    assert result == HeadsetPower.UNKNOWN


def test_a_channels_device_never_drags_its_apps_off_the_channel():
    """The bug that made the Output menu look inert.

    The router used to walk the streams on a channel's virtual sink and move
    them onto that channel's chosen device. In the same tick, the override
    block above put them back — the log showed the pair one second apart, over
    and over, and picking a device appeared to do nothing at all.

    Winning was no better than losing: a stream dragged off Arctis_Media leaves
    the channel entirely, past the Sonar EQ and the HeSuVi stage, which is the
    reason the channel exists. Sending a channel somewhere moves that channel's
    own last link, and `sonar_to_pipewire.ensure_physical_output_links` owns it.

    So with a device chosen for Media and Chrome sitting on Arctis_Media, the
    router must leave the stream exactly where it is.
    """
    media = _FakeSink(0, "Arctis_Media")
    earbuds = _FakeSink(1, "bluez_output.30_96_10_49_54_E2.1")
    si = _FakeSinkInput(10, sink=media.index,
                        proplist={"application.name": "Google Chrome"})
    pulse = _FakePulse([media, earbuds], [si], default_sink_name=media.name)

    with patch("arctis_sound_manager.scripts.video_router.get_headset_power",
               return_value=HeadsetPower.ON), \
         patch("arctis_sound_manager.scripts.video_router.load_overrides",
               return_value={"Google Chrome": "Arctis_Media"}), \
         patch("arctis_sound_manager.scripts.video_router.save_overrides"):
        _process_tick(pulse)

    assert pulse.moves == []
    assert si.sink == media.index


# ── a channel with its own device outlives the headset ────────────────────────

def _channel_prefs(tmp_path, prefs):
    import json as _json
    path = tmp_path / "channel_output_devices.json"
    path.write_text(_json.dumps(prefs))
    return path


def test_a_game_launched_with_the_headset_off_still_reaches_its_channel(tmp_path):
    """Reported as "Genshin does not show under Game".

    The headset was off and the Game channel was pointed at a pair of earbuds.
    "Headset off means every Arctis channel is dead" predates channels having
    their own output devices, and it made the tick return before enforcing
    anything — so a game launched in that state was left on the default sink,
    out of its channel and out of the mixer, while an app placed *before* the
    headset went off simply stayed where it was. Hence one app visible in the
    channels and the other not.
    """
    earbuds = _FakeSink(0, "bluez_output.30_96_10_49_54_E2.1")
    game = _FakeSink(1, "Arctis_Game")
    physical = _FakeSink(2, "alsa_output.usb-SteelSeries_Arctis_Nova_7-00.analog-stereo")
    si = _FakeSinkInput(10, sink=physical.index,
                        proplist={"application.name": "GenshinImpact.exe",
                                  "application.process.binary": "wine64-preloader"})
    pulse = _FakePulse([earbuds, game, physical], [si],
                       default_sink_name=physical.name)

    with patch("arctis_sound_manager.scripts.video_router.CHANNEL_OUTPUTS_FILE",
               _channel_prefs(tmp_path, {"game": earbuds.name})), \
         patch("arctis_sound_manager.scripts.video_router.get_headset_power",
               return_value=HeadsetPower.OFF), \
         patch("arctis_sound_manager.scripts.video_router.load_overrides",
               return_value={"GenshinImpact.exe": "Arctis_Game"}), \
         patch("arctis_sound_manager.scripts.video_router.save_overrides"):
        _process_tick(pulse)

    assert si.sink == game.index, "the game never reached its channel"


def test_a_channel_that_leads_to_the_silent_headset_is_still_left_alone(tmp_path):
    """The other half of the same rule: with no device of its own, a channel
    with the headset off leads nowhere, and moving audio onto it would be
    moving it into silence."""
    hdmi = _FakeSink(0, "alsa_output.hdmi-stereo")
    game = _FakeSink(1, "Arctis_Game")
    si = _FakeSinkInput(10, sink=hdmi.index,
                        proplist={"application.name": "GenshinImpact.exe"})
    pulse = _FakePulse([hdmi, game], [si], default_sink_name=hdmi.name)

    with patch("arctis_sound_manager.scripts.video_router.CHANNEL_OUTPUTS_FILE",
               _channel_prefs(tmp_path, {})), \
         patch("arctis_sound_manager.scripts.video_router.get_headset_power",
               return_value=HeadsetPower.OFF), \
         patch("arctis_sound_manager.scripts.video_router.load_overrides",
               return_value={"GenshinImpact.exe": "Arctis_Game"}), \
         patch("arctis_sound_manager.scripts.video_router.save_overrides"):
        _process_tick(pulse)

    assert si.sink == hdmi.index


def test_only_the_channels_that_lead_nowhere_are_cleared(tmp_path):
    """Media points at the earbuds and Chat does not. With the headset off,
    clearing both would take the user's Media placement away for no reason."""
    earbuds = _FakeSink(0, "bluez_output.30_96_10_49_54_E2.1")
    media = _FakeSink(1, "Arctis_Media")
    chat = _FakeSink(2, "Arctis_Chat")
    hdmi = _FakeSink(3, "alsa_output.hdmi-stereo")
    on_media = _FakeSinkInput(10, sink=media.index,
                              proplist={"application.name": "Google Chrome"})
    on_chat = _FakeSinkInput(11, sink=chat.index,
                             proplist={"application.name": "Discord"})
    pulse = _FakePulse([earbuds, media, chat, hdmi], [on_media, on_chat],
                       default_sink_name=hdmi.name)

    with patch("arctis_sound_manager.scripts.video_router.CHANNEL_OUTPUTS_FILE",
               _channel_prefs(tmp_path, {"media": earbuds.name})), \
         patch("arctis_sound_manager.scripts.video_router.get_headset_power",
               return_value=HeadsetPower.OFF), \
         patch("arctis_sound_manager.scripts.video_router.load_overrides",
               return_value={}), \
         patch("arctis_sound_manager.scripts.video_router.save_overrides"):
        _process_tick(pulse)

    assert on_media.sink == media.index, "a live channel was cleared"
    assert on_chat.sink == hdmi.index, "a dead channel was not cleared"


def test_earbuds_that_are_switched_off_do_not_keep_a_channel_alive(tmp_path):
    """The saved device has to actually be in the graph. A channel pointed at
    earbuds that are not connected is as dead as one pointed at the headset."""
    from arctis_sound_manager.scripts import video_router as vr

    with patch("arctis_sound_manager.scripts.video_router.CHANNEL_OUTPUTS_FILE",
               _channel_prefs(tmp_path, {"game": "bluez_output.gone"})):
        assert vr.live_channel_sinks({"Arctis_Game"}) == set()
        assert vr.live_channel_sinks({"Arctis_Game", "bluez_output.gone"}) == \
            {"Arctis_Game"}


# ── Foreign-virtual-sink pins (SoundDeck-style virtual-mic feeds) ─────────────
# A stream that explicitly targets a virtual sink belonging to another app
# (target.object → e.g. a soundboard's virtual-microphone sink) is part of
# that app's routing graph. Adopting or overriding it breaks the feature
# (the mic feed gets played out loud instead of injected into the virtual
# mic), so the router must leave such streams alone — and restore them.

from arctis_sound_manager.scripts.video_router import _explicit_pin_target

def test_explicit_pin_target_foreign_virtual_sink():
    sink_map = {"SoundDeck": 5, "Arctis_Media": 1}
    props = {"target.object": "SoundDeck"}
    assert _explicit_pin_target(props, sink_map) == "SoundDeck"


def test_explicit_pin_target_ignores_asm_and_hardware_sinks():
    sink_map = {"Arctis_Media": 1, "effect_input.sonar-game-eq": 2,
                "alsa_output.hdmi-stereo": 3, "bluez_output.aa_bb.1": 4,
                "alsa_output.usb-SteelSeries_Arctis_Nova_Pro_Wireless-00.analog-stereo": 6}
    for target in sink_map:
        assert _explicit_pin_target({"target.object": target}, sink_map) is None


def test_explicit_pin_target_absent_or_unknown_target():
    sink_map = {"SoundDeck": 5}
    assert _explicit_pin_target({}, sink_map) is None
    assert _explicit_pin_target({"target.object": "GoneSink"}, sink_map) is None


def test_tick_pinned_stream_not_adopted_and_restored():
    """A stream pinned to a foreign virtual sink must never be adopted onto
    Arctis_Media (no override written), and if it was already dragged onto
    an Arctis sink it must be moved back to its pinned target."""
    game = _FakeSink(0, "Arctis_Game")
    media = _FakeSink(1, "Arctis_Media")
    sounddeck = _FakeSink(2, "SoundDeck")
    # Stolen earlier: currently sits on Arctis_Media despite its pin.
    si = _FakeSinkInput(10, sink=media.index, proplist={
        "application.name": "SoundDeck",
        "target.object": "SoundDeck",
    })
    pulse = _FakePulse([game, media, sounddeck], [si], default_sink_name=game.name)

    saved = MagicMock()
    with patch("arctis_sound_manager.scripts.video_router.get_headset_power",
               return_value=HeadsetPower.ON), \
         patch("arctis_sound_manager.scripts.video_router.load_overrides",
               return_value={}), \
         patch("arctis_sound_manager.scripts.video_router.save_overrides", saved):
        _process_tick(pulse)

    assert si.sink == sounddeck.index
    saved.assert_not_called()

    # Second tick: already home — no further moves.
    with patch("arctis_sound_manager.scripts.video_router.get_headset_power",
               return_value=HeadsetPower.ON), \
         patch("arctis_sound_manager.scripts.video_router.load_overrides",
               return_value={}), \
         patch("arctis_sound_manager.scripts.video_router.save_overrides", saved):
        _process_tick(pulse)
    assert pulse.moves == [(si.index, sounddeck.index)]


def test_tick_pinned_stream_moved_by_user_is_left_alone():
    """Restoring a pinned stream must only undo *our* displacement.

    Sitting on an ASM sink is the evidence the router put it there. A pinned
    stream the user moved to some other output from a mixer is not ours to
    drag back: doing so would hold these streams tighter than any other
    stream in the graph, undoing a deliberate manual move every tick with no
    way to override it.
    """
    game = _FakeSink(0, "Arctis_Game")
    sounddeck = _FakeSink(2, "SoundDeck")
    speakers = _FakeSink(3, "alsa_output.usb-Generic_Speakers-00.analog-stereo")
    # Pinned to SoundDeck, but the user parked it on their speakers.
    si = _FakeSinkInput(10, sink=speakers.index, proplist={
        "application.name": "SoundDeck",
        "target.object": "SoundDeck",
    })
    pulse = _FakePulse([game, sounddeck, speakers], [si], default_sink_name=game.name)

    with patch("arctis_sound_manager.scripts.video_router.get_headset_power",
               return_value=HeadsetPower.ON), \
         patch("arctis_sound_manager.scripts.video_router.load_overrides",
               return_value={}), \
         patch("arctis_sound_manager.scripts.video_router.save_overrides"):
        _process_tick(pulse)

    assert pulse.moves == [], "a user-placed pinned stream must not be moved"
    assert si.sink == speakers.index


def test_tick_pinned_stream_ignores_app_override_while_sibling_follows_it():
    """Two streams from the same app (soundboard monitor + mic feed): the
    unpinned monitor stream follows the app's saved override to Arctis_Media,
    the pinned mic-feed stream stays on the foreign virtual sink."""
    game = _FakeSink(0, "Arctis_Game")
    media = _FakeSink(1, "Arctis_Media")
    sounddeck = _FakeSink(2, "SoundDeck")
    monitor = _FakeSinkInput(10, sink=game.index, proplist={
        "application.name": "SoundDeck",
    })
    mic_feed = _FakeSinkInput(11, sink=sounddeck.index, proplist={
        "application.name": "SoundDeck",
        "target.object": "SoundDeck",
    })
    pulse = _FakePulse([game, media, sounddeck], [monitor, mic_feed],
                       default_sink_name=game.name)

    with patch("arctis_sound_manager.scripts.video_router.get_headset_power",
               return_value=HeadsetPower.ON), \
         patch("arctis_sound_manager.scripts.video_router.load_overrides",
               return_value={"SoundDeck": "Arctis_Media"}), \
         patch("arctis_sound_manager.scripts.video_router.save_overrides"):
        _process_tick(pulse)

    assert monitor.sink == media.index
    assert mic_feed.sink == sounddeck.index
    assert pulse.moves == [(monitor.index, media.index)]


def test_tick_offline_pinned_stream_not_repatriated():
    """Headset off: a pinned virtual-mic feed is unaffected (the virtual mic
    works without the headset) — it must not be pulled to the default sink."""
    hdmi = _FakeSink(0, "alsa_output.hdmi-stereo")
    media = _FakeSink(1, "Arctis_Media")
    sounddeck = _FakeSink(2, "SoundDeck")
    si = _FakeSinkInput(10, sink=sounddeck.index, proplist={
        "application.name": "SoundDeck",
        "target.object": "SoundDeck",
    })
    pulse = _FakePulse([hdmi, media, sounddeck], [si], default_sink_name=hdmi.name)

    with patch("arctis_sound_manager.scripts.video_router.get_headset_power",
               return_value=HeadsetPower.OFF), \
         patch("arctis_sound_manager.scripts.video_router.save_overrides"):
        _process_tick(pulse)

    assert pulse.moves == []
    assert si.sink == sounddeck.index


# ── the headset's own sink is not a channel ──────────────────────────────────
#
# Reported on Discord by autune: the mixer showed almost nothing, because
# every application that the name heuristics do not cover was sitting on the
# physical headset sink and was never adopted onto a channel. The adoption
# guard tested for "Arctis" as a fragment, and
# alsa_output.usb-SteelSeries_Arctis_Nova_Pro_Wireless-00.analog-stereo
# contains it, so the hardware counted as a channel that the stream was
# already on.

from arctis_sound_manager.scripts.video_router import (
    _is_asm_channel,
    _is_physical_arctis,
)

def test_physical_headset_is_not_a_channel():
    """A stream there gets no EQ, no channel volume, no mixer entry."""
    for name in ("alsa_output.usb-SteelSeries_Arctis_Nova_Pro_Wireless-00.analog-stereo",
                 "alsa_output.usb-SteelSeries_Arctis_7_-00.analog-stereo"):
        assert not _is_asm_channel(name), name


def test_asm_channels_are_channels():
    for name in ("Arctis_Game", "Arctis_Chat", "Arctis_Media",
                 "effect_input.sonar-game-eq", "effect_input.sonar-media-eq"):
        assert _is_asm_channel(name), name


def test_other_hardware_is_not_a_channel():
    for name in ("alsa_output.pci-0000_00_1f.3.analog-stereo",
                 "bluez_output.AA_BB_CC_DD_EE_FF.a2dp-sink",
                 "alsa_output.usb-Logitech_G560-00.analog-stereo", ""):
        assert not _is_asm_channel(name), name


def test_adoption_guard_and_pin_guard_agree_on_the_hardware():
    """Both must classify the headset sink the same way.

    _explicit_pin_target already documents that pins to hardware outputs are
    not exempt from adoption, on purpose (issue #20). The adoption guard used
    to disagree with it for this one sink, which is the whole bug.
    """
    headset = "alsa_output.usb-SteelSeries_Arctis_Nova_Pro_Wireless-00.analog-stereo"
    assert _is_physical_arctis(headset)
    assert not _is_asm_channel(headset)


# ── ASM's own chain nodes are never applications (1.4.26 regression) ──────────
#
# #243 made get_native_streams fall back to node.name when a stream has no
# application.name. ASM's filter-chain outputs are exactly such streams, so
# the router started treating effect_output.sonar-chat-eq and friends as apps:
# it learned where WirePlumber had put them as "manual moves" (a Bluetooth
# headset, the moment it became the default) and, for the output EQ, wrote
# effect_output.sonar-output-eq -> Arctis_Media — the chain fed into itself.

def test_native_stream_scan_skips_asm_chain_nodes():
    from arctis_sound_manager.pw_utils import get_native_streams
    data = [
        {"id": 1, "type": "PipeWire:Interface:Node", "info": {"props": {
            "media.class": "Stream/Output/Audio", "node.name": "effect_output.sonar-chat-eq"}}},
        {"id": 2, "type": "PipeWire:Interface:Node", "info": {"props": {
            "media.class": "Stream/Output/Audio", "node.name": "Arctis_Media_sink_out"}}},
        {"id": 3, "type": "PipeWire:Interface:Node", "info": {"props": {
            "media.class": "Stream/Output/Audio", "node.name": "Stardew Valley"}}},
    ]
    names = [s["app_name"] for s in get_native_streams(data)]
    assert names == ["Stardew Valley"]


def test_overrides_keyed_by_asm_chain_nodes_are_pruned():
    overrides = {
        "Spotify": "Arctis_Media",
        "effect_output.sonar-output-eq": "Arctis_Media",
        "effect_output.virtual-surround-7.1-hesuvi": "bluez_output.x.1",
        "Arctis_Game_sink_out": "bluez_output.x.1",
    }
    pruned, dropped = video_router._prune_dead_overrides(overrides, {"Arctis_Media"})
    assert pruned == {"Spotify": "Arctis_Media"}
    assert set(dropped) == {"effect_output.sonar-output-eq",
                            "effect_output.virtual-surround-7.1-hesuvi",
                            "Arctis_Game_sink_out"}


# ── SteamOS device loopbacks are never applications (#181) ─────────────────
#
# SteamOS's WirePlumber puts a loopback pair in front of every ALSA device;
# alsa_loopback_stream.<device> is what plays into the hardware. Taken for an
# app, it was pinned to Arctis_Media — a cycle WirePlumber refuses to activate,
# so the headset went fully silent after every ASM start.

_STEAMOS_HEADSET_STREAM = (
    "alsa_loopback_stream.alsa_output.usb-SteelSeries_Arctis_Nova_Pro_Wireless-00.analog-stereo")


def test_native_stream_scan_skips_steamos_device_loopbacks():
    from arctis_sound_manager.pw_utils import get_native_streams
    data = [
        {"id": 1, "type": "PipeWire:Interface:Node", "info": {"props": {
            "media.class": "Stream/Output/Audio", "node.name": _STEAMOS_HEADSET_STREAM}}},
        {"id": 2, "type": "PipeWire:Interface:Node", "info": {"props": {
            "media.class": "Stream/Output/Audio", "node.name": "Stardew Valley"}}},
    ]
    names = [s["app_name"] for s in get_native_streams(data)]
    assert names == ["Stardew Valley"]


def test_overrides_keyed_by_steamos_device_loopbacks_are_pruned():
    overrides = {
        "Spotify": "Arctis_Media",
        _STEAMOS_HEADSET_STREAM: "Arctis_Media",
        "alsa_loopback_stream.alsa_output.pci-0000_00_05.0.analog-stereo":
            "alsa_output.pci-0000_00_05.0.analog-stereo",
    }
    pruned, dropped = video_router._prune_dead_overrides(overrides, {"Arctis_Media"})
    assert pruned == {"Spotify": "Arctis_Media"}
    assert len(dropped) == 2


def test_dont_reconnect_streams_are_left_alone():
    """plasmashell's volume feedback carries node.dont-reconnect=true and is
    pinned to the device sink; WirePlumber ignores target.node for it, so the
    router tried to move it every tick for ever — a graph renegotiation each
    time, heard on Bluetooth as a burst of crackle."""
    assert video_router._dont_reconnect({"node.dont-reconnect": "true"}) is True
    assert video_router._dont_reconnect({"node.dont-reconnect": True}) is True
    assert video_router._dont_reconnect({"node.dont-reconnect": "false"}) is False
    assert video_router._dont_reconnect({}) is False


def test_replug_puts_the_app_back_on_its_channel_without_saving_an_override():
    """#353: after a replug the stream lands on the raw headset sink. The
    router used to adopt it onto Arctis_Media and save that as an override,
    so an app that was on Game stayed on Media for good. It goes back to the
    channel it was on, and nothing is written."""
    game, media, raw = (_FakeSink(1, "Arctis_Game"), _FakeSink(2, "Arctis_Media"),
                        _FakeSink(3, "alsa_output.usb-SteelSeries_Arctis_Nova_Elite-00.analog-stereo"))
    si = _FakeSinkInput(10, sink=game.index, proplist={"application.name": "ReplugTest"})
    patches = lambda saved: (  # noqa: E731
        patch("arctis_sound_manager.scripts.video_router.get_headset_power",
              return_value=HeadsetPower.ON),
        patch("arctis_sound_manager.scripts.video_router.load_overrides", return_value={}),
        patch("arctis_sound_manager.scripts.video_router.save_overrides", saved))
    saved = MagicMock()

    p1, p2, p3 = patches(saved)
    with p1, p2, p3:
        _process_tick(_FakePulse([game, media, raw], [si], default_sink_name=game.name))
    # Replug: the channels come back with new indices, the stream on the raw sink.
    game2, media2, raw2 = (_FakeSink(11, "Arctis_Game"), _FakeSink(12, "Arctis_Media"),
                           _FakeSink(13, raw.name))
    si.sink = raw2.index
    pulse = _FakePulse([game2, media2, raw2], [si], default_sink_name=game2.name)
    p1, p2, p3 = patches(saved)
    with p1, p2, p3:
        _process_tick(pulse)

    assert si.sink == game2.index
    saved.assert_not_called()


def test_adopting_an_unknown_stream_still_uses_media_and_saves_nothing():
    """#20: a stream the router never saw, on another output while Arctis is
    default, is pulled onto Arctis_Media, transiently (#353)."""
    game, media, spk = (_FakeSink(1, "Arctis_Game"), _FakeSink(2, "Arctis_Media"),
                        _FakeSink(3, "alsa_output.pci-0000_00_1f.3.analog-stereo"))
    si = _FakeSinkInput(10, sink=spk.index, proplist={"application.name": "NewApp"})
    pulse = _FakePulse([game, media, spk], [si], default_sink_name=game.name)
    with patch("arctis_sound_manager.scripts.video_router.get_headset_power",
               return_value=HeadsetPower.ON), \
         patch("arctis_sound_manager.scripts.video_router.load_overrides", return_value={}), \
         patch("arctis_sound_manager.scripts.video_router.save_overrides") as mock_save:
        _process_tick(pulse)
    assert si.sink == media.index
    mock_save.assert_not_called()


def test_replug_race_channels_back_after_the_adopt_pass_saves_nothing():
    """#353 retest (1.7.3): the router ran before the loopbacks were back, so
    its channel was missing; it must wait, not fall back to Media, and the
    stream WirePlumber then puts back on Game is a restore, not a choice."""
    saved = MagicMock()

    def tick(sinks, default):
        with patch("arctis_sound_manager.scripts.video_router.get_headset_power",
                   return_value=HeadsetPower.ON), \
             patch("arctis_sound_manager.scripts.video_router.load_overrides", return_value={}), \
             patch("arctis_sound_manager.scripts.video_router.save_overrides", saved), \
             patch("arctis_sound_manager.audio_reconfig.in_progress", return_value=False):
            pulse = _FakePulse(sinks, [si], default_sink_name=default)
            _process_tick(pulse)
            return pulse

    raw_name = "alsa_output.usb-SteelSeries_Arctis_Nova_Elite-00.analog-stereo"
    game, media, raw = _FakeSink(1, "Arctis_Game"), _FakeSink(2, "Arctis_Media"), _FakeSink(3, raw_name)
    si = _FakeSinkInput(10, sink=game.index, proplist={"application.name": "ReplugTest3"})
    tick([game, media, raw], game.name)

    # Replug, channels not back yet: the stream sits on the raw sink.
    raw2 = _FakeSink(13, raw_name)
    si.sink = raw2.index
    p = tick([raw2], "Arctis_Game")
    assert p.moves == []

    # Channels back; WirePlumber restores the stream onto Game by itself.
    game2, media2 = _FakeSink(11, "Arctis_Game"), _FakeSink(12, "Arctis_Media")
    si.sink = game2.index
    for t in (100.0, 103.0, 106.0):
        with patch.object(video_router.time, "monotonic", return_value=t):
            tick([game2, media2, raw2], game2.name)

    assert si.sink == game2.index
    saved.assert_not_called()


def test_unplug_eviction_to_hdmi_is_not_saved_and_replug_restores_channel():
    """#382 / #386: with the dongle unplugged the Arctis_* sinks vanish and
    PipeWire evicts the stream to HDMI/analog. That stayed put past the
    stability delay and was saved as a manual move, so the app was pinned
    to the monitor for good and every replug sent it back there."""
    saved = MagicMock()
    media = _FakeSink(2, "Arctis_Media")
    game = _FakeSink(1, "Arctis_Game")
    hdmi = _FakeSink(5, "alsa_output.pci-0000_03_00.1.hdmi-stereo-extra1")
    si = _FakeSinkInput(10, sink=media.index, proplist={"application.name": "EvictTest"})
    clock = [1000.0]

    def tick(sinks, default):
        with patch("arctis_sound_manager.scripts.video_router.get_headset_power",
                   return_value=HeadsetPower.ON), \
             patch("arctis_sound_manager.scripts.video_router.load_overrides", return_value={}), \
             patch("arctis_sound_manager.scripts.video_router.save_overrides", saved), \
             patch("arctis_sound_manager.audio_reconfig.in_progress", return_value=False), \
             patch("arctis_sound_manager.scripts.video_router.time.monotonic",
                   side_effect=lambda: clock[0]):
            _process_tick(_FakePulse(sinks, [si], default_sink_name=default))

    tick([game, media, hdmi], game.name)
    # Unplugged: only HDMI is left, the stream was evicted onto it.
    si.sink = hdmi.index
    for _ in range(4):
        clock[0] += 1.5
        tick([hdmi], hdmi.name)
    saved.assert_not_called()

    # Replug: the channels come back with new indices.
    game2, media2 = _FakeSink(11, "Arctis_Game"), _FakeSink(12, "Arctis_Media")
    for _ in range(2):
        clock[0] += 1.5
        tick([game2, media2, hdmi], game2.name)
    assert si.sink == media2.index
    saved.assert_not_called()


# ── #458: a stream the game reopens is not a manual move ────────────────────

def _tick_with(pulse, overrides):
    with patch("arctis_sound_manager.scripts.video_router.get_headset_power",
               return_value=HeadsetPower.ON), \
         patch("arctis_sound_manager.scripts.video_router.load_overrides",
               return_value=overrides), \
         patch("arctis_sound_manager.scripts.video_router.save_overrides") as save:
        _process_tick(pulse)
    return save


def test_reopened_stream_gets_saved_channel_not_saved_as_move():
    """Warframe (Wine) closes its stream and opens a new one seconds after
    starting; the new one lands on Media. It must be sent back to Game, never
    read as the user moving the app to Media (#458)."""
    game = _FakeSink(1, "Arctis_Game")
    media = _FakeSink(2, "Arctis_Media")
    props = {"application.name": "Warframe.x64.exe",
             "application.process.binary": "wine64-preloader"}
    first = _FakeSinkInput(10, sink=media.index, proplist=dict(props))
    pulse = _FakePulse([game, media], [first], default_sink_name=game.name)
    overrides = {"Warframe.x64.exe": "Arctis_Game"}

    _tick_with(pulse, overrides)
    assert first.sink == game.index

    reopened = _FakeSinkInput(11, sink=media.index, proplist=dict(props))
    pulse._sink_inputs = [reopened]
    with patch("arctis_sound_manager.scripts.video_router.time.monotonic",
               return_value=1000.0):
        save = _tick_with(pulse, overrides)
    with patch("arctis_sound_manager.scripts.video_router.time.monotonic",
               return_value=1010.0):
        save2 = _tick_with(pulse, overrides)

    assert reopened.sink == game.index
    assert overrides == {"Warframe.x64.exe": "Arctis_Game"}
    save.assert_not_called()
    save2.assert_not_called()


def test_moving_an_existing_stream_is_still_a_manual_move():
    """The guard only exempts new streams: moving the same stream by hand is
    still saved once it has stayed put."""
    game = _FakeSink(1, "Arctis_Game")
    media = _FakeSink(2, "Arctis_Media")
    si = _FakeSinkInput(10, sink=game.index,
                        proplist={"application.name": "Warframe.x64.exe"})
    pulse = _FakePulse([game, media], [si], default_sink_name=game.name)
    overrides = {"Warframe.x64.exe": "Arctis_Game"}

    _tick_with(pulse, overrides)
    si.sink = media.index  # the user, from the mixer
    with patch("arctis_sound_manager.scripts.video_router.time.monotonic",
               return_value=1000.0):
        _tick_with(pulse, overrides)
    with patch("arctis_sound_manager.scripts.video_router.time.monotonic",
               return_value=1010.0):
        _tick_with(pulse, overrides)

    assert si.sink == media.index
    assert overrides["Warframe.x64.exe"] == "Arctis_Media"


# ── a card left on an output-only profile: no microphone (#509) ───────────

_OUT = "output:analog-stereo"
_DUPLEX = "output:analog-stereo+input:mono-fallback"


@pytest.fixture
def _mic_check(monkeypatch):
    from arctis_sound_manager import sonar_pw_settings
    monkeypatch.setattr(video_router, "_mic_profile_attempts", set())
    monkeypatch.setattr(video_router, "_MIC_PROFILE_CHECK_S", 0.0)
    monkeypatch.setattr(sonar_pw_settings, "_get_micro_input_source_setting", lambda: "__auto__")


def _mic_pulse(active, profiles=("off", _OUT, _DUPLEX, "input:mono-fallback", "pro-audio")):
    return _FakePulse([], [], default_sink_name="",
                      cards=[_FakeCard(_OMNI_CARD_NAME, active, list(profiles))])


def test_an_output_only_card_gets_its_microphone_back_once(_mic_check):
    pulse = _mic_pulse(_OUT)
    assert video_router.ensure_card_microphone(pulse) is True
    assert pulse.profile_sets == [(_OMNI_CARD_NAME, _DUPLEX)]
    # Put back by hand: that is a choice, not fought.
    pulse._cards[0].profile_active = _FakeCardProfile(_OUT)
    assert video_router.ensure_card_microphone(pulse) is False


@pytest.mark.parametrize("active", [_DUPLEX, "off", "pro-audio", "input:mono-fallback", None])
def test_other_profiles_are_left_alone(_mic_check, active):
    assert video_router.ensure_card_microphone(_mic_pulse(active)) is False


def test_an_ambiguous_microphone_is_not_guessed(_mic_check):
    pulse = _mic_pulse(_OUT, (_OUT, _DUPLEX, _OUT + "+input:iec958-stereo"))
    assert video_router.ensure_card_microphone(pulse) is False


def test_another_microphone_chosen_in_asm_keeps_the_profile(_mic_check, monkeypatch):
    from arctis_sound_manager import sonar_pw_settings
    monkeypatch.setattr(sonar_pw_settings, "_get_micro_input_source_setting", lambda: "alsa_input.other")
    assert video_router.ensure_card_microphone(_mic_pulse(_OUT)) is False
