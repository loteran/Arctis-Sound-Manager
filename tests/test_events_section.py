"""The Settings page's Events card: which events show, and how they're worded."""
from unittest.mock import MagicMock

import pytest

from arctis_sound_manager.gui import events_section as ev


@pytest.fixture()
def section(monkeypatch):
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    monkeypatch.setattr(ev.DbusWrapper, 'request_list_options', MagicMock())
    monkeypatch.setattr(ev.QEventsSection, '_read_autostart', staticmethod(lambda: True))
    monkeypatch.setattr(ev, '_t', lambda key, **kw: key + (str(sorted(kw.items())) if kw else ''))
    return ev.QEventsSection()


def _settings(general=None, device=None, config=None):
    g = {'redirect_audio_on_connect': True, 'redirect_audio_on_connect_channel': 0,
         'redirect_audio_on_disconnect': True, 'redirect_audio_on_disconnect_device': 'usb',
         'micro_autoswitch': 1, 'micro_alt_source': 'mic2', 'preset_sync_enabled': True}
    g.update(general or {})
    return {'general': g, 'device': device or {}, 'settings_config': config or {},
            'device_name': 'Arctis GameBuds'}


def _texts(row):
    return [(t, on) for t, on in row._state[2]]


def test_buds_wording_and_outcomes(section):
    section.update_status({'headset': {'left_bud_battery': {}}})
    section.update_settings(_settings(device={'pm_shutdown': 30, 'wear_sense': 1},
                                      config={'pm_shutdown': {'type': 'button_group', 'default_value': 30,
                                                              'values_mapping': {'30': '30_minutes'}},
                                              'wear_sense': {'type': 'toggle', 'default_value': 1,
                                                             'values': {'on': 1, 'off': 0},
                                                             'only_over': 'bluetooth'}}))
    rows = section._rows
    assert rows['connect']._state[0] == 'event_connect_title_buds'
    assert [on for _, on in _texts(rows['connect'])] == [True, True]
    assert _texts(rows['disconnect'])[1][0].startswith('event_mic_to')
    assert rows['idle']._state[0].startswith('event_idle_title_buds')
    assert _texts(rows['wear']) == [('event_wear_bt_only', False)]     # greyed: Bluetooth only
    assert rows['mute'].isHidden()                                      # no mic_status reported


def test_nothing_promised_that_will_not_happen(section):
    section.update_settings(_settings(general={'redirect_audio_on_disconnect_device': '',
                                               'micro_alt_source': ''},
                                      device={'pm_shutdown': 0},
                                      config={'pm_shutdown': {'type': 'button_group', 'default_value': 30,
                                                              'values_mapping': {0: 'never'}}}))
    rows = section._rows
    assert _texts(rows['disconnect']) == [('event_sound_no_device', False), ('event_mic_no_alt', False)]
    assert rows['idle']._state[0] == 'event_idle_title_never_headset'
    assert _texts(rows['idle']) == [('event_idle_stays_on_headset', False)]
    assert rows['wear'].isHidden()                                      # profile has no wear_sense


def test_mute_event_only_where_the_headset_reports_it(section):
    section.update_status({'headset': {'mic_status': {}}})
    section.update_settings(_settings(general={'micro_autoswitch': 2}))
    assert not section._rows['mute'].isHidden()
    assert _texts(section._rows['mute'])[0][1] is True
    assert _texts(section._rows['connect'])[1] == ('event_mic_unchanged', False)


def test_ids_are_shown_by_name_once_the_list_arrives(section):
    section.update_settings(_settings())
    assert "mic2" in _texts(section._rows['disconnect'])[1][0]
    section._on_options({'name': 'pulse_audio_sources', 'list': [{'id': 'mic2', 'name': 'Desk mic'}]})
    assert "Desk mic" in _texts(section._rows['disconnect'])[1][0]


def test_each_mic_switch_flips_only_its_own_bit(section, monkeypatch):
    from PySide6.QtCore import Qt
    sent = MagicMock()
    monkeypatch.setattr(ev.DbusWrapper, 'change_setting', sent)
    section.update_settings(_settings(general={'micro_autoswitch': 2}))   # mute only
    section._on_mic_toggled(ev._MIC_CONNECTION_BIT, Qt.CheckState.Checked)
    sent.assert_called_with('micro_autoswitch', 3)                       # mute + connection
    section._on_mic_toggled(ev._MIC_MUTE_BIT, Qt.CheckState.Unchecked)
    sent.assert_called_with('micro_autoswitch', 1)                       # connection only
    assert [t.toggle.isChecked() for t, _ in section._mic_toggles] == [True, True, False]


# ── Tile grid ─────────────────────────────────────────────────────────────────

def _tile(row):
    return row._tile_state


def test_tiles_list_only_what_happens(section):
    section.update_settings(_settings(general={'redirect_audio_on_disconnect': False}))
    title, lines = _tile(section._rows['connect'])
    assert title == 'event_tile_connect'
    assert [on for _, on in lines] == [True, True]
    # disconnect: sound not moved, mic switches → the tile shows the mic only
    shown = [t for t, on in _tile(section._rows['disconnect'])[1] if on]
    assert len(shown) == 1 and shown[0].startswith('event_tile_mic_to')
    assert section._rows['disconnect']._dot.text() == '●'


def test_a_tile_with_nothing_happening_says_so(section):
    section.update_settings(_settings(general={'redirect_audio_on_disconnect': False,
                                               'micro_autoswitch': 0}))
    row = section._rows['disconnect']
    assert row._dot.text() == '○'
    texts = [row._lines.itemAt(i).widget().text() for i in range(row._lines.count())]
    assert texts == ['event_tile_nothing']


def test_clicking_a_tile_opens_its_detail_and_again_closes_it(section):
    section.update_settings(_settings())
    connect, login = section._rows['connect'], section._rows['login']
    section._select('connect')
    assert not connect.detail.isHidden() and login.detail.isHidden()
    section._select('login')
    assert connect.detail.isHidden() and not login.detail.isHidden()
    section._select('login')
    assert login.detail.isHidden() and section._selected is None


def test_grid_holds_only_visible_tiles_in_order(section):
    section.update_settings(_settings())          # no mic_status or wear: 4 tiles (idle is always there)
    grid = section._grid
    placed = [grid.itemAt(i).widget() for i in range(grid.count())]
    rows = section._rows
    assert placed == [rows['connect'], rows['disconnect'], rows['idle'], rows['login']]
    assert grid.getItemPosition(grid.indexOf(rows['login']))[:2] == (1, 0)


def test_a_hidden_tile_closes_its_detail(section):
    section.update_status({'headset': {'mic_status': {}}})
    section.update_settings(_settings())
    section._select('mute')
    section.update_status({'headset': {}})
    assert section._rows['mute'].isHidden()
    assert section._selected is None and section._rows['mute'].detail.isHidden()


# ── ASM's own idle release (headset_idle_off_minutes, #180/#445) ──────────────

def test_idle_tile_shown_without_hardware_auto_off(section):
    section.update_settings(_settings())            # profile has no pm_shutdown
    row = section._rows['idle']
    assert not row.isHidden()
    assert _texts(row) == [('event_idle_asm_off', False)]
    assert _tile(row) == ('event_tile_idle_never', ())


def test_idle_tile_hidden_in_no_headset_mode(section):
    s = _settings()
    s['generic_device'] = {}
    section.update_settings(s)
    assert section._rows['idle'].isHidden()


def test_idle_release_alone_is_worded_on_tile_and_detail(section):
    section.update_settings(_settings(general={'headset_idle_off_minutes': 15}))
    row = section._rows['idle']
    assert row._state[0].startswith('event_idle_title_asm')
    assert [t.split('[')[0] for t, on in _texts(row) if on] == ['event_idle_asm_releases']
    title, lines = _tile(row)
    assert title.startswith('event_tile_idle') and lines[0][0].startswith('event_tile_idle_asm')
    assert row._dot.text() == '●'


def test_idle_release_adds_to_hardware_auto_off(section):
    section.update_settings(_settings(
        general={'headset_idle_off_minutes': 30}, device={'pm_shutdown': 30},
        config={'pm_shutdown': {'type': 'button_group', 'default_value': 30,
                                'values_mapping': {'30': '30_minutes'}}}))
    texts = [t.split('[')[0] for t, _ in _texts(section._rows['idle'])]
    assert texts == ['event_idle_off_headset', 'event_idle_asm_releases']


def test_idle_control_is_in_the_idle_detail_and_off_the_settings_page(section):
    from arctis_sound_manager.settings import GeneralSettings
    assert 'headset_idle_off_minutes' in ev.EVENT_GENERAL_KEYS
    config = next(c for c in GeneralSettings.settings_config if c.name == 'headset_idle_off_minutes')
    assert 0 in config.values_mapping and 60 in config.values_mapping
    assert any(getattr(p, '_keys', None) == ['headset_idle_off_minutes'] for p in section._panels)


def test_settings_page_hosts_the_events_card(monkeypatch):
    from arctis_sound_manager.gui import device_page, headset_page
    from arctis_sound_manager.gui.events_section import QEventsSection
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    monkeypatch.setattr(ev.DbusWrapper, 'request_list_options', MagicMock())
    monkeypatch.setattr(ev.QEventsSection, '_read_autostart', staticmethod(lambda: True))
    page = device_page.DevicePage()
    assert isinstance(page._events, QEventsSection)
    assert page._events.parentWidget() is not None
    page.update_settings(_settings())
    page.update_status({})
    page.apply_theme()
    assert not hasattr(headset_page.HeadsetPage, '_events_card')
