from types import SimpleNamespace
from unittest.mock import MagicMock

from arctis_sound_manager.core import CoreEngine


def _engine(gs):
    eng = CoreEngine.__new__(CoreEngine)
    eng.general_settings = gs
    eng._settings_findings = []
    eng._settings_sanity_key = None
    eng.logger = MagicMock()
    eng.pa_audio_manager = MagicMock()
    eng.pa_audio_manager.sink_list_wrapper.return_value = [
        SimpleNamespace(name='alsa_output.usb-SteelSeries', description='Arctis Nova Pro Omni')]
    eng.device_configurations = []
    return eng


def test_external_output_equal_to_device_name_is_cleared_and_persisted():
    gs = MagicMock()
    gs.external_output_device = 'Arctis Nova Pro Omni'
    gs.redirect_audio_on_disconnect_device = ''
    gs.preferred_device = ''
    gs.headset_idle_off_minutes = 0
    eng = _engine(gs)
    cfg = SimpleNamespace(name='Arctis Nova Pro Omni', vendor_id=0x1038)

    eng._run_settings_sanity(cfg, 'alsa_output.usb-SteelSeries')

    assert gs.external_output_device == ''
    gs.write_to_file.assert_called_once()
    assert any('external_output_device' in m for m in eng._settings_findings)
    # once per session: a second call does nothing
    gs.write_to_file.reset_mock()
    eng._run_settings_sanity(cfg)
    gs.write_to_file.assert_not_called()


def test_failure_never_raises():
    eng = _engine(MagicMock())
    eng.pa_audio_manager.sink_list_wrapper.side_effect = RuntimeError('boom')
    eng._run_settings_sanity(SimpleNamespace(name='x', vendor_id=1))
