# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later
"""Output conf with its configured sink absent at start (TV switched off).

16/12: every start with the TV off logged "sonar-output-eq.conf has wrong
channel count (expected 2) — regenerating", rewrote the identical 7.1 conf and
restarted the filter-chain. The check compared against the ("", 2) fallback of
_resolve_external_output() while the generator, on purpose, keeps the target
and layout already written for a sink that is merely absent.
"""
from pathlib import Path

import pytest

import arctis_sound_manager.sonar_to_pipewire as s2p
from arctis_sound_manager import device_state

HDMI = "alsa_output.pci-0000_09_00.1.hdmi-surround71"
POS71 = "FL FR FC LFE RL RR SL SR"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    conf_dir = tmp_path / "filter-chain.conf.d"
    conf_dir.mkdir()
    monkeypatch.setattr(s2p, "_CONF_DIR", conf_dir)
    monkeypatch.setattr(s2p, "_filter_chain_safe_mode", False)
    monkeypatch.setattr(s2p, "_SAFE_MODE_MARKER", tmp_path / "no-marker.json")
    state = {"sink": (HDMI, 8, POS71), "setting": "HDMI 0"}
    monkeypatch.setattr(s2p, "_resolve_external_output",
                        lambda *a, **kw: state["sink"])
    monkeypatch.setattr(s2p, "_read_external_output_setting",
                        lambda: state["setting"])
    device_state.set_current_device(
        physical_out_game="alsa_output.test", physical_out_chat="alsa_output.test",
        physical_in="", spatial_engine="hesuvi", device_name="Test",
    )
    s2p.ensure_sonar_eq_configs()          # TV on: 7.1 conf written
    yield conf_dir / "sonar-output-eq.conf", state
    device_state.clear()


def test_absent_configured_sink_keeps_conf_untouched(env):
    conf, state = env
    assert "audio.channels      = 8" in conf.read_text()
    before, mtime = conf.read_text(), conf.stat().st_mtime_ns
    state["sink"] = ("", 2, "FL FR")       # TV off at the next start
    assert s2p.ensure_sonar_eq_configs() is False, "nothing to fix → no filter-chain restart"
    assert conf.read_text() == before
    assert conf.stat().st_mtime_ns == mtime
    assert not conf.with_name(conf.name + ".bak").exists()


def test_no_setting_still_drops_stale_target(env):
    """An empty setting means no external output was picked: regenerate as before."""
    conf, state = env
    state["sink"] = ("", 2, "FL FR")
    state["setting"] = ""
    assert s2p.ensure_sonar_eq_configs() is True
    assert HDMI not in conf.read_text()
