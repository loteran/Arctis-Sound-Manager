# SPDX-License-Identifier: GPL-3.0-or-later
"""SetSetting on generic-mode settings re-applies them live (oracle finding)."""
import json
import logging
from unittest.mock import MagicMock, patch

import pytest

from arctis_sound_manager.dbus_service import ArctisManagerDbusSettingsService
from arctis_sound_manager.settings import GeneralSettings

_set = ArctisManagerDbusSettingsService.set_setting.__dict__["__DBUS_METHOD"].fn


def _svc(tmp_path, generic_on):
    svc = ArctisManagerDbusSettingsService.__new__(ArctisManagerDbusSettingsService)
    svc.core_engine = MagicMock()
    svc.core_engine.oled_manager = None
    svc.logger = logging.getLogger("t")
    with patch("arctis_sound_manager.settings.SETTINGS_FOLDER", tmp_path):
        svc.core_engine.general_settings = GeneralSettings()
    svc.core_engine.general_settings.generic_device_mode = generic_on
    return svc


class _SyncThread:
    def __init__(self, target, **kw):
        self.target = target

    def start(self):
        self.target()


@pytest.mark.parametrize("setting,value,generic_on,expected", [
    ("generic_output_device", "alsa_output.x", True, 1),
    ("generic_input_device", "alsa_input.x", True, 1),
    ("generic_output_device", "alsa_output.x", False, 0),
    ("generic_device_mode", False, True, 1),
    ("generic_device_mode", True, False, 1),
])
def test_generic_settings_reapply(tmp_path, setting, value, generic_on, expected):
    svc = _svc(tmp_path, generic_on)
    with patch("arctis_sound_manager.settings.SETTINGS_FOLDER", tmp_path), \
            patch("arctis_sound_manager.dbus_service.threading.Thread", _SyncThread):
        assert _set(svc, setting, json.dumps(value)) is True
    assert svc.core_engine.configure_virtual_sinks.call_count == expected
