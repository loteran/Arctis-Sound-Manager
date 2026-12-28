# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""Output device picker for the Sonar Output channel.

The Output channel already had a target, but no way to see or change it from
the Sonar page — the device lived in Settings, and the Sonar side only read it.
That is fine until the device is something that comes and goes: someone on
Bluetooth earbuds has no indication of what the channel is currently on, no way
to switch, and nothing to fall back to when the earbuds go quiet.

This widget shows the live target, lets the user pick another, and leans on
:class:`~arctis_sound_manager.output_memory.OutputMemory` so a disappearing
device falls back to the headset and is restored the moment it returns.
"""

from __future__ import annotations

import logging

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QComboBox, QHBoxLayout, QLabel, QSizePolicy, QWidget,
)

import arctis_sound_manager.gui.theme as _theme
from arctis_sound_manager.gui.qt_widgets.no_wheel_combo import NoWheelComboBox
from arctis_sound_manager.i18n import I18n
from arctis_sound_manager.output_memory import OutputMemory

logger = logging.getLogger("OutputSelector")

#: How many refresh passes a pick may stay ahead of the settings file
#: before the widget stops believing it (5s each).
_PENDING_MAX_TICKS = 6


def _tr(key: str, fallback: str) -> str:
    try:
        value = I18n.translate("ui", key)
    except Exception:
        return fallback
    return fallback if not value or value == key else value


class OutputSelector(QWidget):
    """Live output picker with automatic fallback and memory."""

    #: The user picked a device. This is the only signal a consumer may
    #: persist: it is a decision, and it should outlive the device.
    target_changed = Signal(str)

    #: The live target changed without the user choosing a new device — the
    #: configured one disappeared (fallback) or came back. Move the link, but
    #: leave the saved preference alone: a monitor going to sleep is not a
    #: decision to stop using it.
    live_target_changed = Signal(str)
    # A saved choice from another writer (e.g. asm-cli cycle output).
    # Update the display and future EQ edits, without applying it again.
    configured_target_changed = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._memory = OutputMemory.load()
        self._devices: list[tuple[str, str]] = []   # (id, label)
        # Labels outlive the device list on purpose: the fallback note names
        # the device being waited for, and that device is by definition no
        # longer present to be asked for its name.
        self._labels: dict[str, str] = {}
        self._current: str | None = None
        #: True while the combo shows the device the settings ask for, as
        #: opposed to a fallback the memory picked. Keeps the "waiting
        #: for …" note off a device that is not a stand-in at all.
        self._on_configured = False
        #: A pick that has not reached the settings file yet. Persisting
        #: goes out over D-Bus on a worker thread, so it lands some time
        #: after the click — and this widget re-reads the settings every
        #: 5s. Without holding the choice, that read still sees the old
        #: value and puts it back, which looks exactly like the Equalizer
        #: refusing to change.
        self._pending_pick: str | None = None
        self._pending_ticks = 0
        self._synced = False
        self._suppress = False

        # Fixed, not Preferred (the QWidget default): the Output tab's
        # settings card ends in an addStretch that already claims any
        # leftover vertical space, so this happened to render at its
        # natural height there — but relying on a sibling card to win that
        # race is fragile. Fixed makes it explicit and keeps this row's
        # height independent of whatever else is on the tab.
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

        self._note = QLabel("")
        self._note.setStyleSheet(
            f"color: {_theme.c('TEXT_SECONDARY')}; font-size: 8pt; "
            f"background: transparent;")
        row.addWidget(self._note)
        row.addStretch(1)

        # Devices appear and vanish without warning — earbuds go in a case, a
        # dock is unplugged — so the list is re-read on a timer rather than only
        # when the page is built.
        self._timer = QTimer(self)
        self._timer.setInterval(5000)
        self._timer.timeout.connect(self.refresh)
        self._timer.start()

        self.refresh()

    # ── device list ───────────────────────────────────────────────────────────

    def _available(self) -> list[tuple[str, str]]:
        """Every output the user may route to, as (id, label).

        Uses the same predicate as the rest of the app with allow_headset=True:
        this is a deliberate user choice, so the headset belongs in the list
        (issue #139) — and it is also the device the fallback needs to reach.
        """
        try:
            from arctis_sound_manager import shared_pulse
            from arctis_sound_manager.pw_utils import (
                is_external_output_sink, sink_label, unstable_nicks)
        except ImportError:
            return []

        devices: list[tuple[str, str]] = []
        try:
            sinks = shared_pulse.sink_list()
            # "USB Audio #2" says nothing; "USB Audio S/PDIF Output" does.
            unstable = unstable_nicks(sinks)
            for sink in sinks:
                if not is_external_output_sink(sink, allow_headset=True):
                    continue
                devices.append((sink.name, sink_label(sink, unstable) or sink.name))
        except Exception as exc:
            logger.debug("could not list outputs: %s", exc)
        return devices

    def _headset_id(self) -> str | None:
        """The SteelSeries sink, which is what fallback aims for."""
        for device_id, _ in self._devices:
            if "SteelSeries" in device_id:
                return device_id
        return None

    def _configured_target(self) -> str | None:
        """The device the rest of ASM is set to, when it is present.

        ``external_output_device`` is the setting the Settings page and the
        Channels tab's Output card both write, and the one the daemon reads to
        aim the Output chain. This widget used to resolve purely from
        :class:`OutputMemory`, which nothing else writes — so a device picked
        anywhere else never reached this combo, and the two disagreed silently.

        The stored value may be a ``node.nick`` (that is what the Channels card
        saves) or a ``node.name`` (what this combo uses as its item data), so
        both are matched and the ``node.name`` is returned — the id the combo
        is keyed on.

        ``None`` when nothing is configured, or when the configured device is
        not in the graph right now; the memory's fallback then takes over,
        which is exactly what it is for.
        """
        try:
            import pulsectl
        except ImportError:
            return None

        from pathlib import Path

        from arctis_sound_manager.constants import SETTINGS_FOLDER

        settings_file = Path(SETTINGS_FOLDER) / "general_settings.yaml"
        if not settings_file.exists():
            return None
        try:
            from ruamel.yaml import YAML
            nick = (YAML(typ="safe").load(settings_file) or {}).get(
                "external_output_device")
        except Exception:
            return None
        if not nick:
            return None

        try:
            from arctis_sound_manager import shared_pulse
            from arctis_sound_manager.external_output import pick_external_sink
            # The daemon follows renamed HDMI/Bluetooth profiles as well.
            sink = pick_external_sink(shared_pulse.sink_list(), nick)
            return sink.name if sink is not None else None
        except Exception as exc:
            logger.debug("could not resolve the configured output: %s", exc)
        return None

    def refresh(self, *, switched=False) -> None:
        if switched:  # a shortcut already committed a newer choice
            self._pending_pick = None
            self._pending_ticks = 0
        devices = self._available()
        rebuilt = devices != self._devices
        if rebuilt:
            self._devices = devices
            self._labels.update(dict(devices))
            self._rebuild_combo()

        # What the rest of ASM is configured for wins over this widget's own
        # memory. The memory is the fallback ladder for a device that has gone
        # away, not a second place to keep the user's choice.
        was_on_configured = self._on_configured
        configured = self._configured_target()
        if self._pending_pick is not None:
            if configured == self._pending_pick:
                self._pending_pick = None      # persisted; back to normal
                self._pending_ticks = 0
            else:
                self._pending_ticks += 1
                # Give up eventually: if the write never lands (daemon
                # gone, setting refused), holding the pick for ever would
                # hide the real state instead of showing it.
                if self._pending_ticks > _PENDING_MAX_TICKS:
                    self._pending_pick = None
                    self._pending_ticks = 0
                else:
                    configured = self._pending_pick
        self._on_configured = configured is not None
        resolved = configured or self._memory.resolve(
            [d for d, _ in self._devices], fallback=self._headset_id())
        moved = resolved != self._current
        if rebuilt or moved:
            self._select(resolved)
        # A temporary fallback may itself become the saved choice. Sync the
        # EQ override in that case too, without moving the live link again.
        if moved or (configured is not None and not was_on_configured):
            first = self._current is None and not self._synced
            self._current = resolved
            # A change that came *from* the settings is already applied: the
            # daemon aims the Output chain from the same value, and whoever
            # wrote it has done the work. Emitting here would send it straight
            # back out and restart the filter-chain for nothing, every time the
            # device is changed from the Channels tab or from Settings.
            #
            # The exception is a configured device that has just come BACK
            # after a fallback. That was not a settings change: the setting
            # stayed on the monitor while it slept, and only the live link
            # needs pointing at it again. ``was_on_configured`` is False only
            # when the previous pass was itself a fallback, so this cannot fire
            # merely because another view wrote a different device.
            if configured is not None and resolved == configured:
                self._synced = True
                if not first:
                    self._memory = OutputMemory.load()
                    self.configured_target_changed.emit(resolved)
                if moved and not first and not was_on_configured:
                    logger.info("configured output %s is back — relinking",
                                resolved)
                    self.live_target_changed.emit(resolved)
                self._update_note()
                return
            # Auto-resolution (a fallback, or a preferred device appearing)
            # changes where the live link points, never what the user chose.
            # A persistent setting write belongs to _on_picked() alone, or the
            # next device to disappear would silently replace the user's pick.
            #
            # Emitting for the initial resolve would also apply a change simply
            # because the page was opened, once per launch and again on every
            # theme or tab rebuild. The first resolve only synchronises the
            # combo with what is already configured; nothing has changed yet.
            if resolved and not first:
                logger.info("output resolved to %s (automatic)", resolved)
                self.live_target_changed.emit(resolved)
            self._synced = True
        self._update_note()

    def _rebuild_combo(self) -> None:
        self._suppress = True
        try:
            self._combo.clear()
            for device_id, label in self._devices:
                self._combo.addItem(label, device_id)
            if not self._devices:
                self._combo.addItem(_tr("output_none", "No output available"), None)
        finally:
            self._suppress = False

    def _select(self, device_id: str | None) -> None:
        self._suppress = True
        try:
            index = self._combo.findData(device_id)
            if index >= 0:
                self._combo.setCurrentIndex(index)
        finally:
            self._suppress = False

    # ── interaction ───────────────────────────────────────────────────────────

    def _on_picked(self, index: int) -> None:
        if self._suppress:
            return
        device_id = self._combo.itemData(index)
        if not device_id:
            return
        self._memory.remember(device_id)
        self._memory.save()
        self._pending_pick = device_id
        self._pending_ticks = 0
        self._current = device_id
        self._update_note()
        self.target_changed.emit(device_id)

    def _update_note(self) -> None:
        """Say when the current device is a stand-in rather than the choice.

        Without this the fallback looks like the setting was lost: the combo
        shows the headset, the user remembers picking the earbuds, and nothing
        explains the difference.
        """
        if self._on_configured:
            # Showing exactly what the user configured — nothing temporary.
            self._note.setText("")
            return
        if self._current and self._memory.is_fallback(self._current):
            preferred = self._memory.preferred or ""
            label = self._labels.get(preferred, preferred)
            self._note.setText(
                _tr("output_fallback", "(temporary — waiting for {device})")
                .replace("{device}", _short(label)))
        else:
            self._note.setText("")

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
        self._note.setStyleSheet(
            f"color: {_theme.c('TEXT_SECONDARY')}; font-size: 8pt; "
            f"background: transparent;")

    def shutdown(self) -> None:
        self._timer.stop()


def _short(label: str, limit: int = 28) -> str:
    return label if len(label) <= limit else label[: limit - 1] + "…"
