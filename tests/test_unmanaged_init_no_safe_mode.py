# SPDX-License-Identifier: GPL-3.0-or-later
"""#320: "could not start filter-chain" is not "filter-chain crashed"."""
from unittest.mock import patch

from arctis_sound_manager import service_control as sc
from arctis_sound_manager import sonar_to_pipewire as s2p


def _armed(tmp_path, monkeypatch):
    conf = tmp_path / "conf"
    conf.mkdir()
    (conf / sorted(s2p._ASM_CONF_NAMES)[0]).write_text("x")
    monkeypatch.setattr(s2p, "_CONF_DIR", conf)
    monkeypatch.setattr(s2p, "_filter_chain_safe_mode", False)


def test_unmanaged_init_never_enters_safe_mode(tmp_path, monkeypatch):
    _armed(tmp_path, monkeypatch)
    with patch.object(sc, "can_manage", return_value=False), \
            patch.object(s2p, "_enter_filter_chain_safe_mode") as enter:
        assert s2p.ensure_filter_chain_healthy() is True
    enter.assert_not_called()


def test_failed_start_command_is_not_a_crash_loop(tmp_path, monkeypatch):
    _armed(tmp_path, monkeypatch)
    with patch.object(sc, "can_manage", return_value=True), \
            patch.object(sc, "is_active", return_value=False), \
            patch.object(sc, "start", return_value=False), \
            patch.object(s2p, "_enter_filter_chain_safe_mode") as enter:
        assert s2p.ensure_filter_chain_healthy() is True
    enter.assert_not_called()


def test_started_but_never_active_is_still_a_crash_loop(tmp_path, monkeypatch):
    _armed(tmp_path, monkeypatch)
    with patch.object(sc, "can_manage", return_value=True), \
            patch.object(sc, "is_active", return_value=False), \
            patch.object(sc, "start", return_value=True), \
            patch.object(s2p, "_poll_filter_chain_stable", return_value=False), \
            patch.object(s2p, "_enter_filter_chain_safe_mode") as enter:
        assert s2p.ensure_filter_chain_healthy() is False
    enter.assert_called_once()


def test_restart_that_cannot_be_issued_is_not_a_crash_loop(monkeypatch):
    monkeypatch.setattr(s2p, "_filter_chain_safe_mode", False)
    with patch.object(sc, "can_manage", return_value=True), \
            patch.object(sc, "restart", return_value=False), \
            patch.object(s2p, "_enter_filter_chain_safe_mode") as enter:
        s2p._restart_filter_chain()
    enter.assert_not_called()


def test_openrc_detected_and_not_manageable(monkeypatch):
    from arctis_sound_manager import init_system
    init_system.detect_init.cache_clear()
    try:
        with patch("arctis_sound_manager.init_system.Path") as P, \
                patch("arctis_sound_manager.init_system.shutil.which",
                      side_effect=lambda n: "/usr/bin/rc-service" if n == "rc-service" else None):
            P.return_value.read_text.return_value = "openrc-init\n"
            assert init_system.detect_init() == "openrc"
    finally:
        init_system.detect_init.cache_clear()
