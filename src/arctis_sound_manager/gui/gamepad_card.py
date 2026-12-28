# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later
"""The DualSense's card on the Channels page: a slider for its speaker and one
for its vibrations, or a single one under a card profile without the four
channels. Nothing can be dropped on it, and its applications cannot be moved: a
game picks the controller itself."""
from __future__ import annotations

import os
from typing import Any, Callable

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import (QHBoxLayout, QLabel, QPushButton, QSizePolicy,
                               QVBoxLayout, QWidget)

import arctis_sound_manager.gui.theme as _theme
from arctis_sound_manager import gamepad
from arctis_sound_manager.gui.components import IMAGES_DIR
from arctis_sound_manager.gui.fader_slider import FaderSlider
from arctis_sound_manager.gui.home_page import (AudioCard,
                                                _make_vertical_slider_qss)
from arctis_sound_manager.i18n import I18n

ACCENT = "#5B9BFF"
GAMEPAD_ICON = os.path.join(IMAGES_DIR, "gamepad_icon.svg")


class _Column(QWidget):
    """One level: caption, percentage, slider, mute."""

    def __init__(self, part: str, on_volume: Callable[[str, int], None],
                 on_mute: Callable[[str, bool], None]):
        super().__init__()
        self.setStyleSheet("background: transparent;")
        self._label_key = {"speaker": "gamepad_speaker", "haptics": "gamepad_haptics"}.get(part)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        self.caption = QLabel()
        self.caption.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        if self._label_key:
            self.caption.setText(I18n.translate("ui", self._label_key))
            self.setToolTip(I18n.translate("ui", self._label_key + "_tooltip"))
        else:
            self.caption.hide()
        layout.addWidget(self.caption)

        self.pct = QLabel("—")
        self.pct.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        layout.addWidget(self.pct)

        self.slider = FaderSlider(Qt.Orientation.Vertical)
        self.slider.setRange(0, 100)
        self.slider.setFixedWidth(30)
        self.slider.setMinimumHeight(100)
        self.slider.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        self.slider.valueChanged.connect(self._on_value)
        layout.addWidget(self.slider, stretch=1, alignment=Qt.AlignmentFlag.AlignHCenter)

        self.mute = QPushButton()
        self.mute.setCheckable(True)
        self.mute.setFixedSize(28, 24)
        self.mute.setIconSize(QSize(16, 16))
        self.mute.setCursor(Qt.CursorShape.PointingHandCursor)
        self.mute.toggled.connect(self._on_toggled)
        layout.addWidget(self.mute, alignment=Qt.AlignmentFlag.AlignHCenter)

        self._part, self._on_volume, self._on_mute = part, on_volume, on_mute
        self._showing = False           # set() is moving the widgets, not the user
        self.restyle()

    def set(self, level: gamepad.Level) -> None:
        if self.slider.isSliderDown():
            return
        self._showing = True
        self.slider.setValue(level.volume)
        self.pct.setText(f"{level.volume}%")
        self.mute.setChecked(level.muted)
        self._showing = False

    def _on_value(self, value: int) -> None:
        self.pct.setText(f"{value}%")
        if not self._showing:
            self._on_volume(self._part, value)

    def _on_toggled(self, muted: bool) -> None:
        self.restyle()
        if not self._showing:
            self._on_mute(self._part, muted)

    def restyle(self) -> None:
        muted = self.mute.isChecked()
        self.caption.setStyleSheet(
            f"color: {_theme.c('TEXT_SECONDARY')}; font-size: 8pt; background: transparent;")
        color = _theme.c("TEXT_SECONDARY" if muted else "TEXT_PRIMARY")
        strike = " text-decoration: line-through;" if muted else ""
        self.pct.setStyleSheet(
            f"color: {color}; font-size: 12pt; font-weight: bold; background: transparent;{strike}")
        self.slider.setStyleSheet(_make_vertical_slider_qss(ACCENT))
        tip = I18n.translate("ui", "gamepad_unmute_tooltip" if muted else "gamepad_mute_tooltip")
        self.mute.setIcon(AudioCard._speaker_icon(muted))
        self.mute.setToolTip(tip)
        self.mute.setAccessibleName(f"{self.caption.text()} – {tip}" if self._label_key else tip)
        self.mute.setStyleSheet(
            f"QPushButton {{ background: {_theme.c('BG_BUTTON')}; border: none; border-radius: 6px; }}"
            f"QPushButton:hover {{ background: {_theme.c('BG_BUTTON_HOVER')}; }}"
            f"QPushButton:checked {{ background: {ACCENT}; }}")


class GamepadCard(AudioCard):
    """An AudioCard whose single slider gives way to one per part."""

    def __init__(self, on_volume: Callable[[str, int], None],
                 on_mute: Callable[[str, bool], None]):
        super().__init__("DualSense", ACCENT, GAMEPAD_ICON)
        self.setAcceptDrops(False)
        self._pct_label.hide()
        self._slider.hide()
        self._columns: dict[str, _Column] = {}
        self._callbacks = (on_volume, on_mute)
        self._columns_row = QHBoxLayout()
        self._columns_row.setSpacing(8)
        self._slider.parentWidget().layout().addLayout(self._columns_row)

    def update_levels(self, sink: Any) -> None:
        levels = gamepad.levels_of(sink, gamepad.read_levels())
        if list(levels) != list(self._columns):
            for column in self._columns.values():
                self._columns_row.removeWidget(column)
                column.deleteLater()
            self._columns = {part: _Column(part, *self._callbacks) for part in levels}
            for column in self._columns.values():
                self._columns_row.addWidget(column)
        for part, level in levels.items():
            self._columns[part].set(level._replace(muted=level.muted or bool(sink.mute)))

    def show_apps(self, rows: list) -> None:
        """*rows* as HomePage._update_apps() gives them; icons only."""
        signature = tuple((name, hint) for name, _, _, hint in rows)
        if signature == self._app_sig:
            return
        self.clear_apps()
        self._app_sig = signature
        for name, _, _, hint in rows:
            self.add_recorder_tag(name, hint)

    def apply_theme(self, t=None) -> None:
        super().apply_theme(t)
        for column in self._columns.values():
            column.restyle()
