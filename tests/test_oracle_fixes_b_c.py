# SPDX-License-Identifier: GPL-3.0-or-later
"""Oracle findings: Aux sink missing while enabled (B); spatial hop in simple mode (C)."""
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from arctis_sound_manager import device_state
from arctis_sound_manager.core import CoreEngine
from arctis_sound_manager.core_watchdog import WatchdogMixin


def _engine(aux, known):
    eng = CoreEngine.__new__(CoreEngine)
    eng.logger = logging.getLogger("t")
    eng.general_settings = SimpleNamespace(aux_enabled=aux)
    eng.loopback_manager = MagicMock()
    eng.loopback_manager.specs.return_value = known
    eng._link_loopbacks = MagicMock()
    eng._queue_volume_restore = MagicMock()
    return eng


def _with_device():
    return patch.multiple(
        device_state, is_device_set=lambda: True,
        get_physical_out_game=lambda: "alsa_output.g",
        get_physical_out_chat=lambda: "alsa_output.c",
        get_channel_label=lambda: "Arctis")


def test_missing_aux_loopback_is_created():
    eng = _engine(True, {"game": object()})
    with _with_device(), patch.object(CoreEngine, "_read_eq_mode_is_sonar", return_value=False):
        assert eng.ensure_optional_loopbacks() == ["aux"]
    started = eng.loopback_manager.start.call_args[0][0]
    assert started.capture_name == "Arctis_Aux"
    eng._link_loopbacks.assert_called_once()


def test_nothing_started_when_aux_present_off_or_no_device():
    with _with_device(), patch.object(CoreEngine, "_read_eq_mode_is_sonar", return_value=False):
        eng = _engine(True, {"aux": object()})
        assert eng.ensure_optional_loopbacks() == []
        eng = _engine(False, {})
        assert eng.ensure_optional_loopbacks() == []
        eng.loopback_manager.start.assert_not_called()
    eng = _engine(True, {})
    with patch.object(device_state, "is_device_set", lambda: False):
        assert eng.ensure_optional_loopbacks() == []


def test_spatial_chain_expected_follows_eq_mode():
    with patch.object(CoreEngine, "_read_eq_mode_is_sonar", return_value=False):
        assert WatchdogMixin._spatial_chain_expected() is False
    with patch.object(CoreEngine, "_read_eq_mode_is_sonar", return_value=True):
        assert WatchdogMixin._spatial_chain_expected() is True
    with patch.object(CoreEngine, "_read_eq_mode_is_sonar", side_effect=OSError):
        assert WatchdogMixin._spatial_chain_expected() is True
