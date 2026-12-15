"""settings_sanity: contradictions in GeneralSettings are found and repaired."""
from arctis_sound_manager import settings_sanity as ss
from arctis_sound_manager.settings import GeneralSettings

KW = dict(headset_names={'Arctis Nova Pro Omni'}, connected_device_ids={'1038:12e0'}, available_sinks=set())


def _gs(**values):
    gs = GeneralSettings()
    for k, v in values.items():
        setattr(gs, k, v)
    return gs


def test_clean_settings_have_no_findings():
    assert ss.check(_gs(), **KW) == []


def test_output_naming_the_headset_is_cleared():
    gs = _gs(external_output_device='arctis nova pro omni',
             redirect_audio_on_disconnect_device='Arctis_Game')
    findings = ss.check(gs, **KW)
    assert {(f.key, f.action) for f in findings} == {
        ('external_output_device', 'cleared'), ('redirect_audio_on_disconnect_device', 'cleared')}
    assert ss.apply(gs, findings) is True
    assert gs.external_output_device == '' and gs.redirect_audio_on_disconnect_device == ''
    assert ss.apply(gs, findings) is False          # idempotent


def test_sonar_sink_counts_as_the_headset():
    gs = _gs(external_output_device='effect_input.sonar-gaming')
    assert ss.check(gs, **KW)[0].action == 'cleared'


def test_real_other_output_is_left_alone():
    assert ss.check(_gs(external_output_device='alsa_output.hdmi'), **KW) == []


def test_unconnected_preferred_device_is_kept_but_reported():
    gs = _gs(preferred_device='1038:1294')
    findings = ss.check(gs, **KW)
    assert [(f.key, f.action) for f in findings] == [('preferred_device', 'kept')]
    assert ss.apply(gs, findings) is False and gs.preferred_device == '1038:1294'
    assert ss.check(_gs(preferred_device='1038:12e0'), **KW) == []


def test_negative_idle_minutes_reset_but_unusual_positive_kept():
    gs = _gs(headset_idle_off_minutes=-5)
    findings = ss.check(gs, **KW)
    assert findings[0].key == 'headset_idle_off_minutes' and findings[0].action == 'reset'
    ss.apply(gs, findings)
    assert gs.headset_idle_off_minutes == 0
    assert ss.check(_gs(headset_idle_off_minutes=7), **KW) == []


def test_out_of_range_slider_is_reset_to_default():
    gs = _gs(oled_brightness=99)
    findings = ss.check(gs, **KW)
    assert [(f.key, f.action) for f in findings] == [('oled_brightness', 'reset')]
    ss.apply(gs, findings)
    assert gs.oled_brightness == 8


def test_preferred_device_on_another_port_is_not_reported():
    kw = dict(KW, connected_device_ids={'1038:12e0@1-2'})
    assert ss.check(_gs(preferred_device='1038:12e0@6-6.1'), **kw) == []


def test_preferred_device_is_reported_when_two_units_of_that_model_are_plugged():
    kw = dict(KW, connected_device_ids={'1038:12e0@1-2', '1038:12e0@1-3'})
    findings = ss.check(_gs(preferred_device='1038:12e0@6-6.1'), **kw)
    assert [f.key for f in findings] == ['preferred_device']
