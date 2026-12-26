# SPDX-License-Identifier: GPL-3.0-or-later
"""Edit one ordered device list and an optional shortcut per mixer channel."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import (
    QApplication, QDialog, QDialogButtonBox, QHBoxLayout, QKeySequenceEdit,
    QLabel, QListWidget, QListWidgetItem, QPushButton, QTabBar, QVBoxLayout,
)

from arctis_sound_manager import device_cycle, device_shortcuts
from arctis_sound_manager.gui import theme
from arctis_sound_manager.i18n import I18n
from arctis_sound_manager.remote_control import RemoteError

_ID = Qt.ItemDataRole.UserRole
_PORTABLE = QKeySequence.SequenceFormat.PortableText


def _tr(key: str) -> str:
    return I18n.translate("ui", key)


def _hint(text: str = "") -> QLabel:
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    label.setStyleSheet(f"font-size: 10pt; color: {theme.c('TEXT_SECONDARY')};")
    return label


class DeviceShortcutsDialog(QDialog):
    def __init__(self, parent=None, *, triggers: dict[str, str] | None = None,
                 configure=None, clip_trigger=None):
        super().__init__(parent)
        if parent is None and not QApplication.instance().styleSheet():
            # A tray-only session has not built or themed the main window yet.
            self.setStyleSheet(theme.build_qss(theme.active_theme_name()))
        self.setWindowTitle(_tr("device_shortcuts"))
        self.setMinimumWidth(500)
        self.resize(550, 455)
        self._draft = device_shortcuts.load_shortcuts()
        self._triggers = triggers
        self._clip_trigger = clip_trigger
        self._channel = None

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(12)
        self._tabs = QTabBar()
        self._tabs.setStyleSheet(f"""
            QTabBar::tab {{ padding: 8px; border-bottom: 2px solid {theme.c('BORDER')}; }}
            QTabBar::tab:selected {{ border-color: {theme.c('ACCENT')};
                                     background: {theme.c('BG_CARD')}; font-weight: bold; }}
        """)
        for channel in device_cycle.CHANNELS:
            self._tabs.addTab(_tr("mic" if channel == "micro" else channel))
        self._tabs.currentChanged.connect(self._show_channel)
        root.addWidget(self._tabs)
        root.addWidget(_hint(_tr("device_cycle_hint")))

        row = QHBoxLayout()
        self._list = QListWidget()
        self._list.setAccessibleName(_tr("devices"))
        self._list.setDragDropMode(QListWidget.DragDropMode.InternalMove)
        self._list.setStyleSheet(f"""
            QListWidget {{ border: 1px solid {theme.c('BORDER')}; border-radius: 6px; }}
            QListWidget::item {{ padding: 7px; }}
            QListWidget::item:selected {{ background: {theme.c('BG_BUTTON_HOVER')}; }}
            QListWidget::indicator:unchecked {{ border: 1px solid {theme.c('TEXT_SECONDARY')};
                                              border-radius: 3px; }}
            QListWidget::indicator:checked {{ background: {theme.c('ACCENT')};
                                            border-radius: 3px; }}
        """)
        row.addWidget(self._list, 1)
        tools = QVBoxLayout()
        for icon, name, slot in (
            ("↑", "device_cycle_up", lambda: self._move(-1)),
            ("↓", "device_cycle_down", lambda: self._move(1)),
            ("↻", "device_cycle_refresh", lambda: self._show_channel(self._tabs.currentIndex())),
        ):
            button = QPushButton(icon)
            button.setAccessibleName(_tr(name))
            button.setToolTip(_tr(name))
            button.clicked.connect(slot)
            tools.addWidget(button)
        tools.addStretch()
        row.addLayout(tools)
        root.addLayout(row, 1)

        row = QHBoxLayout()
        row.addWidget(QLabel(_tr("device_cycle_key")))
        self._key = QKeySequenceEdit()
        self._key.setAccessibleName(_tr("device_cycle_key"))
        self._key.setMaximumSequenceLength(1)
        self._key.setClearButtonEnabled(True)
        self._key.keySequenceChanged.connect(lambda: self.update_triggers(self._triggers))
        self._key.setStyleSheet(f"""
            QLineEdit {{ background: {theme.c('BG_CARD')}; padding: 6px;
                         border: 1px solid {theme.c('BORDER')}; border-radius: 6px; }}
            QLineEdit:focus {{ border-color: {theme.c('ACCENT')}; }}
        """)
        row.addWidget(self._key, 1)
        if configure is not None:
            change = QPushButton(_tr("device_cycle_configure"))

            def open_settings():
                if not configure():
                    self._error.setText(_tr("clips_shortcut_no_editor"))

            change.clicked.connect(open_settings)
            row.addWidget(change)
        root.addLayout(row)
        self._active = _hint()
        root.addWidget(self._active)

        row = QHBoxLayout()
        self._command = QLabel()
        self._command.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._command.setStyleSheet(f"font-family: monospace; background: {theme.c('BG_CARD')};"
                                    "border-radius: 6px; padding: 8px;")
        row.addWidget(self._command, 1)
        self._copy = QPushButton(_tr("copy_command"))
        self._copy.clicked.connect(self._copy_command)
        row.addWidget(self._copy)
        root.addLayout(row)
        self._error = _hint()
        self._error.setStyleSheet(f"color: {theme.c('ACCENT')};")
        root.addWidget(self._error)

        buttons = QDialogButtonBox()
        save = buttons.addButton(_tr("theme_save"), QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton(_tr("theme_cancel"), QDialogButtonBox.ButtonRole.RejectRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        save.setObjectName("accentBtn")
        save.setMinimumHeight(32)
        save.setDefault(True)
        clear = buttons.addButton(_tr("device_cycle_disable"),
                                  QDialogButtonBox.ButtonRole.ResetRole)
        clear.clicked.connect(self._clear)
        root.addWidget(buttons)
        self._show_channel(0)

    def _remember(self):
        if self._channel is None:
            return
        items = (self._list.item(i) for i in range(self._list.count()))
        devices = [x.data(_ID) for x in items if x.checkState() == Qt.CheckState.Checked]
        key = self._key.keySequence().toString(_PORTABLE)
        if devices or key:
            self._draft[self._channel] = {"devices": devices, "key": key}
        else:
            self._draft.pop(self._channel, None)

    def update_triggers(self, triggers: dict[str, str] | None):
        """A rebind in desktop settings must not replace the pending edits."""
        self._triggers = triggers
        trigger = (triggers or {}).get(self._channel)
        if trigger:
            self._active.setText(_tr("device_cycle_active").format(trigger))
        elif triggers is None or not self._key.keySequence().isEmpty():
            self._active.setText(_tr("device_cycle_fallback"))
        else:
            self._active.setText(_tr("device_cycle_request"))

    def _show_channel(self, index: int):
        self._remember()
        self._channel = channel = device_cycle.CHANNELS[index]
        cfg = self._draft.get(channel, {})
        self._key.setKeySequence(QKeySequence.fromString(cfg.get("key", ""), _PORTABLE))
        self._command.setText(f"asm-cli cycle {channel}")
        self._copy.setText(_tr("copy_command"))
        self.update_triggers(self._triggers)
        self._error.clear()
        self._list.clear()
        try:
            available = dict(device_cycle.device_options(channel))
            if not available:
                self._error.setText(_tr("device_cycle_empty"))
        except RemoteError:
            available = {}
            self._error.setText(_tr("device_cycle_load_error"))

        # Preserve the order of the saved list even with devices unplugged.
        # The default headset has the valid ID "", so never test IDs for truth.
        chosen = cfg.get("devices", [])
        for device in dict.fromkeys([*chosen, *available]):
            label = available.get(device)
            if label is None:
                label = _tr("device_cycle_offline").format(device or _tr("headset_output"))
            item = QListWidgetItem(label, self._list)
            item.setData(_ID, device)
            item.setToolTip(label)
            item.setCheckState(Qt.CheckState.Checked if device in chosen
                               else Qt.CheckState.Unchecked)

    def _move(self, step: int):
        row = self._list.currentRow()
        if row >= 0 and 0 <= row + step < self._list.count():
            self._list.insertItem(row + step, self._list.takeItem(row))
            self._list.setCurrentRow(row + step)

    def _clear(self):
        self._key.clear()
        for row in range(self._list.count()):
            self._list.item(row).setCheckState(Qt.CheckState.Unchecked)
        self._error.clear()

    def _copy_command(self):
        QApplication.clipboard().setText(self._command.text())
        self._copy.setText(_tr("copy_cmd_done"))

    def accept(self):
        self._remember()
        assigned = {}
        for channel, cfg in self._draft.items():
            key = cfg["key"]
            if len(cfg["devices"]) < 2:
                error = _tr("device_cycle_pair")
            elif not device_shortcuts.validate_key(key):
                error = _tr("device_cycle_invalid")
            elif key and device_shortcuts.portal_trigger(key) == self._clip_trigger:
                error = _tr("device_cycle_duplicate").format(key, _tr("clips_save"))
            elif key and key in assigned:
                error = _tr("device_cycle_duplicate").format(key, assigned[key])
            else:
                assigned[key] = self._tabs.tabText(device_cycle.CHANNELS.index(channel))
                continue
            self._tabs.setCurrentIndex(device_cycle.CHANNELS.index(channel))
            self._error.setText(error)
            return
        try:
            device_shortcuts.save_shortcuts(self._draft)
        except (OSError, ValueError):
            self._error.setText(_tr("device_cycle_save_error"))
            return
        super().accept()
