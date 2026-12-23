"""#460: do not load filter-chain chains that cannot carry sound.

An idle HeSuVi convolver still costs ~160 us per cycle, so Aux disabled / a
channel with Spatial Audio explicitly OFF must not have its chain loaded, and
nothing may treat that absence as a fault to heal.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from arctis_sound_manager import sonar_to_pipewire as s2p

_REAL_PHYSICAL_LINKS = s2p.ensure_physical_output_links


@pytest.fixture
def env(tmp_path, monkeypatch):
    conf_dir = tmp_path / "filter-chain.conf.d"
    conf_dir.mkdir()
    state = {"aux": False, "enabled": {"game": True, "media": True, "aux": True},
             "auto": set(), "restarts": 0}
    monkeypatch.setattr(s2p, "_CONF_DIR", conf_dir)
    monkeypatch.setattr(s2p, "_aux_enabled", lambda: state["aux"])
    monkeypatch.setattr(s2p, "_spatial_enabled", lambda ch: state["enabled"].get(ch, True))
    monkeypatch.setattr(s2p, "_spatial_auto", lambda ch: ch in state["auto"])
    monkeypatch.setattr(s2p, "_spatial_mode", lambda ch: "headphones")
    monkeypatch.setattr(s2p, "_device_attached", lambda: True)
    monkeypatch.setattr(s2p, "_get_physical_out_game", lambda: "alsa_output.test")
    monkeypatch.setattr(s2p, "channel_destination", lambda ch, data=None: "alsa_output.test")
    monkeypatch.setattr(s2p, "_ladspa_plugin_ref", lambda name: None)
    monkeypatch.setattr(s2p, "_load_spatial_pct", lambda ch: (50, 50))
    monkeypatch.setattr(s2p, "_load_channel_gains", lambda ch: {c: 0.0 for c in s2p._HESUVI_CHANNELS})
    monkeypatch.setattr(s2p, "_hesuvi_boost_db", lambda ch: 0.0)
    monkeypatch.setattr(s2p, "ensure_hrir_materialized", lambda: False)
    monkeypatch.setattr(s2p.device_state, "is_device_set", lambda: True)
    monkeypatch.setattr(s2p, "_live_apply_hesuvi", lambda ch, old, new: False)
    monkeypatch.setattr(s2p, "ensure_spatial_eq_links", lambda *a, **k: {})
    monkeypatch.setattr(s2p, "ensure_physical_output_links", lambda *a, **k: {})
    monkeypatch.setattr(s2p, "_restart_filter_chain",
                        lambda *a, **k: state.__setitem__("restarts", state["restarts"] + 1))
    monkeypatch.setattr(s2p, "_filter_chain_safe_mode", False)
    monkeypatch.setattr(s2p, "_SAFE_MODE_MARKER", tmp_path / "no-marker")
    state["dir"] = conf_dir
    return state


def _conf(env, ch):
    return env["dir"] / s2p._hesuvi_conf_name(ch)


def _has_convolver(text: str) -> bool:
    return "convFL_L" in text


def test_aux_disabled_removes_its_confs(env):
    for name in s2p._aux_conf_names():
        (env["dir"] / name).write_text("stale")
    (env["dir"] / "sonar-game-eq.conf").write_text("keep")
    assert s2p.remove_unused_aux_confs() is True
    assert not any((env["dir"] / n).exists() for n in s2p._aux_conf_names())
    assert (env["dir"] / "sonar-game-eq.conf").exists()
    assert s2p.remove_unused_aux_confs() is False  # nothing left: no restart owed


def test_aux_enabled_keeps_its_confs(env):
    env["aux"] = True
    (env["dir"] / "sonar-aux-eq.conf").write_text("x")
    assert s2p.remove_unused_aux_confs() is False
    assert (env["dir"] / "sonar-aux-eq.conf").exists()


def test_aux_not_generated_when_disabled(env):
    s2p.regenerate_hesuvi_if_changed()
    assert not _conf(env, "aux").exists()
    assert _conf(env, "game").exists()


def test_spatial_off_generates_no_convolver_but_keeps_downmix(env):
    env["enabled"]["game"] = False
    text = s2p.generate_hesuvi_conf(channel="game")
    assert not _has_convolver(text)
    assert s2p._downmix_input_node("game") in text
    assert s2p._levels_input_node("game") in text
    assert s2p._hesuvi_input_node("game") not in text


def test_spatial_on_and_auto_keep_the_convolver(env):
    assert _has_convolver(s2p.generate_hesuvi_conf(channel="game"))
    env["auto"].add("media")
    assert _has_convolver(s2p.generate_hesuvi_conf(channel="media"))


def test_off_on_transition_restarts_once_each_way(env):
    s2p.regenerate_hesuvi_if_changed()
    env["enabled"]["game"] = False
    assert s2p.apply_spatial_audio_change() is True
    assert env["restarts"] == 1
    assert not _has_convolver(_conf(env, "game").read_text())
    assert s2p.apply_spatial_audio_change() is False  # idempotent
    assert env["restarts"] == 1
    env["enabled"]["game"] = True
    assert s2p.apply_spatial_audio_change() is True
    assert env["restarts"] == 2
    assert _has_convolver(_conf(env, "game").read_text())


def test_auto_engage_disengage_never_restarts(env, monkeypatch):
    env["auto"].add("game")
    s2p.regenerate_hesuvi_if_changed()
    before = _conf(env, "game").read_text()
    monkeypatch.setattr(s2p, "node_input_channel_count", lambda *a, **k: 2, raising=False)
    for surround in (True, False, True, False):
        monkeypatch.setattr(s2p, "_auto_spatial_engaged", lambda ch, src, v=surround: v)
        s2p.apply_spatial_audio_change()
    assert env["restarts"] == 0
    assert _conf(env, "game").read_text() == before


def test_stale_conf_check_regenerates_on_off_drift(env):
    s2p.regenerate_hesuvi_if_changed()
    on_text = _conf(env, "game").read_text()
    assert not s2p._hesuvi_conf_has_off_drift(on_text, "game")
    env["enabled"]["game"] = False
    assert s2p._hesuvi_conf_has_off_drift(on_text, "game")
    off_text = s2p.generate_hesuvi_conf(channel="game")
    assert not s2p._hesuvi_conf_has_off_drift(off_text, "game")
    env["enabled"]["game"] = True
    assert s2p._hesuvi_conf_has_off_drift(off_text, "game")


def test_physical_output_links_do_not_expect_an_absent_hesuvi(env, monkeypatch):
    env["enabled"]["media"] = False
    linked = []
    monkeypatch.setattr("arctis_sound_manager.pw_utils.ensure_loopback_link",
                        lambda src, dst, data=None: linked.append(src) or True)
    monkeypatch.setattr("arctis_sound_manager.pw_utils.pw_node_exists", lambda *a, **k: False)
    monkeypatch.setattr(s2p, "_get_configured_external_output", lambda: "")
    res = _REAL_PHYSICAL_LINKS(data=[], skip_targets=set())
    assert "hesuvi_media" not in res
    assert s2p._hesuvi_output_node("media") not in linked
    assert s2p._hesuvi_output_node("game") in linked
