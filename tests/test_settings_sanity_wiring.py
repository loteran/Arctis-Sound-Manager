from types import SimpleNamespace
from unittest.mock import MagicMock

from arctis_sound_manager.core import CoreEngine
from arctis_sound_manager.core_health import current_settings_findings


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



def _redirect_gs(device='HDMI 0', preferred=''):
    gs = MagicMock()
    gs.external_output_device = ''
    gs.redirect_audio_on_disconnect = True
    gs.redirect_audio_on_disconnect_device = device
    gs.redirect_audio_on_disconnect_node = None
    gs.redirect_audio_on_disconnect_node_for = None
    gs.preferred_device = preferred
    gs.headset_idle_off_minutes = 0
    return gs


def _live_engine(gs):
    eng = _engine(gs)
    eng._settings_live_findings = []
    eng._find_all_hid_devices = MagicMock(return_value=[])
    return eng


def test_missing_disconnect_device_note_clears_once_the_device_appears():
    """At boot the HDMI output appeared seconds after the start-up check: the
    note stayed on the Channels page all session although the TV was there."""
    eng = _live_engine(_redirect_gs())
    eng._run_settings_sanity(SimpleNamespace(name='Arctis Nova Pro Wireless', vendor_id=0x1038))
    assert any('matches no output' in m for m in current_settings_findings(eng))

    hdmi = SimpleNamespace(name='alsa_output.pci-0000_09_00.1.hdmi-surround71',
                           description='HDMI', proplist={'node.nick': 'HDMI 0'})
    eng.pa_audio_manager.sink_list_wrapper.return_value = [hdmi]
    eng._recheck_settings_live()

    assert eng._settings_live_findings == []
    assert not any('matches no output' in m for m in current_settings_findings(eng))


def test_missing_disconnect_device_note_stays_while_device_is_absent():
    eng = _live_engine(_redirect_gs())
    eng._run_settings_sanity(SimpleNamespace(name='Arctis Nova Pro Wireless', vendor_id=0x1038))
    eng._recheck_settings_live()
    assert any('matches no output' in m for m in current_settings_findings(eng))


def test_preferred_device_note_clears_once_it_is_plugged_in():
    eng = _live_engine(_redirect_gs(device='', preferred='1038:12e0@1-2'))
    eng._run_settings_sanity(SimpleNamespace(name='Arctis Nova Pro Wireless', vendor_id=0x1038))
    assert any('preferred_device' in m for m in current_settings_findings(eng))

    eng.device_configurations = [SimpleNamespace(vendor_id=0x1038, product_ids=[0x12e0])]
    dev = SimpleNamespace(idVendor=0x1038, idProduct=0x12e0, bus=1, port_numbers=(2,))
    eng._find_all_hid_devices = MagicMock(return_value=[dev])
    eng._recheck_settings_live()

    assert eng._settings_live_findings == []
    assert not any('preferred_device=' in m for m in current_settings_findings(eng))


def test_recheck_is_rate_limited():
    eng = _live_engine(_redirect_gs())
    eng._run_settings_sanity(SimpleNamespace(name='Arctis Nova Pro Wireless', vendor_id=0x1038))
    eng._recheck_settings_live()
    eng.pa_audio_manager.sink_list_wrapper.reset_mock()
    eng._recheck_settings_live()
    eng.pa_audio_manager.sink_list_wrapper.assert_not_called()


def test_fix_notes_disappear_some_minutes_after_being_shown():
    from unittest.mock import patch
    from arctis_sound_manager import core_health
    eng = _live_engine(_redirect_gs(device=''))
    eng._settings_findings = ["external_output_device=... cleared"]
    eng._settings_findings_seen_at = None
    with patch.object(core_health.time, 'monotonic', return_value=1000.0):
        eng.note_settings_findings_seen()
    with patch.object(core_health.time, 'monotonic', return_value=1000.0 + 299):
        eng.note_settings_findings_seen()
    assert eng._settings_findings
    with patch.object(core_health.time, 'monotonic', return_value=1000.0 + 300):
        eng.note_settings_findings_seen()
    assert eng._settings_findings == []


def test_fix_notes_clock_starts_only_when_first_shown():
    eng = _live_engine(_redirect_gs(device=''))
    eng._settings_findings = ["x"]
    eng._settings_findings_seen_at = None
    assert current_settings_findings(eng) == ["x"]
    assert eng._settings_findings_seen_at is None
