# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""The OLED can show the base station's spare battery and the ANC mode.

Both values were already read from the Nova Pro Wireless status
(`charge_slot_battery_charge`, `noise_cancelling`) and shown in the GUI, but
never reached the screen of the base station itself. Each is an orderable row,
off by default, and drawn only when the device has something to say.
"""
from __future__ import annotations

import pytest

from arctis_sound_manager.oled_renderer import OledRenderer
from arctis_sound_manager.settings import GeneralSettings

from tests.test_oled_battery_states import _render_params
from arctis_sound_manager.oled_manager import OledManager


@pytest.fixture(autouse=True)
def _no_hardware(monkeypatch):
    monkeypatch.setattr(OledManager, "set_brightness", lambda *a, **k: None)


def _render(**kwargs):
    base = dict(
        battery_percent=80, charging=False, time_str="12:00",
        active_profile="P", show_time=False, show_battery=False,
        show_profile=False, show_eq=False, show_mic_status=False,
        show_sonar_mode=False, show_media=False,
        display_order=['spare_battery', 'anc'],
    )
    base.update(kwargs)
    image, _ = OledRenderer().render_status_image(**base)
    return image


def _lit(image) -> int:
    return sum(1 for b in image.tobytes() if b)


@pytest.mark.parametrize("mode,label", [
    ("on", "ANC: On"),
    ("off", "ANC: Off"),
    ("transparent", "ANC: Transparency"),   # Nova Pro Wireless / Omni
    ("transparency", "ANC: Transparency"),  # Nova Elite
    ("", ""),
    (None, ""),
])
def test_anc_label(mode, label):
    assert OledRenderer.anc_label(mode) == label


def test_rows_off_by_default_draw_nothing():
    assert _lit(_render(spare_battery_percent=60, anc_mode="on")) == 0


def test_spare_battery_row_is_drawn_when_enabled():
    assert _lit(_render(show_spare_battery=True, spare_battery_percent=60)) > 0


def test_spare_battery_row_needs_a_reading():
    """-1 is what a device without a spare battery reports."""
    assert _lit(_render(show_spare_battery=True, spare_battery_percent=-1)) == 0


def test_anc_row_is_drawn_when_enabled():
    assert _lit(_render(show_anc=True, anc_mode="on")) > 0


def test_anc_row_needs_a_known_mode():
    assert _lit(_render(show_anc=True, anc_mode="")) == 0


def test_natural_height_counts_the_new_rows():
    """The buffer must grow with the rows, or the scroll cuts them off."""
    r = OledRenderer(height=10)
    image, _ = r.render_status_image(
        battery_percent=80, charging=False, time_str="12:00", active_profile="P",
        show_time=False, show_battery=False, show_profile=False, show_eq=False,
        show_mic_status=False, show_sonar_mode=False, show_media=False,
        display_order=['spare_battery', 'anc'],
        show_spare_battery=True, spare_battery_percent=50,
        show_anc=True, anc_mode="transparent",
    )
    assert image.height == 1 + (10 + 3) * 2  # default size 10 for both rows


def test_manager_passes_both_values(monkeypatch):
    params = _render_params(monkeypatch, {
        "headset_power_status": "online",
        "headset_battery_charge": 70,
        "charge_slot_battery_charge": 100,
        "noise_cancelling": "transparent",
    })
    assert params["spare_battery_percent"] == 100
    assert params["anc_mode"] == "transparent"


def test_anc_is_dropped_while_the_headset_is_off(monkeypatch):
    """The base only remembers the last mode; the spare battery stays valid."""
    params = _render_params(monkeypatch, {
        "headset_power_status": "offline",
        "charge_slot_battery_charge": 40,
        "noise_cancelling": "on",
    })
    assert params["anc_mode"] == ""
    assert params["spare_battery_percent"] == 40


def test_device_without_the_values(monkeypatch):
    params = _render_params(monkeypatch, {"headset_battery_charge": 70})
    assert params["spare_battery_percent"] == -1
    assert params["anc_mode"] == ""


def test_saved_display_order_gains_the_new_rows():
    """An existing settings file predates the rows; they get appended."""
    gs = GeneralSettings(oled_display_order=['weather', 'profile'])
    assert 'spare_battery' in gs.oled_display_order
    assert 'anc' in gs.oled_display_order
    assert gs.oled_show_spare_battery is False
    assert gs.oled_show_anc is False


# ── Beside the temperature ──────────────────────────────────────────────────
# With the city hidden, the weather row has free space on its right. Spare
# battery and ANC go there instead of taking two body rows.

from types import SimpleNamespace  # noqa: E402


def _weather(temp=3.5, city="Berlin"):
    return SimpleNamespace(icon_id=1, temp=temp, unit_label="°C", city=city)


def _side(**kwargs):
    base = dict(
        weather=_weather(), order=['weather', 'spare_battery', 'anc'],
        show_weather_city=False, sz_weather_tmp=20,
        spare_percent=100, sz_spare=8, anc_mode="transparent", sz_anc=8,
    )
    base.update(kwargs)
    return [item[0] for item in OledRenderer()._weather_side_items(**base)]


def test_both_go_beside_the_temperature_when_the_city_is_hidden():
    assert _side() == ["spare", "anc"]


def test_a_shown_city_keeps_its_place():
    assert _side(show_weather_city=True) == []


def test_a_hidden_city_with_no_name_counts_as_hidden():
    assert _side(show_weather_city=True, weather=_weather(city="")) == ["spare", "anc"]


def test_too_wide_a_temperature_keeps_the_rows():
    assert _side(weather=_weather(temp=-12.5)) == []


def test_too_tall_for_the_row_keeps_the_rows():
    assert _side(sz_spare=14, sz_anc=14) == []


def test_no_weather_no_side():
    assert _side(weather=None) == []
    assert _side(order=['spare_battery', 'anc']) == []


def test_moved_items_take_no_row_of_their_own():
    """Same body height with and without the two items: they sit in the
    weather row, which keeps its height."""
    def height(**kw):
        image, _ = OledRenderer(height=10).render_status_image(
            battery_percent=80, charging=False, time_str="12:00", active_profile="P",
            show_time=False, show_battery=False, show_profile=False, show_eq=False,
            show_mic_status=False, show_sonar_mode=False, show_media=False,
            weather=_weather(), show_weather_city=False,
            display_order=['weather', 'spare_battery', 'anc'], **kw)
        return image.height
    assert height(show_spare_battery=True, spare_battery_percent=50,
                  show_anc=True, anc_mode="on") == height()


@pytest.mark.parametrize("percent,text", [(0, "--"), (10, "10%"), (100, "100%")])
def test_spare_level_zero_reads_as_dashes(percent, text):
    """0 is both an empty slot and a flat battery; the device cannot tell."""
    assert OledRenderer.spare_battery_text(percent) == text


def test_spare_level_zero_is_still_drawn():
    assert _lit(_render(show_spare_battery=True, spare_battery_percent=0)) > 0


def test_default_sizes_fit_beside_a_negative_temperature():
    """Size 10 (readable digits) still fits next to '-3.5°C'."""
    assert _side(weather=_weather(temp=-3.5), sz_spare=10, sz_anc=10) == ["spare", "anc"]


def test_new_settings_default_to_readable_sizes():
    gs = GeneralSettings()
    assert gs.oled_font_spare_battery == 10
    assert gs.oled_font_anc == 10
