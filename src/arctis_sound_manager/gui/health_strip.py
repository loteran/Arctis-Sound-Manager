# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""
HealthStrip — one-line audio/USB health summary for the top of the Home page.

Fed by the daemon's GetHealth (polled through DbusWrapper.request_health). A
daemon without GetHealth makes the whole strip disappear: nothing to show is
better than a row of grey dots that suggests something is wrong.

The state -> text/colour mapping lives in pure functions (``health_view``) so it
can be tested without any widget.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

import shiboken6
from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

import arctis_sound_manager.gui.theme as _theme
from arctis_sound_manager.gui.dbus_wrapper import DbusWrapper
from arctis_sound_manager.i18n import I18n

# Same palette the Home status pills use.
STATE_COLORS = {
    'ok': '#04C5A8',       # teal
    'warn': '#FFA040',     # orange
    'bad': '#E04040',      # red
    'unknown': '#8D96AA',  # grey
}

# An automatic repair is worth mentioning only while it is still news.
RECENT_REPAIR = timedelta(minutes=10)


@dataclass
class HealthItem:
    key: str      # i18n label key suffix: pipewire / filter_chain / usb / headset
    state: str    # ok / warn / bad / unknown
    detail: str = ''  # raw detail appended to the label (e.g. "libusb")


@dataclass
class HealthView:
    items: list[HealthItem] = field(default_factory=list)
    stalled: bool = False
    repairing: bool = False
    auto_repaired_at: str | None = None   # "HH:MM" when a recent auto repair succeeded
    findings: list[str] = field(default_factory=list)


def _parse_iso(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def health_view(health: dict, now: datetime | None = None) -> HealthView:
    """Translate a GetHealth payload into what the strip shows."""
    pw = health.get('pipewire')
    fc = health.get('filter_chain')
    transport = health.get('transport')
    headset = health.get('headset')

    pw_state = {'ok': 'ok', 'stalled': 'bad', 'repairing': 'warn'}.get(pw, 'unknown')
    fc_state = {'ok': 'ok', 'down': 'bad'}.get(fc, 'unknown')
    if transport in ('libusb', 'hidraw'):
        # Consecutive failed exchanges mean the link exists but misbehaves.
        usb_state = 'warn' if (health.get('consecutive_failures') or 0) > 0 else 'ok'
    else:
        usb_state = 'unknown'
    hs_state = {'online': 'ok', 'offline': 'warn'}.get(headset, 'unknown')

    view = HealthView(
        items=[
            HealthItem('pipewire', pw_state),
            HealthItem('filter_chain', fc_state),
            HealthItem('usb', usb_state, transport or ''),
            HealthItem('headset', hs_state),
        ],
        stalled=(pw == 'stalled'),
        repairing=(pw == 'repairing'),
        findings=[str(f) for f in (health.get('settings_findings') or []) if f],
    )

    last = health.get('last_repair')
    if isinstance(last, dict) and last.get('auto') and last.get('ok'):
        at = _parse_iso(last.get('at'))
        if at is not None:
            current = now or (datetime.now(at.tzinfo) if at.tzinfo else datetime.now())
            if timedelta(0) <= current - at < RECENT_REPAIR:
                view.auto_repaired_at = at.strftime('%H:%M')
    return view


def _label_ss(color: str) -> str:
    return f"color: {color}; font-size: 9pt; background: transparent; border: none;"


class HealthStrip(QWidget):
    """Compact health row + repair banner + auto-repair / findings notes."""

    # Repair result is produced on a worker thread; the signal hops to the UI one.
    _sig_repair_done = Signal(object)

    def __init__(self, parent: QWidget | None = None, poll: bool = True):
        super().__init__(parent)
        self._poll = poll
        self._dismissed_findings: tuple[str, ...] | None = None
        self._repair_running = False
        self._last_health: dict | None = None
        self.setStyleSheet("background: transparent;")

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 10)
        outer.setSpacing(6)

        # ── Dots row ─────────────────────────────────────────────────────────
        self._row = QHBoxLayout()
        self._row.setSpacing(16)
        self._labels: dict[str, QLabel] = {}
        for key in ('pipewire', 'filter_chain', 'usb', 'headset'):
            lbl = QLabel()
            lbl.setTextFormat(Qt.TextFormat.RichText)
            self._labels[key] = lbl
            self._row.addWidget(lbl)
        self._row.addStretch()
        outer.addLayout(self._row)

        # ── Stalled banner ───────────────────────────────────────────────────
        self._banner = QWidget()
        self._banner.setObjectName('healthBanner')
        self._banner.setStyleSheet(
            f"QWidget#healthBanner {{ background-color: {_theme.c('BG_CARD')}; "
            f"border: 1px solid {STATE_COLORS['bad']}; border-radius: 8px; }}"
        )
        bl = QHBoxLayout(self._banner)
        bl.setContentsMargins(12, 6, 12, 6)
        self._banner_lbl = QLabel(I18n.translate('ui', 'health_stalled'))
        self._banner_lbl.setStyleSheet(
            f"color: {_theme.c('TEXT_PRIMARY')}; font-size: 10pt; background: transparent; border: none;")
        bl.addWidget(self._banner_lbl, 1)
        self._repair_btn = QPushButton(I18n.translate('ui', 'health_repair'))
        self._repair_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._repair_btn.setStyleSheet(
            f"QPushButton {{ background: {_theme.c('ACCENT')}; border: none; border-radius: 4px; "
            f"color: #fff; font-size: 10pt; padding: 3px 12px; }}"
            f"QPushButton:disabled {{ background: {_theme.c('BG_BUTTON')}; color: {_theme.c('TEXT_SECONDARY')}; }}"
        )
        self._repair_btn.clicked.connect(self._on_repair)
        bl.addWidget(self._repair_btn)
        self._banner.hide()
        outer.addWidget(self._banner)

        # ── Info line (auto repair / repair result) ──────────────────────────
        self._info = QLabel()
        self._info.setStyleSheet(_label_ss(_theme.c('TEXT_SECONDARY')))
        self._info.setWordWrap(True)
        self._info.hide()
        outer.addWidget(self._info)

        # ── Settings findings (dismissible) ──────────────────────────────────
        self._findings_row = QWidget()
        fl = QHBoxLayout(self._findings_row)
        fl.setContentsMargins(0, 0, 0, 0)
        self._findings_lbl = QLabel()
        self._findings_lbl.setWordWrap(True)
        self._findings_lbl.setStyleSheet(_label_ss(STATE_COLORS['warn']))
        fl.addWidget(self._findings_lbl, 1)
        dismiss = QPushButton("✕")
        dismiss.setFixedSize(20, 20)
        dismiss.setCursor(Qt.CursorShape.PointingHandCursor)
        dismiss.setStyleSheet(
            f"QPushButton {{ background: transparent; border: none; color: {_theme.c('TEXT_SECONDARY')}; }}"
            f"QPushButton:hover {{ color: {_theme.c('TEXT_PRIMARY')}; }}"
        )
        dismiss.clicked.connect(self._dismiss_findings)
        fl.addWidget(dismiss)
        self._findings_row.hide()
        outer.addWidget(self._findings_row)

        self._sig_repair_done.connect(self._on_repair_done)

        # Hidden until the daemon proves it has GetHealth.
        self.hide()

        self._dbus: DbusWrapper | None = None
        if poll:
            self._dbus = DbusWrapper(self)
            # Polling follows the visibility of the hosting page (the strip
            # hides itself until the daemon answers, so its own show/hide
            # events cannot drive it). Nothing runs until the page is shown.
            self._dbus.sig_health.connect(self.update_health)
            dbus = self._dbus
            self.destroyed.connect(lambda *_: dbus.stop_health())
            host = parent if parent is not None else None
            if host is not None:
                host.installEventFilter(self)
                if host.isVisible():
                    self.start_polling()

    def start_polling(self) -> None:
        if self._dbus is not None:
            self._dbus.request_health(2)

    def stop_polling(self) -> None:
        if self._dbus is not None:
            self._dbus.stop_health()

    def eventFilter(self, obj, event):  # noqa: N802 (Qt override)
        if obj is self.parent():
            t = event.type()
            if t == QEvent.Type.Show:
                self.start_polling()
            elif t in (QEvent.Type.Hide, QEvent.Type.Close):
                self.stop_polling()
        return super().eventFilter(obj, event)

    # ── Public ───────────────────────────────────────────────────────────────

    def update_health(self, health) -> None:
        """Slot for DbusWrapper.sig_health: dict, or None = no GetHealth."""
        if not isinstance(health, dict) or not health:
            self._last_health = None
            self.hide()
            return
        self._last_health = health
        view = health_view(health)

        for item in view.items:
            color = STATE_COLORS[item.state]
            text = I18n.translate('ui', f'health_{item.key}')
            if item.detail:
                text += f' ({item.detail})'
            self._labels[item.key].setText(
                f"<span style='color:{color}'>●</span> "
                f"<span style='color:{_theme.c('TEXT_SECONDARY')}'>{text}</span>"
            )
            self._labels[item.key].setStyleSheet("font-size: 9pt; background: transparent;")

        if not self._repair_running:
            self._banner.setVisible(view.stalled)
            if view.auto_repaired_at:
                self._info.setText(I18n.translate('ui', 'health_auto_repaired').format(
                    time=view.auto_repaired_at))
                self._info.show()
            elif not self._info.property('sticky'):
                self._info.hide()

        findings = tuple(view.findings)
        if findings and findings != self._dismissed_findings:
            self._findings_lbl.setText(
                I18n.translate('ui', 'health_findings').format(items='; '.join(findings)))
            self._findings_row.show()
        else:
            self._findings_row.hide()

        self.show()

    # ── Repair / dismiss ─────────────────────────────────────────────────────

    def _on_repair(self) -> None:
        if self._repair_running:
            return
        self._repair_running = True
        self._repair_btn.setEnabled(False)
        self._repair_btn.setText(I18n.translate('ui', 'health_repairing'))
        self._info.setProperty('sticky', False)
        def _deliver(result, _self=self) -> None:
            # Worker thread: drop the result if the widget is already gone.
            if shiboken6.isValid(_self):
                try:
                    _self._sig_repair_done.emit(result)
                except RuntimeError:
                    pass
        DbusWrapper.request_repair_audio(_deliver)

    def _on_repair_done(self, result) -> None:
        self._repair_running = False
        self._repair_btn.setEnabled(True)
        self._repair_btn.setText(I18n.translate('ui', 'health_repair'))
        ok = bool(isinstance(result, dict) and result.get('ok'))
        if ok:
            self._banner.hide()
            self._info.setText(I18n.translate('ui', 'health_repair_ok'))
        else:
            err = (result or {}).get('error') if isinstance(result, dict) else None
            self._info.setText(I18n.translate('ui', 'health_repair_failed').format(
                error=err or 'unknown'))
        # Keep the result visible for a while: polling would otherwise wipe
        # it on the very next tick.
        self._info.setProperty('sticky', True)
        self._info.show()
        QTimer.singleShot(15000, self, lambda: self._info.setProperty('sticky', False))

    def _dismiss_findings(self) -> None:
        if self._last_health:
            self._dismissed_findings = tuple(
                str(f) for f in (self._last_health.get('settings_findings') or []) if f)
        self._findings_row.hide()

    def closeEvent(self, event) -> None:  # noqa: N802 (Qt override)
        self.stop_polling()
        super().closeEvent(event)
