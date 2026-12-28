# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""Profile bar widget — horizontal chip row for the Home page."""
from __future__ import annotations

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QDialogButtonBox, QHBoxLayout,
    QLabel, QLineEdit, QMenu, QPushButton, QVBoxLayout, QWidget, QWidgetAction,
)

import arctis_sound_manager.gui.theme as _theme
from arctis_sound_manager.gui.qt_widgets.q_toggle import QToggle
from arctis_sound_manager.i18n import I18n
from arctis_sound_manager.profile_manager import (
    Profile, active_profile_name, snapshot_current,
)

_CHIP_BASE = """
QPushButton {{
    background-color: {bg};
    color: {fg};
    border: 1px solid {border};
    border-radius: 14px;
    padding: 4px 14px;
    font-size: 11pt;
}}
QPushButton:hover {{
    background-color: {hover};
}}
"""


def _chip_active_ss() -> str:
    return _CHIP_BASE.format(
        bg=_theme.c("ACCENT"), fg="#ffffff",
        border=_theme.c("ACCENT"), hover=_theme.c("ACCENT"),
    )


def _chip_inactive_ss() -> str:
    return _CHIP_BASE.format(
        bg=_theme.c("BG_BUTTON"), fg=_theme.c("TEXT_PRIMARY"),
        border=_theme.c("BORDER"), hover=_theme.c("BG_BUTTON_HOVER"),
    )


def _btn_add_ss() -> str:
    return (
        f"QPushButton {{"
        f"    background-color: transparent;"
        f"    color: {_theme.c('TEXT_PRIMARY')};"
        f"    border: 1px dashed {_theme.c('BORDER')};"
        f"    border-radius: 14px;"
        f"    padding: 4px 12px;"
        f"    font-size: 11pt;"
        f"}}"
        f"QPushButton:hover {{"
        f"    border-color: {_theme.c('ACCENT')};"
        f"    color: {_theme.c('ACCENT')};"
        f"}}"
    )


class ProfileBar(QWidget):
    sig_apply = Signal(object)   # emits Profile
    sig_changed = Signal()       # emits after save/delete
    # The channel-visibility toggles live here rather than in the mixer row
    # (#209, #262): they belong with the other things you *do* to the page,
    # not among the channels they act on. The bar rebuilds itself, so it owns
    # the widget and the page listens — a button inserted from outside would
    # be destroyed on the next rebuild. Both emit the new checked state
    # directly, since a checkable menu action already carries it.
    sig_toggle_aux = Signal(bool)
    sig_toggle_output = Signal(bool)
    # Streamer mode: a second, independent mix for OBS (not a channel card)
    sig_toggle_streamer = Signal(bool)
    # (channel, visible) for the cards with no setting of their own (#315)
    sig_toggle_channel = Signal(str, bool)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setStyleSheet(f"background: transparent;")
        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(8)
        self._chips: dict[str, QPushButton] = {}
        self._update_btn: QPushButton | None = None
        self.refresh()

    def apply_theme(self, t=None) -> None:
        """Restyle all profile chips and buttons to the current active theme."""
        self.refresh()

    def refresh(self) -> None:
        while self._layout.count():
            item = self._layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self._chips.clear()

        # Section label — same style as "Enable Game/Chat Volume Sliders"
        lbl = QLabel(I18n.translate('ui', 'profiles_label') + ' :')
        lbl.setStyleSheet(
            f"color: {_theme.c('TEXT_PRIMARY')}; font-size: 11pt; background: transparent;"
        )
        self._layout.addWidget(lbl)

        profiles = Profile.list_all()
        active = active_profile_name()

        if not profiles:
            hint = QLabel(I18n.translate('ui', 'no_profiles_yet'))
            hint.setStyleSheet(
                f"color: {_theme.c('TEXT_PRIMARY')}; font-size: 11pt; font-style: italic; background: transparent;"
            )
            self._layout.addWidget(hint)
        else:
            for profile in profiles:
                btn = self._make_chip(profile, active == profile.name)
                self._layout.addWidget(btn)
                self._chips[profile.name] = btn

        if active and any(p.name == active for p in profiles):
            self._update_btn = QPushButton("↺  " + I18n.translate('ui', 'update_profile'))
            self._update_btn.setStyleSheet(_btn_add_ss())
            self._update_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self._update_btn.setFixedHeight(30)
            self._update_btn.clicked.connect(self._on_update)
            self._layout.addWidget(self._update_btn)
        else:
            self._update_btn = None

        add_btn = QPushButton("＋  " + I18n.translate('ui', 'save_current_settings'))
        add_btn.setStyleSheet(_btn_add_ss())
        add_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        add_btn.setFixedHeight(30)
        add_btn.clicked.connect(self._on_add)
        self._layout.addWidget(add_btn)

        self._channels_btn = QPushButton(I18n.translate('ui', 'channels_visibility') + "  ▾")
        self._channels_btn.setStyleSheet(_btn_add_ss())
        self._channels_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._channels_btn.setFixedHeight(30)
        self._channels_btn.clicked.connect(self._on_channels_menu)
        self._layout.addWidget(self._channels_btn)

        # Streamer mode is not a card, so it is not in the Channels menu: a
        # switch of its own right after it, the same QToggle as the other pages.
        tip = I18n.translate('ui', 'streamer_mode_tooltip')
        streamer_lbl = QLabel(I18n.translate('ui', 'streamer_mode'))
        streamer_lbl.setStyleSheet(
            f"color: {_theme.c('TEXT_PRIMARY')}; font-size: 11pt; background: transparent;"
        )
        streamer_lbl.setToolTip(tip)
        self._layout.addSpacing(8)
        self._layout.addWidget(streamer_lbl)
        self._streamer_toggle = QToggle(width=46, is_checkbox=True)
        self._streamer_toggle.setToolTip(tip)
        self._streamer_toggle.setChecked(self._read_streamer())
        self._streamer_toggle.toggled.connect(self.sig_toggle_streamer.emit)
        self._layout.addWidget(self._streamer_toggle)

        self._layout.addStretch(1)

    def set_streamer(self, on: bool) -> None:
        """Reflect a change made elsewhere (profile apply, settings reload)
        without echoing it back as a user toggle."""
        t = self._streamer_toggle
        if t.isChecked() != bool(on):
            t.blockSignals(True)
            t.setChecked(bool(on))
            t.blockSignals(False)
            t.update()

    # Menu order = the cards' order on the page. Aux and Output keep their
    # own settings and signals; the others share hidden_channels.
    _CHANNEL_ROWS = (("mic", "mic"), ("master", "master"), ("game", "game"),
                     ("chat", "chat"), ("media", "media"),
                     ("aux", "aux_channel"), ("output", "output_channel"))
    # Whether a DualSense is plugged in: set by the page.
    gamepad_present = False

    @staticmethod
    def _read_hidden() -> set[str]:
        from arctis_sound_manager.settings import GeneralSettings
        try:
            return set(GeneralSettings.read_from_file().hidden_channels or [])
        except Exception:  # noqa: BLE001
            return set()

    @staticmethod
    def _read_visibility() -> tuple[bool, bool]:
        """(aux_enabled, output_channel_visible), tolerant of a broken file."""
        from arctis_sound_manager.settings import GeneralSettings
        try:
            gs = GeneralSettings.read_from_file()
            return bool(gs.aux_enabled), bool(gs.output_channel_visible)
        except Exception:  # noqa: BLE001
            return False, True

    @staticmethod
    def _read_streamer() -> bool:
        from arctis_sound_manager.settings import GeneralSettings
        try:
            return bool(getattr(GeneralSettings.read_from_file(), "streamer_mode", False))
        except Exception:  # noqa: BLE001
            return False

    def _on_channels_menu(self) -> None:
        menu = self._build_channels_menu()
        menu.exec(self._channels_btn.mapToGlobal(
            self._channels_btn.rect().bottomLeft()))

    def _build_channels_menu(self) -> QMenu:
        """Split from _on_channels_menu so tests can inspect it without the
        modal .exec() a real click would trigger."""
        aux_on, output_on = self._read_visibility()

        menu = QMenu(self)
        menu.setStyleSheet(
            f"QMenu {{ background: {_theme.c('BG_BUTTON')}; color: {_theme.c('TEXT_PRIMARY')}; "
            f"border: 1px solid {_theme.c('BORDER')}; border-radius: 6px; padding: 4px; }}"
        )
        cb_style = (
            f"QCheckBox {{ color: {_theme.c('TEXT_PRIMARY')}; padding: 4px 16px; }}"
        )

        # A real QCheckBox per row via QWidgetAction rather than a checkable
        # QAction: a QAction closes the menu the moment it's triggered, which
        # would only ever let one channel be flipped per click of the
        # "Channels" button. A widget action's own checkbox isn't wired to
        # the menu's close-on-trigger behaviour, so the menu stays open and
        # both can be flipped in the same pass.
        hidden = self._read_hidden()
        rows = self._CHANNEL_ROWS
        if self.gamepad_present or "gamepad" in hidden:
            rows += (("gamepad", "gamepad"),)
        for channel, label_key in rows:
            cb = QCheckBox(I18n.translate('ui', label_key))
            cb.setStyleSheet(cb_style)
            cb.setProperty("channel", channel)
            if channel == "aux":
                cb.setChecked(aux_on)
                cb.toggled.connect(self.sig_toggle_aux.emit)
            elif channel == "output":
                cb.setChecked(output_on)
                cb.toggled.connect(self.sig_toggle_output.emit)
            else:
                cb.setChecked(channel not in hidden)
                cb.toggled.connect(lambda on, ch=channel: self.sig_toggle_channel.emit(ch, on))
            action = QWidgetAction(menu)
            action.setDefaultWidget(cb)
            menu.addAction(action)

        return menu

    def set_active(self, name: str | None) -> None:
        for n, btn in self._chips.items():
            btn.setStyleSheet(_chip_active_ss() if n == name else _chip_inactive_ss())

    def _make_chip(self, profile: Profile, is_active: bool) -> QPushButton:
        btn = QPushButton(profile.name)
        btn.setStyleSheet(_chip_active_ss() if is_active else _chip_inactive_ss())
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setFixedHeight(30)
        btn.clicked.connect(lambda _=False, p=profile: self._on_chip_click(p))
        btn.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        btn.customContextMenuRequested.connect(
            lambda pos, p=profile, b=btn: self._on_chip_context(p, b, pos)
        )
        return btn

    def _on_chip_click(self, profile: Profile) -> None:
        self.set_active(profile.name)
        self.sig_apply.emit(profile)

    def _on_chip_context(self, profile: Profile, btn: QPushButton, pos) -> None:
        menu = QMenu(self)
        menu.setStyleSheet(
            f"QMenu {{ background: {_theme.c('BG_BUTTON')}; color: {_theme.c('TEXT_PRIMARY')}; "
            f"border: 1px solid {_theme.c('BORDER')}; border-radius: 6px; padding: 4px; }}"
            f"QMenu::item {{ padding: 6px 16px; border-radius: 4px; }}"
            f"QMenu::item:selected {{ background: {_theme.c('ACCENT')}; color: #fff; }}"
        )
        auto_actions = self._add_output_profile_actions(menu, profile)
        menu.addSeparator()
        delete_action = menu.addAction(I18n.translate('ui', 'delete'))
        action = menu.exec(btn.mapToGlobal(pos))
        if action == delete_action:
            profile.delete()
            self.refresh()
            self.sig_changed.emit()
        elif action in auto_actions:
            auto_actions[action]()

    def _add_output_profile_actions(self, menu: QMenu, profile: Profile) -> dict:
        """A profile per output device (output_profiles.py): tie this profile
        to the output playing now, make it the fallback for unknown outputs,
        and the feature's own switches. Returns {action: what to do}."""
        from arctis_sound_manager import output_profiles as op
        cfg = op.load_config()
        out = op.current_output()
        actions: dict = {}

        def add(text: str, checked: bool, do, enabled: bool = True):
            a = menu.addAction(text)
            a.setCheckable(True)
            a.setChecked(checked)
            a.setEnabled(enabled)
            actions[a] = do
            return a

        if out is not None:
            key, label = out
            mine = cfg["outputs"].get(key, {}).get("profile") == profile.name
            add(I18n.translate('ui', 'output_profile_use_for').format(output=label), mine,
                lambda: op.set_output_profile(key, label, None if mine else profile.name))
        is_fb = cfg["fallback"] == profile.name
        add(I18n.translate('ui', 'output_profile_fallback'), is_fb,
            lambda: op.set_fallback(None if is_fb else profile.name))
        used_for = [v.get("label") or k for k, v in cfg["outputs"].items()
                    if v.get("profile") == profile.name]
        if used_for:
            info = menu.addAction(I18n.translate('ui', 'output_profile_used_for').format(
                outputs=", ".join(used_for)))
            info.setEnabled(False)
        menu.addSeparator()
        on = cfg["enabled"]
        add(I18n.translate('ui', 'output_profile_enabled'), on, lambda: op.set_enabled(not on))
        vol = cfg["include_volumes"]
        add(I18n.translate('ui', 'output_profile_volumes'), vol,
            lambda: op.set_include_volumes(not vol), enabled=on)
        return actions

    def _on_add(self) -> None:
        dlg = SaveProfileDialog(parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.refresh()
            self.sig_changed.emit()

    def _on_update(self) -> None:
        name = active_profile_name()
        if not name:
            return
        snapshot = snapshot_current()
        snapshot.name = name
        snapshot.save()
        if self._update_btn is not None:
            self._update_btn.setText(I18n.translate('ui', 'profile_updated'))
            self._update_btn.setEnabled(False)
            QTimer.singleShot(1500, self._reset_update_btn)

    def _reset_update_btn(self) -> None:
        try:
            if self._update_btn is not None:
                self._update_btn.setText("↺  " + I18n.translate('ui', 'update_profile'))
                self._update_btn.setEnabled(True)
        except RuntimeError:
            pass


class SaveProfileDialog(QDialog):
    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setWindowTitle(I18n.translate('ui', 'save_profile'))
        self.setMinimumWidth(360)
        self.setStyleSheet(
            f"background-color: {_theme.c('BG_MAIN')}; color: {_theme.c('TEXT_PRIMARY')};"
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)

        layout.addWidget(QLabel(
            I18n.translate('ui', 'save_profile_desc'),
            styleSheet=f"color: {_theme.c('TEXT_PRIMARY')}; font-size: 11pt; background: transparent;"
        ))

        self._name = QLineEdit()
        self._name.setPlaceholderText(I18n.translate('ui', 'profile_name_placeholder'))
        self._name.setStyleSheet(
            f"QLineEdit {{ background: {_theme.c('BG_BUTTON')}; border: 1px solid {_theme.c('BORDER')}; "
            f"border-radius: 6px; color: {_theme.c('TEXT_PRIMARY')}; padding: 6px 10px; font-size: 11pt; }}"
            f"QLineEdit:focus {{ border-color: {_theme.c('ACCENT')}; }}"
        )
        layout.addWidget(self._name)

        cb_style = f"color: {_theme.c('TEXT_SECONDARY')}; background: transparent;"

        self._cb_volumes = QCheckBox(I18n.translate('ui', 'include_volumes'))
        self._cb_volumes.setChecked(True)
        self._cb_volumes.setStyleSheet(cb_style)
        layout.addWidget(self._cb_volumes)

        self._cb_spatial = QCheckBox(I18n.translate('ui', 'include_spatial_audio'))
        self._cb_spatial.setChecked(True)
        self._cb_spatial.setStyleSheet(cb_style)
        layout.addWidget(self._cb_spatial)

        self._cb_eq_mode = QCheckBox(I18n.translate('ui', 'include_eq_mode'))
        self._cb_eq_mode.setChecked(True)
        self._cb_eq_mode.setStyleSheet(cb_style)
        layout.addWidget(self._cb_eq_mode)

        self._cb_output_devices = QCheckBox(I18n.translate('ui', 'include_output_devices'))
        self._cb_output_devices.setChecked(False)
        self._cb_output_devices.setStyleSheet(cb_style)
        layout.addWidget(self._cb_output_devices)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.button(QDialogButtonBox.StandardButton.Save).setStyleSheet(
            f"QPushButton {{ background: {_theme.c('ACCENT')}; color: #fff; border: none; "
            f"border-radius: 6px; padding: 6px 18px; font-size: 10pt; }}"
        )
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setStyleSheet(
            f"QPushButton {{ background: {_theme.c('BG_BUTTON')}; color: {_theme.c('TEXT_PRIMARY')}; border: none; "
            f"border-radius: 6px; padding: 6px 18px; font-size: 10pt; }}"
        )
        buttons.accepted.connect(self._on_save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _on_save(self) -> None:
        name = self._name.text().strip()
        if not name:
            self._name.setFocus()
            return

        profile = snapshot_current()
        profile.name = name

        if not self._cb_volumes.isChecked():
            profile.volumes = {}
        if not self._cb_spatial.isChecked():
            profile.spatial_audio = {}
        if not self._cb_eq_mode.isChecked():
            profile.eq_mode = ""
        if not self._cb_output_devices.isChecked():
            profile.output_devices = {}

        profile.save()
        self.accept()
