"""#460: an identity EQ (every band at 0 dB) loads the biquad-free pass-through."""
from __future__ import annotations

from pathlib import Path

import pytest

from arctis_sound_manager import sonar_to_pipewire as s2p
from arctis_sound_manager.eq_types import EqBand
from arctis_sound_manager.sonar_to_pipewire import (
    diff_filter_conf, generate_sonar_eq_conf,
)


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    conf_dir = tmp_path / "conf.d"
    conf_dir.mkdir()
    monkeypatch.setattr(s2p, "_CONF_DIR", conf_dir)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    monkeypatch.setattr(s2p, "_device_attached", lambda: True)
    return conf_dir


def _zero_bands():
    return [EqBand(freq=100.0, gain=0.0), EqBand(freq=1000.0, gain=0.0, q=1.0),
            EqBand(freq=8000.0, gain=0.0, type="highShelving")]


def _gen(bands, **kw):
    return generate_sonar_eq_conf("game", bands, 0.0, 0.0, 0.0, **kw)


def _apply(bands, **kw):
    """What the GUI worker does: returns (restart_needed, new_text)."""
    path = s2p._CONF_DIR / "sonar-game-eq.conf"
    old = path.read_text() if path.exists() else None
    new = _gen(bands, **kw)
    if old == new:
        return False, new
    return diff_filter_conf(old, new) is None, new


def test_neutral_bands_collapse_when_requested(env):
    text = _gen(_zero_bands(), collapse_neutral=True)
    assert "bq_" not in text and "label = copy" in text


def test_node_shape_identical_to_full_conf(env):
    full = _gen(_zero_bands(), collapse_neutral=False)
    flat = _gen(_zero_bands(), collapse_neutral=True)
    assert "bq_peaking" in full

    def keep(t):
        return [l for l in t.splitlines()
                if any(k in l for k in ("node.", "target.object", "audio.", "media.class",
                                        "priority"))]
    assert keep(full) == keep(flat)


def test_filtering_types_and_smart_volume_and_macros_are_not_flat(env):
    assert "bq_" in _gen([EqBand(freq=80.0, gain=0.0, type="highPass")],
                         collapse_neutral=True)
    assert "bq_" in _gen(_zero_bands(), collapse_neutral=True,
                         smart_volume={"enabled": True, "level": 50, "loudness": "balanced"})
    assert "bq_" in generate_sonar_eq_conf("game", _zero_bands(), 3.0, 0.0, 0.0,
                                           collapse_neutral=True)
    assert "bq_" in _gen(_zero_bands(), boost_db=2.0, collapse_neutral=True)
    b = _zero_bands()
    b[0].gain = 2.0
    assert "bq_" in _gen(b, collapse_neutral=True)


def test_default_is_sticky_to_existing_shape(env):
    # Full rack on disk: zero-gain edit keeps it (no shape change mid-drag).
    b = _zero_bands()
    b[1].gain = 1.0
    _gen(b)
    b[1].gain = 0.0
    restart, text = _apply(b)
    assert not restart and "bq_" in text


def test_drag_away_from_flat_is_one_restart_then_live(env):
    _gen(_zero_bands(), collapse_neutral=True)  # flat on disk
    b = _zero_bands()
    restarts = 0
    for gain in (0.0, 0.5, 1.0, 1.5, 0.0, -1.0, 0.0, 2.0):
        b[1].gain = gain
        r, _ = _apply(b)
        restarts += r
    # flat -> 0.5 is the only structural step; later edits (through 0 dB
    # included) ride set-param because the full rack stays on disk.
    assert restarts == 1


def test_flat_edit_while_flat_is_idempotent(env):
    _gen(_zero_bands())  # no file yet -> full
    s2p._write_conf(env / "sonar-game-eq.conf", _gen(_zero_bands(), collapse_neutral=True))
    restart, _ = _apply(_zero_bands())
    assert restart is False
    b = _zero_bands()
    b.append(EqBand(freq=500.0, gain=0.0))  # new band at 0 dB: still identical
    restart, text = _apply(b)
    assert restart is False and "bq_" not in text


def test_stale_check_collapses_once_and_is_stable(env, monkeypatch):
    # Reporter's state: full rack on disk, saved state all zeros.
    _gen(_zero_bands(), collapse_neutral=False)
    path = env / "sonar-game-eq.conf"
    assert "bq_" in path.read_text()
    assert s2p.eq_state_is_neutral("game")

    monkeypatch.setattr(s2p, "_filter_chain_safe_mode", False)
    monkeypatch.setattr(s2p, "_get_physical_out_game", lambda: "alsa_output.t")
    monkeypatch.setattr(s2p, "_get_physical_out_chat", lambda: "alsa_output.t")
    # exercise the regeneration path used by the stale check
    s2p._regenerate_eq_conf("game", path, "effect_input.sonar-game-eq", s2p._SURROUND,
                            8, s2p._CHANNEL_POSITION["game"], True, s2p._log, "identity EQ")
    first = path.read_text()
    assert "bq_" not in first and s2p._conf_is_flat_bypass(path)
    s2p._regenerate_eq_conf("game", path, "effect_input.sonar-game-eq", s2p._SURROUND,
                            8, s2p._CHANNEL_POSITION["game"], True, s2p._log, "again")
    assert path.read_text() == first
    # State was kept: a later non-neutral apply still rebuilds the full chain.
    b = _zero_bands()
    b[0].gain = 3.0
    assert "bq_" in _gen(b)


def test_non_neutral_state_is_not_collapsed(env):
    b = _zero_bands()
    b[0].gain = 3.0
    _gen(b)
    assert not s2p.eq_state_is_neutral("game")
