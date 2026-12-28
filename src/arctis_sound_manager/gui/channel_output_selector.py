# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""Output device picker for a Sonar channel tab (Game/Chat/Media/Aux, #262).

The Channels page used to be the only place to send a channel's audio
somewhere other than the headset — a control that had nothing to do with EQ
sitting on the mixer instead of with the rest of that channel's settings.
This puts the same picker in the Equalizer tab, next to the EQ it already
lets you tune, and the Channels page combo is retired once every channel has
one here.

Deliberately simpler than :class:`~arctis_sound_manager.gui.output_selector.
OutputSelector`: no preference memory, no automatic fallback ladder. Those
exist there because the Output channel *is* its destination — losing it
means silence with nothing else to point at. These four channels already
have a destination (the headset) the moment their chosen device disappears,
so a plain "send it here, or here by default" picker is enough.
"""
from __future__ import annotations

import logging

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QComboBox, QHBoxLayout, QLabel, QSizePolicy, QWidget,
)

import arctis_sound_manager.gui.theme as _theme
from arctis_sound_manager.gui.qt_widgets.no_wheel_combo import NoWheelComboBox
from arctis_sound_manager.gui.channel_outputs import (
    channel_output_options, load_channel_outputs, set_channel_output,
)
from arctis_sound_manager.i18n import I18n
from arctis_sound_manager.pw_utils import resolve_device_name

logger = logging.getLogger("ChannelOutputSelector")


def _tr(key: str, fallback: str) -> str:
    try:
        value = I18n.translate("ui", key)
    except Exception:
        return fallback
    return fallback if not value or value == key else value


class ChannelOutputSelector(QWidget):
    """A plain "send this channel's audio to…" combo, bound to one channel."""

    target_changed = Signal(str)
    # A refresh changed the devices or the saved selection (e.g. asm-cli).
    # Anything echoing current_label() must re-read it, without applying a pick.
    labels_changed = Signal()

    def __init__(self, channel: str, parent=None):
        super().__init__(parent)
        self._channel = channel
        self._devices: list[tuple[str, str]] = []
        self._current = ""
        self._suppress = False

        # Fixed, not Preferred (the QWidget default): whichever channel tab
        # has no trailing addStretch below to soak up leftover vertical
        # space hands it to the first item in its layout instead — this row
        # — stretching the combo across it and vertically centering it,
        # while a tab whose settings card does have that stretch leaves this
        # row at its natural height. Fixed makes every tab's row the same
        # height regardless of what the rest of that tab happens to do.
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)

        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)

        self._label = QLabel(_tr("output_device", "Output device:"))
        self._label.setStyleSheet(
            f"color: {_theme.c('TEXT_SECONDARY')}; background: transparent;")
        row.addWidget(self._label)

        self._combo = NoWheelComboBox()
        self._combo.setMinimumWidth(240)
        self._combo.setCursor(Qt.CursorShape.PointingHandCursor)
        self._combo.activated.connect(self._on_picked)
        row.addWidget(self._combo)
        row.addStretch(1)

        # Devices appear and vanish without warning — earbuds go in a case, a
        # dock is unplugged — so the list is re-read on a timer rather than
        # only when the page is built. Same cadence as OutputSelector.
        #
        # The timer runs only while the selector is on screen (showEvent /
        # hideEvent): each tick opens a PulseAudio connection, and with the
        # window closed to the tray nothing displays the result. Unlike
        # OutputSelector this one has no side effect on refresh (it only
        # redraws the combo), so pausing it loses nothing; showEvent refreshes
        # once so the list is current the moment the page reappears.
        self._timer = QTimer(self)
        self._timer.setInterval(5000)
        self._timer.timeout.connect(self.refresh)
        self._shut = False

        self.refresh()

    def showEvent(self, event) -> None:  # noqa: N802 (Qt override)
        super().showEvent(event)
        if self._shut:
            return
        self.refresh()
        self._timer.start()

    def hideEvent(self, event) -> None:  # noqa: N802 (Qt override)
        super().hideEvent(event)
        self._timer.stop()

    def _available(self) -> list[tuple[str, str]]:
        try:
            from arctis_sound_manager import shared_pulse
            return channel_output_options(shared_pulse.sink_list())
        except Exception as exc:
            logger.debug("could not list outputs: %s", exc)
            return []

    def refresh(self) -> None:
        self.sync_devices(self._available(), load_channel_outputs())

    def sync_devices(self, devices: list[tuple[str, str]], saved: dict) -> None:
        """Use one device and settings snapshot for every visible Home card."""
        current = saved.get(self._channel, "")
        if not isinstance(current, str):
            current = ""
        if devices == self._devices and current == self._current:
            return
        self._current = current
        if devices != self._devices:
            self._devices = devices
            self._rebuild_combo()
        # Match the daemon's profile rename and headset fallback, while
        # keeping the saved id for Home's poll and a later reconnection.
        candidates = ((name, "") for name, _ in devices)
        self._select(resolve_device_name(current, candidates) or "")
        self.labels_changed.emit()

    def _rebuild_combo(self) -> None:
        self._suppress = True
        try:
            self._combo.clear()
            for device_id, label in self._devices:
                self._combo.addItem(label, device_id)
        finally:
            self._suppress = False

    def _select(self, device_id: str) -> None:
        self._suppress = True
        try:
            index = self._combo.findData(device_id)
            if index >= 0:
                self._combo.setCurrentIndex(index)
        finally:
            self._suppress = False

    def _on_picked(self, index: int) -> None:
        if self._suppress:
            return
        device_id = self._combo.itemData(index) or ""
        self._current = device_id
        set_channel_output(self._channel, device_id or None)
        self.target_changed.emit(device_id)

    # ── API for the Channels page card button ─────────────────────────────────

    def options(self) -> list[tuple[str, str]]:
        """(device id, label) pairs this picker offers right now."""
        self.refresh()
        return list(self._devices)

    def current_id(self) -> str | None:
        return self._current

    def current_label(self) -> str:
        """Name of the device currently selected, as the combo shows it."""
        return self._combo.currentText()

    def pick(self, device_id: str) -> None:
        """Choose *device_id* exactly as if it were picked in the combo."""
        index = self._combo.findData(device_id)
        if index < 0:
            return
        self._select(device_id)
        self._on_picked(index)

    def apply_theme(self, t=None) -> None:
        self._label.setStyleSheet(
            f"color: {_theme.c('TEXT_SECONDARY')}; background: transparent;")

    def shutdown(self) -> None:
        self._shut = True
        self._timer.stop()
