# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later
"""Headset page: what happens automatically, organised by event.

The settings that react to something — the headset connecting or
disconnecting, its mic being muted, nobody using it for a while, a bud taken
out, logging in — used to be spread over the Settings page and the Headset
page as bare switches, and what they did together, and when, was left to be
guessed. Here each event is a row: when it happens, and in a sentence built
from the current settings what will happen then. "Change" opens the same
controls as before, in place.

The controls are ordinary QSettingsWidget panels, so a change is saved
exactly as it was from the other pages; this module only decides which
events apply and words their outcome.
"""
from __future__ import annotations

import html
import os
from typing import Any

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (QFrame, QGridLayout, QHBoxLayout, QLabel, QScrollArea,
                               QSizePolicy, QVBoxLayout, QWidget)

import arctis_sound_manager.gui.theme as _theme
from arctis_sound_manager.gui.components import (HEADPHONE_ICON, IMAGES_DIR, MIC_ICON,
                                                 SvgIconWidget)
from arctis_sound_manager.gui.dbus_wrapper import DbusWrapper
from arctis_sound_manager.gui.headset_cards import POWER_ICON
from arctis_sound_manager.gui.qt_widgets.q_dual_state import QDualState
from arctis_sound_manager.gui.settings_widget import QSettingsWidget
from arctis_sound_manager.i18n import I18n

CLOCK_ICON = os.path.join(IMAGES_DIR, "clock_icon.svg")
EARBUD_ICON = os.path.join(IMAGES_DIR, "earbud_icon.svg")
LOGIN_ICON = os.path.join(IMAGES_DIR, "login_icon.svg")

# Shown here and nowhere else: the Settings page and the Headset page's own
# cards leave these out.
EVENT_GENERAL_KEYS = (
    'redirect_audio_on_connect', 'redirect_audio_on_connect_channel',
    'redirect_audio_on_disconnect', 'redirect_audio_on_disconnect_device',
    'micro_autoswitch', 'micro_alt_source', 'preset_sync_enabled',
    'headset_idle_off_minutes',
)
EVENT_DEVICE_KEYS = ('pm_shutdown', 'auto_off_time_minutes', 'wear_sense')

# micro_autoswitch values (settings.py): 0 off, 1 on (dis)connection, 2 on
# mute, 3 both — see core.resolve_mic_autoswitch_target. Two independent
# switches in one number: bit 1 is (dis)connection, bit 2 is mute, so each
# event row gets a plain on/off for its own bit instead of the four-way list.
_MIC_CONNECTION_BIT = 1
_MIC_MUTE_BIT = 2
_MIC_ON_CONNECTION = (1, 3)
_MIC_ON_MUTE = (2, 3)
_REDIRECT_CHANNELS = {0: 'redirect_channel_media', 1: 'redirect_channel_game',
                      2: 'redirect_channel_chat'}


def _t(key: str, **values: str) -> str:
    text = I18n.translate('ui', key)
    return text.format(**{k: html.escape(v) for k, v in values.items()}) if values else text


def _mapped(mapping: dict | None, value: Any) -> str | None:
    """values_mapping[value], whether the keys came through as ints or (JSON) strings."""
    if not mapping:
        return None
    for key, label in mapping.items():
        try:
            if int(key) == int(value):
                return label
        except (TypeError, ValueError):
            continue
    return None


def _int_or_zero(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _minutes_text(minutes: int) -> str:
    """"10 minutes", lower-cased and worded like the other duration labels."""
    label = '1_minute' if minutes == 1 else f'{minutes}_minutes'
    return I18n.translate('settings_values', label).lower()


def _row_qss() -> str:
    """The detail area's own sheet: the card's base styles in the darker
    colour, so labels, panels and setting rows inside it don't paint
    card-coloured bands across it."""
    from arctis_sound_manager.gui.headset_cards import card_contents_qss
    c = _theme.c
    base = card_contents_qss().replace(c('BG_CARD'), c('BG_MAIN'))
    return base + f"""
        QFrame#eventDetail {{
            background-color: {c('BG_MAIN')}; border: 1px solid {c('ACCENT')};
            border-radius: 10px;
        }}
        QLabel#eventTitle {{ color: {c('TEXT_PRIMARY')}; font-size: 11.5pt; font-weight: bold; }}
        QLabel#eventWhen {{ color: {c('TEXT_SECONDARY')}; font-size: 9pt; }}
        QLabel#eventArrowOn {{ color: {c('ACCENT')}; font-size: 11pt; font-weight: bold; }}
        QLabel#eventArrowOff {{ color: {c('TEXT_SECONDARY')}; font-size: 11pt; font-weight: bold; }}
        QLabel#eventTextOn {{ color: {c('TEXT_PRIMARY')}; font-size: 10.5pt; }}
        QLabel#eventTextOff {{ color: {c('TEXT_SECONDARY')}; font-size: 10.5pt; }}
        QFrame#eventSep {{ background-color: {c('BORDER')}; border: none; }}
    """


def _tile_qss(selected: bool) -> str:
    c = _theme.c
    border = f"2px solid {c('ACCENT')}" if selected else f"1px solid {c('BORDER')}"
    hover = c('ACCENT') if selected else c('TEXT_SECONDARY')
    return f"""
        QFrame#eventTile {{
            background-color: {c('BG_MAIN')}; border: {border}; border-radius: 10px;
        }}
        QFrame#eventTile:hover {{ border-color: {hover}; }}
        QLabel {{ background: transparent; border: none; }}
        QLabel#tileTitle {{ color: {c('TEXT_PRIMARY')}; font-size: 10.5pt; font-weight: bold; }}
        QLabel#tileDotOn {{ color: {c('ACCENT')}; font-size: 10pt; }}
        QLabel#tileDotOff {{ color: {c('TEXT_SECONDARY')}; font-size: 10pt; }}
        QLabel#tileLineOn {{ color: {c('TEXT_PRIMARY')}; font-size: 9.5pt; }}
        QLabel#tileLineOff {{ color: {c('TEXT_SECONDARY')}; font-size: 9.5pt; }}
    """


def _events_qss() -> str:
    return f"QLabel#eventsIntro {{ color: {_theme.c('TEXT_SECONDARY')}; font-size: 10pt; }}"


class _EventDetail(QFrame):
    """Below the grid, for the selected tile: the event in full — when it
    happens, every outcome as a sentence — and its controls."""

    def __init__(self, icon_path: str, panels: list[QWidget], parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("eventDetail")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.active = True

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(6)

        head = QHBoxLayout()
        head.setSpacing(12)
        self.icon = SvgIconWidget(icon_path, _theme.c('ACCENT'), size=24)
        head.addWidget(self.icon, 0, Qt.AlignmentFlag.AlignTop)
        titles = QVBoxLayout()
        titles.setSpacing(1)
        self.title = QLabel()
        self.title.setObjectName("eventTitle")
        titles.addWidget(self.title)
        self.when = QLabel()
        self.when.setObjectName("eventWhen")
        self.when.setWordWrap(True)
        titles.addWidget(self.when)
        head.addLayout(titles, 1)
        layout.addLayout(head)

        body = QVBoxLayout()
        body.setContentsMargins(36, 4, 0, 0)
        body.setSpacing(4)
        self.outcomes = QVBoxLayout()
        self.outcomes.setSpacing(4)
        body.addLayout(self.outcomes)
        sep = QFrame()
        sep.setObjectName("eventSep")
        sep.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        sep.setFixedHeight(1)
        body.addSpacing(6)
        body.addWidget(sep)
        body.addSpacing(4)
        for panel in panels:
            body.addWidget(panel)
        layout.addLayout(body)

    def set_outcomes(self, outcomes: list[tuple[str, bool]]) -> None:
        while self.outcomes.count():
            item = self.outcomes.takeAt(0)
            if item.widget() is not None:
                item.widget().hide()
                item.widget().deleteLater()
        for text, on in outcomes:
            line = QWidget()
            row = QHBoxLayout(line)
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(8)
            arrow = QLabel("→")
            arrow.setObjectName("eventArrowOn" if on else "eventArrowOff")
            arrow.setFixedWidth(16)
            row.addWidget(arrow, 0, Qt.AlignmentFlag.AlignTop)
            label = QLabel(text)
            label.setObjectName("eventTextOn" if on else "eventTextOff")
            label.setTextFormat(Qt.TextFormat.RichText)
            label.setWordWrap(True)
            row.addWidget(label, 1)
            self.outcomes.addWidget(line)

    def recolor(self) -> None:
        self.setStyleSheet(_row_qss())
        self.icon.set_color(_theme.c('ACCENT') if self.active else _theme.c('TEXT_SECONDARY'))


class _EventRow(QFrame):
    """One event as a tile of the grid: icon, a short name, a dot that says
    whether anything happens, and the outcomes in a few words. Clicking it
    opens its :class:`_EventDetail` under the grid."""

    clicked = Signal()

    def __init__(self, icon_path: str, panels: list[QWidget], parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("eventTile")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(170)
        self._active = True
        self._selected = False
        self._state: tuple | None = None
        self._tile_state: tuple | None = None
        self.detail = _EventDetail(icon_path, panels)
        self.detail.setVisible(False)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(4)
        head = QHBoxLayout()
        head.setSpacing(8)
        self._icon_path = icon_path
        self._icon = SvgIconWidget(icon_path, _theme.c('ACCENT'), size=20)
        head.addWidget(self._icon, 0, Qt.AlignmentFlag.AlignVCenter)
        self._title = QLabel()
        self._title.setObjectName("tileTitle")
        self._title.setWordWrap(True)
        head.addWidget(self._title, 1)
        self._dot = QLabel("●")
        self._dot.setObjectName("tileDotOn")
        head.addWidget(self._dot, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(head)
        self._lines = QVBoxLayout()
        self._lines.setContentsMargins(28, 0, 0, 0)
        self._lines.setSpacing(1)
        layout.addLayout(self._lines)
        layout.addStretch(1)

    # ── Clicks ───────────────────────────────────────────────────────────────

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event) -> None:
        if event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.clicked.emit()
            return
        super().keyPressEvent(event)

    def set_selected(self, selected: bool) -> None:
        self._selected = selected
        self.detail.setVisible(selected and not self.isHidden())
        self.setStyleSheet(_tile_qss(selected))

    # ── Content ──────────────────────────────────────────────────────────────

    def set_content(self, title: str, when: str, outcomes: list[tuple[str, bool]],
                    tile_title: str = '', tile_lines: list[tuple[str, bool]] | None = None) -> None:
        """*outcomes*: (sentence, happens), shown in the detail; one that does
        not happen is greyed. *tile_lines*: the same in a few words, for the
        tile — only the ones that happen are listed."""
        state = (title, when, tuple(outcomes))
        tile_state = (tile_title or title, tuple(tile_lines or ()))
        if state == self._state and tile_state == self._tile_state:
            return                      # pushed every second; rebuild on change only
        self._state, self._tile_state = state, tile_state
        self._active = any(on for _, on in outcomes)

        detail = self.detail
        detail.active = self._active
        detail.title.setText(title)
        detail.when.setText(when)
        detail.when.setVisible(bool(when))
        detail.set_outcomes(outcomes)

        self._title.setText(tile_state[0])
        self._dot.setText("●" if self._active else "○")
        self._dot.setObjectName("tileDotOn" if self._active else "tileDotOff")
        while self._lines.count():
            item = self._lines.takeAt(0)
            if item.widget() is not None:
                item.widget().hide()
                item.widget().deleteLater()
        lines = [(text, on) for text, on in tile_state[1] if on] or [(_t('event_tile_nothing'), False)]
        for text, on in lines:
            label = QLabel(text)
            label.setObjectName("tileLineOn" if on else "tileLineOff")
            label.setTextFormat(Qt.TextFormat.RichText)
            label.setWordWrap(True)
            self._lines.addWidget(label)
        self.recolor()

    def set_icon(self, icon_path: str) -> None:
        """Earbuds or a headset: the picture follows the device."""
        if icon_path != self._icon_path:
            self._icon_path = icon_path
            self._icon._svg_path = icon_path
            self.detail.icon._svg_path = icon_path
            self.recolor()

    def recolor(self) -> None:
        self.setStyleSheet(_tile_qss(self._selected))
        colour = _theme.c('ACCENT') if self._active else _theme.c('TEXT_SECONDARY')
        self._icon.set_color(colour)
        self.detail.recolor()


class QEventsSection(QWidget):
    """The Headset page's Events card body. Fed the daemon's settings and
    status pushes like the rest of the page."""

    _sig_options = Signal(object)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._settings: dict = {}
        self._buds = False
        self._has_mic_status = False
        self._options: dict[str, dict[str, str]] = {}   # list name -> {id: label}
        self._requested: set[tuple[str, str]] = set()
        self._sig_options.connect(self._on_options)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        intro = QLabel(_t('events_intro_tiles'))
        intro.setObjectName("eventsIntro")
        intro.setWordWrap(True)
        layout.addWidget(intro)

        self._panels: list[QSettingsWidget] = []

        def panel(section: str, *keys: str, labels: dict | None = None) -> QSettingsWidget:
            widget = QSettingsWidget(None, None, section, keys=keys, compact=True, labels=labels)
            self._panels.append(widget)
            return widget

        def switch_row(caption: str, on_toggled) -> tuple[QWidget, QDualState]:
            """A captioned on/off laid out like a QSettingsWidget toggle row."""
            toggle = QDualState(off_text=I18n.translate('settings_values', 'off'),
                                on_text=I18n.translate('settings_values', 'on'),
                                init_state='left', accent=True)
            toggle.checkStateChanged.connect(on_toggled)
            row = QWidget()
            h = QHBoxLayout(row)
            h.setContentsMargins(0, 4, 0, 4)
            label = QLabel(caption)
            label.setFixedWidth(200)
            label.setWordWrap(True)
            h.addWidget(label)
            h.addWidget(toggle)
            h.addStretch(1)
            return row, toggle

        move, to, to_channel = _t('event_ctl_move_sound'), _t('event_ctl_to'), _t('event_ctl_to_channel')
        self._mic_toggles: list[tuple[QDualState, int]] = []

        def mic_rows(bit: int) -> list[QWidget]:
            row, toggle = switch_row(_t('event_ctl_switch_mic'),
                                     lambda state, b=bit: self._on_mic_toggled(b, state))
            self._mic_toggles.append((toggle, bit))
            return [row, panel('general', 'micro_alt_source', labels={'micro_alt_source': to})]

        autostart_row, self._autostart_toggle = switch_row(
            _t('event_ctl_start_asm'), self._on_autostart_toggled)
        self._autostart = self._read_autostart()
        self._autostart_toggle.set_state('right' if self._autostart else 'left')

        self._rows = {
            'connect': _EventRow(HEADPHONE_ICON, [
                panel('general', 'redirect_audio_on_connect', 'redirect_audio_on_connect_channel',
                      labels={'redirect_audio_on_connect': move,
                              'redirect_audio_on_connect_channel': to_channel}),
                *mic_rows(_MIC_CONNECTION_BIT)]),
            'disconnect': _EventRow(POWER_ICON, [
                panel('general', 'redirect_audio_on_disconnect', 'redirect_audio_on_disconnect_device',
                      labels={'redirect_audio_on_disconnect': move,
                              'redirect_audio_on_disconnect_device': to}),
                *mic_rows(_MIC_CONNECTION_BIT)]),
            'mute': _EventRow(MIC_ICON, mic_rows(_MIC_MUTE_BIT)),
            'idle': _EventRow(CLOCK_ICON, [panel(
                'device', 'pm_shutdown', 'auto_off_time_minutes',
                labels={'pm_shutdown': _t('event_ctl_turn_off_after'),
                        'auto_off_time_minutes': _t('event_ctl_turn_off_after')}),
                # The software half (#180/#445): works for every headset,
                # including those whose profile has no hardware auto-off.
                panel('general', 'headset_idle_off_minutes',
                      labels={'headset_idle_off_minutes': _t('event_ctl_idle_release')})]),
            'wear': _EventRow(HEADPHONE_ICON, [panel(
                'device', 'wear_sense', labels={'wear_sense': _t('event_ctl_wear')})]),
            'login': _EventRow(LOGIN_ICON, [autostart_row, panel(
                'general', 'preset_sync_enabled',
                labels={'preset_sync_enabled': _t('event_ctl_download_presets')})]),
        }
        self._grid = QGridLayout()
        self._grid.setSpacing(8)
        layout.addLayout(self._grid)
        self._columns = 3
        self._selected: str | None = None
        for name, row in self._rows.items():
            row.setVisible(False)
            row.clicked.connect(lambda n=name: self._select(n))
            layout.addWidget(row.detail)
        self._relayout()
        self.apply_theme()

    # ── Grid ──────────────────────────────────────────────────────────────────

    def _visible_rows(self) -> list[_EventRow]:
        return [row for row in self._rows.values() if not row.isHidden()]

    def _relayout(self) -> None:
        """Visible tiles in reading order, *self._columns* per line."""
        for row in self._rows.values():
            self._grid.removeWidget(row)
        for i, row in enumerate(self._visible_rows()):
            self._grid.addWidget(row, i // self._columns, i % self._columns)
        for col in range(3):
            self._grid.setColumnStretch(col, 1 if col < self._columns else 0)
        if self._selected and self._rows[self._selected].isHidden():
            self._select(None)

    def resizeEvent(self, event) -> None:
        columns = 3 if event.size().width() >= 600 else 2
        if columns != self._columns:
            self._columns = columns
            self._relayout()
        super().resizeEvent(event)

    def _select(self, name: str | None) -> None:
        """Open *name*'s detail under the grid; clicking it again closes it."""
        if name is not None and name == self._selected:
            name = None
        self._selected = name
        for key, row in self._rows.items():
            row.set_selected(key == name)
        if name is not None:
            # After the layout has made room for the detail: scroll the page
            # so it is in view, rather than opening below the window's edge.
            QTimer.singleShot(0, lambda n=name: self._scroll_to(n))

    def _scroll_to(self, name: str) -> None:
        if self._selected != name:
            return
        detail = self._rows[name].detail
        parent = self.parentWidget()
        while parent is not None and not isinstance(parent, QScrollArea):
            parent = parent.parentWidget()
        if parent is not None:
            parent.ensureWidgetVisible(detail, 0, 16)

    # ── Pushes ────────────────────────────────────────────────────────────────

    def update_settings(self, settings: dict) -> None:
        for widget in self._panels:
            widget.update_settings(settings)
        self._settings = settings
        self._refresh()

    def update_status(self, status: dict) -> None:
        headset = status.get('headset') or {}
        buds = 'left_bud_battery' in headset or 'right_bud_battery' in headset
        mic = any(isinstance(cat, dict) and 'mic_status' in cat for cat in status.values())
        if (buds, mic) != (self._buds, self._has_mic_status):
            self._buds, self._has_mic_status = buds, mic
            self._refresh()

    # ── Names for ids (output devices, microphones) ───────────────────────────

    def _label(self, list_name: str, item_id: str) -> str:
        """The name the settings lists show for *item_id*; the id itself until
        the list has arrived (asked for once per id)."""
        names = self._options.get(list_name, {})
        if item_id in names:
            return names[item_id]
        if (list_name, item_id) not in self._requested:
            self._requested.add((list_name, item_id))
            DbusWrapper.request_list_options(list_name, self._sig_options)
        return item_id

    def _on_options(self, payload: dict) -> None:
        names = {}
        for item in payload.get('list') or []:
            if isinstance(item, dict) and 'id' in item:
                names[str(item['id'])] = str(item.get('description') or item.get('name') or item['id'])
        self._options[payload.get('name', '')] = names
        self._refresh()

    # ── Wording ───────────────────────────────────────────────────────────────

    def _refresh(self) -> None:
        settings = self._settings
        general = settings.get('general') or {}
        device = settings.get('device') or {}
        config = settings.get('settings_config') or {}
        if not general:
            return
        who = 'buds' if self._buds else 'headset'
        rows = self._rows
        generic = settings.get('generic_device') is not None
        device_icon = EARBUD_ICON if self._buds else HEADPHONE_ICON
        rows['connect'].set_icon(device_icon)
        rows['wear'].set_icon(device_icon)

        mode = int(general.get('micro_autoswitch', 0) or 0)
        for toggle, bit in self._mic_toggles:
            toggle.set_state('right' if mode & bit else 'left')
        alt = general.get('micro_alt_source') or ''
        alt_name = self._label('pulse_audio_sources', alt) if alt else ''

        def mic_outcome(trigger_modes, text_with_mic):
            if mode not in trigger_modes:
                return _t('event_mic_unchanged'), False
            if not alt:
                return _t('event_mic_no_alt'), False
            return text_with_mic, True

        def short(outcome, text):
            """The tile's few words for an outcome: shown only when it happens."""
            return text, outcome[1]

        # Connects
        if general.get('redirect_audio_on_connect', True):
            channel = I18n.translate('settings_values', _REDIRECT_CHANNELS.get(
                int(general.get('redirect_audio_on_connect_channel', 0) or 0), 'redirect_channel_media'))
            sound = (_t('event_sound_to_channel', device=settings.get('device_name') or 'Arctis',
                        channel=channel), True)
        else:
            channel = ''
            sound = (_t('event_sound_stays'), False)
        mic = mic_outcome(_MIC_ON_CONNECTION, _t(f'event_mic_to_headset_{who}'))
        rows['connect'].set_content(
            _t(f'event_connect_title_{who}'), _t(f'event_connect_when_{who}'),
            [sound, mic], _t('event_tile_connect'),
            [short(sound, _t('event_tile_sound_to', target=channel)),
             short(mic, _t(f'event_tile_mic_to_{who}'))])
        rows['connect'].setVisible(not generic)

        # Disconnects
        target = general.get('redirect_audio_on_disconnect_device') or ''
        if not general.get('redirect_audio_on_disconnect', False):
            sound = (_t('event_sound_not_moved'), False)
        elif not target:
            sound = (_t('event_sound_no_device'), False)
        else:
            sound = (_t('event_sound_to', device=self._label('pulse_audio_devices', target)), True)
        mic = mic_outcome(_MIC_ON_CONNECTION, _t('event_mic_to', mic=alt_name))
        target_name = self._label('pulse_audio_devices', target) if target else ''
        rows['disconnect'].set_content(
            _t(f'event_disconnect_title_{who}'), _t(f'event_disconnect_when_{who}'),
            [sound, mic], _t('event_tile_disconnect'),
            [short(sound, _t('event_tile_sound_to', target=target_name)),
             short(mic, _t('event_tile_mic_to', mic=alt_name))])
        rows['disconnect'].setVisible(not generic)

        # Mic muted: only where the headset reports it (mic_status)
        rows['mute'].setVisible(self._has_mic_status and not generic)
        if self._has_mic_status:
            mic = mic_outcome(_MIC_ON_MUTE, _t('event_mic_to_while_muted', mic=alt_name))
            rows['mute'].set_content(
                _t('event_mute_title'), _t('event_mute_when'), [mic],
                _t('event_tile_mute'), [short(mic, _t('event_tile_mic_to', mic=alt_name))])

        # Not used for a while: the profile's own auto power-off (when it has
        # one) and ASM's own idle release (headset_idle_off_minutes). The tile
        # is there for every real headset: the second one needs no hardware
        # support, only that ASM stops feeding the device.
        key = next((k for k in ('pm_shutdown', 'auto_off_time_minutes') if k in device), None)
        rows['idle'].setVisible(not generic)
        asm_minutes = _int_or_zero(general.get('headset_idle_off_minutes', 0))
        asm_time = _minutes_text(asm_minutes) if asm_minutes > 0 else ''
        asm_outcome = [(_t('event_idle_asm_releases', time=asm_time), True)] if asm_minutes > 0 else []
        asm_tile = [(_t('event_tile_idle_asm', time=asm_time), True)] if asm_minutes > 0 else []
        label = _mapped((config.get(key) or {}).get('values_mapping'), device[key]) if key else None
        if key is not None and label and label != 'never' and device[key]:
            time = I18n.translate('settings_values', label).lower()
            rows['idle'].set_content(_t(f'event_idle_title_{who}', time=time),
                                     _t('event_idle_when'),
                                     [(_t(f'event_idle_off_{who}'), True), *asm_outcome],
                                     _t('event_tile_idle', time=time),
                                     [(_t('event_tile_turns_off'), True), *asm_tile])
        elif key is not None:
            rows['idle'].set_content(_t(f'event_idle_title_never_{who}'), '',
                                     [(_t(f'event_idle_stays_on_{who}'), False), *asm_outcome],
                                     _t('event_tile_idle_never'), asm_tile)
        elif asm_minutes > 0:
            # No hardware auto-off in this profile: ASM's release is all there is.
            rows['idle'].set_content(_t('event_idle_title_asm', time=asm_time),
                                     _t('event_idle_when_asm'), asm_outcome,
                                     _t('event_tile_idle', time=asm_time), asm_tile)
        else:
            rows['idle'].set_content(_t(f'event_idle_title_never_{who}'), '',
                                     [(_t('event_idle_asm_off'), False)],
                                     _t('event_tile_idle_never'), [])

        # A bud taken out / the headset taken off: wear detection
        rows['wear'].setVisible(not generic and 'wear_sense' in device)
        if 'wear_sense' in device:
            on = bool(device['wear_sense'])
            bluetooth_only = (config.get('wear_sense') or {}).get('only_over') == 'bluetooth'
            if not on:
                outcome = (_t('event_wear_nothing'), False)
            elif bluetooth_only:
                outcome = (_t('event_wear_bt_only'), False)
            else:
                outcome = (_t('event_wear_pause'), True)
            tile_lines = [] if not on else [(_t('event_tile_pauses_bt' if bluetooth_only
                                                else 'event_tile_pauses'), True)]
            rows['wear'].set_content(_t(f'event_wear_title_{who}'),
                                     _t('event_wear_when_on' if on else 'event_wear_when_off'),
                                     [outcome], _t(f'event_tile_wear_{who}'), tile_lines)

        # Logging in
        presets = bool(general.get('preset_sync_enabled', True))
        rows['login'].set_content(_t('event_login_title'), _t('event_login_when'), [
            (_t('event_login_asm_starts'), True) if self._autostart
            else (_t('event_login_asm_no_start'), False),
            (_t('event_login_presets'), True) if presets
            else (_t('event_login_no_presets'), False),
        ], _t('event_tile_login'), [(_t('event_tile_asm_starts'), self._autostart),
                                    (_t('event_tile_presets'), presets)])
        rows['login'].setVisible(True)

        # The no-headset mode: there is no headset to connect, disconnect,
        # mute, idle or take off — rows about one would describe settings that
        # do nothing in this mode.
        if settings.get('generic_device') is not None:
            for key in ('connect', 'disconnect', 'mute', 'idle', 'wear'):
                rows[key].setVisible(False)

        visible = tuple(name for name, row in rows.items() if not row.isHidden())
        if visible != getattr(self, '_laid_out', None):
            self._laid_out = visible
            self._relayout()

    # ── Microphone switching: one bit per event of micro_autoswitch ──────────

    def _on_mic_toggled(self, bit: int, state: Qt.CheckState) -> None:
        general = self._settings.get('general') or {}
        mode = int(general.get('micro_autoswitch', 0) or 0)
        mode = mode | bit if state == Qt.CheckState.Checked else mode & ~bit
        DbusWrapper.change_setting('micro_autoswitch', mode)
        if general:
            # Shown at once; the daemon's next push confirms it.
            self._settings = {**self._settings, 'general': {**general, 'micro_autoswitch': mode}}
            self._refresh()

    # ── Start at login (not a daemon setting: a systemd/XDG autostart entry) ──

    @staticmethod
    def _read_autostart() -> bool:
        try:
            from arctis_sound_manager.autostart import autostart_enabled
            return bool(autostart_enabled())
        except Exception:  # noqa: BLE001 — unknown reads as off, as on the Settings page
            return False

    def _on_autostart_toggled(self, state: Qt.CheckState) -> None:
        from arctis_sound_manager.autostart import set_autostart
        set_autostart(state == Qt.CheckState.Checked)
        self._autostart = state == Qt.CheckState.Checked
        self._refresh()

    # ── Theme ─────────────────────────────────────────────────────────────────

    def apply_theme(self, t=None) -> None:
        from arctis_sound_manager.gui.headset_cards import card_contents_qss
        self.setStyleSheet(card_contents_qss() + _events_qss())
        for widget in self._panels:
            widget.apply_theme()
        for row in self._rows.values():
            row.recolor()
