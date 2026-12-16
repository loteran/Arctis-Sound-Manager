"""Outdated EQ conf + no saved state: recover the curve, never keep a silent chain.

User report 16/12 (Nova Pro Omni): a pre-v1.2.24 sonar-media-eq.conf (no
ASM-CONF-VERSION, no inputs/outputs, mono chain for 8 channels) was kept
forever because no sonar_eq_state_media.json existed — its effect_output node
had no ports and the Media channel was silent.
"""
from pathlib import Path

import pytest

import arctis_sound_manager.sonar_to_pipewire as s2p
from arctis_sound_manager import device_state
from arctis_sound_manager.sonar_pw_confparse import (
    _conf_is_outdated, _recover_eq_state_from_conf,
)

FIXTURE = Path(__file__).parent / "fixtures" / "sonar-media-eq-pre-1.2.24.conf"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    conf_dir = tmp_path / "filter-chain.conf.d"
    conf_dir.mkdir()
    monkeypatch.setattr(s2p, "_CONF_DIR", conf_dir)
    monkeypatch.setattr(s2p, "_filter_chain_safe_mode", False)
    monkeypatch.setattr(s2p, "_SAFE_MODE_MARKER", tmp_path / "no-marker.json")
    monkeypatch.setattr(s2p, "_resolve_external_output",
                        lambda *a, **kw: ("alsa_output.hdmi-stereo", 2, "FL FR"))
    device_state.set_current_device(
        physical_out_game="alsa_output.test", physical_out_chat="alsa_output.test",
        physical_in="", spatial_engine="hesuvi", device_name="Test",
    )
    yield conf_dir
    device_state.clear()


def _run():
    s2p.ensure_sonar_eq_configs()


def test_parse_fixture_bands_and_macros():
    content = FIXTURE.read_text()
    assert _conf_is_outdated(content)
    st = _recover_eq_state_from_conf(content)
    assert st is not None
    assert [b.freq for b in st["bands"]] == [35.0, 120.0, 1000.0, 6000.0, 18000.0]
    assert all(b.gain == 0.0 and b.type == "peakingEQ" for b in st["bands"])
    assert st["basses_db"] == 4.4
    assert st["aigus_db"] == -3.8
    assert st["voix_db"] == 0.0


def test_unparseable_returns_none():
    assert _recover_eq_state_from_conf("garbage") is None


def test_validation_regenerates_keeping_macros(env):
    conf = env / "sonar-media-eq.conf"
    conf.write_text(FIXTURE.read_text())
    _run()
    new = conf.read_text()
    assert not _conf_is_outdated(new)
    assert "ASM-CONF-VERSION" in new
    assert "name = boost" in new  # current shape (8ch chains carry no inputs/outputs)
    assert "Gain = 4.4" in new and "Gain = -3.8" in new
    assert (env / "sonar-media-eq.conf.bak").read_text() == FIXTURE.read_text()
    assert (Path.home() / ".config" / "arctis_manager" / "sonar_eq_state_media.json").exists()


def test_unparseable_outdated_becomes_bypass(env):
    conf = env / "sonar-media-eq.conf"
    conf.write_text("# broken old conf\nnothing useful\n")
    _run()
    new = conf.read_text()
    assert not _conf_is_outdated(new)
    assert "bq0" not in new
    assert (env / "sonar-media-eq.conf.bak").exists()


def test_current_conf_untouched(env):
    conf = env / "sonar-media-eq.conf"
    conf.write_text(FIXTURE.read_text())
    _run()
    first = conf.read_text()
    mtime = conf.stat().st_mtime_ns
    _run()
    assert conf.read_text() == first
    assert conf.stat().st_mtime_ns == mtime
