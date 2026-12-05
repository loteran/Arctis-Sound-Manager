# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""
ProbeDialog — "Help map your headset" assistant around ``asm-cli tools probe``.

Probes sent while the headset was off, or while another program held the
device, came back with no answer to any query and taught nothing (#331). The
dialog walks through the checks that avoid that, then runs the probe and
formats the result for GitHub.
"""
from __future__ import annotations

import json
import os
import webbrowser
from pathlib import Path
from typing import Any

from PySide6.QtCore import QThread, Signal
from PySide6.QtGui import QClipboard
from PySide6.QtWidgets import (QApplication, QDialog, QHBoxLayout, QLabel,
                               QPlainTextEdit, QProgressBar, QPushButton,
                               QVBoxLayout)

import arctis_sound_manager.gui.theme as _theme
from arctis_sound_manager.cli_tools import (probe_device_via_dbus,
                                            probe_entry_answered,
                                            probe_field_values,
                                            probe_unanswered)
from arctis_sound_manager.gui.dbus_wrapper import call_status_method
from arctis_sound_manager.i18n import I18n
from arctis_sound_manager.power_status import HeadsetPower, extract_power_status

PROBE_ISSUE_URL = 'https://github.com/loteran/Arctis-Sound-Manager/issues/331'


# ── Pure helpers (unit-tested) ───────────────────────────────────────────────

def scan_hidraw_holders(proc_root: Path = Path('/proc'),
                        own_pids: set[int] | None = None) -> list[tuple[int, str, str]]:
    """Processes that have a /dev/hidraw* node open: [(pid, name, node)].

    Best effort: reads /proc/<pid>/fd symlinks, which only works for processes
    of the same user (others raise PermissionError and are skipped). ASM's own
    processes (asm-daemon, asm-gui...) and this process are left out, since
    holding the device is their job.
    """
    own = {os.getpid()} if own_pids is None else own_pids
    found: list[tuple[int, str, str]] = []
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return found
    for entry in entries:
        if not entry.name.isdigit() or int(entry.name) in own:
            continue
        pid = int(entry.name)
        try:
            name = (entry / 'comm').read_text().strip()
            cmdline = (entry / 'cmdline').read_text(errors='replace').replace('\0', ' ')
        except OSError:
            continue
        if 'asm-' in name or 'arctis' in name.lower() or 'asm-' in cmdline.split(' ')[0] \
                or 'arctis_sound_manager' in cmdline or 'arctis-sound-manager' in cmdline:
            continue
        try:
            fds = list((entry / 'fd').iterdir())
        except OSError:
            continue
        nodes: set[str] = set()
        for fd in fds:
            try:
                target = os.readlink(fd)
            except OSError:
                continue
            if target.startswith('/dev/hidraw'):
                nodes.add(target)
        for node in sorted(nodes):
            found.append((pid, name, node))
    return found


def summarize_probe(result: dict[str, Any]) -> list[tuple[str, bool]]:
    """[(query name, answered)] — a query counts as answered when a frame
    came back that carries its opcode, or any raw frame when the profile has
    no field layout for it."""
    out = []
    for entry in result.get('replies') or []:
        if entry.get('fields'):
            answered = probe_field_values(entry) is not None
        else:
            answered = probe_entry_answered(entry)
        out.append((entry.get('name', '?'), answered))
    return out


def probe_hint_key(result: dict[str, Any]) -> str | None:
    """i18n key of the hint to show under a probe result, if any."""
    if not result.get('ok', True) and not result.get('replies'):
        return 'probe_failed'
    if probe_unanswered(result):
        return 'probe_none_answered'
    return None


def probe_markdown(result: dict[str, Any]) -> str:
    """The result ready to paste into the GitHub issue."""
    lines = ['### Probe result', '', '| Query | Answered |', '|---|---|']
    for name, answered in summarize_probe(result):
        lines.append(f"| {name} | {'yes' if answered else 'no answer'} |")
    lines += ['', '```json', json.dumps(result, indent=2, ensure_ascii=False), '```']
    return '\n'.join(lines)


# ── Worker ───────────────────────────────────────────────────────────────────

class _ProbeWorker(QThread):
    done = Signal(object)

    def run(self) -> None:
        try:
            self.done.emit(probe_device_via_dbus(timeout=65.0))
        except Exception as e:  # probe_device_via_dbus is not meant to raise
            self.done.emit({'ok': False, 'error': repr(e)})


class _StatusWorker(QThread):
    done = Signal(object)

    def run(self) -> None:
        self.done.emit(call_status_method('GetStatus'))


# Workers outlive the dialog when it is closed mid-probe: destroying a running
# QThread aborts the process, so they stay referenced until they finish.
_RUNNING: set[QThread] = set()


def _start(worker: QThread) -> None:
    _RUNNING.add(worker)
    worker.finished.connect(lambda: _RUNNING.discard(worker))
    worker.start()


# ── Dialog ───────────────────────────────────────────────────────────────────

def _btn_ss(bg: str, fg: str, hover: str) -> str:
    return (f"QPushButton {{ background-color: {bg}; color: {fg}; border: none; "
            f"border-radius: 6px; padding: 8px 18px; font-size: 10pt; }}"
            f"QPushButton:hover {{ background-color: {hover}; }}"
            f"QPushButton:disabled {{ color: {_theme.c('TEXT_SECONDARY')}; }}")


class ProbeDialog(QDialog):
    def __init__(self, status: dict | None = None, parent=None):
        super().__init__(parent)
        self._result: dict[str, Any] | None = None
        self._worker: QThread | None = None
        self._status_worker: QThread | None = None
        self.setWindowTitle(I18n.translate('ui', 'probe_title'))
        self.setMinimumSize(640, 560)
        self.setStyleSheet(f"background-color: {_theme.c('BG_MAIN')}; color: {_theme.c('TEXT_PRIMARY')};")

        lay = QVBoxLayout(self)
        lay.setContentsMargins(28, 24, 28, 20)
        lay.setSpacing(10)

        title = QLabel(I18n.translate('ui', 'probe_title'))
        title.setStyleSheet("font-size: 15pt; font-weight: bold; background: transparent;")
        lay.addWidget(title)
        intro = QLabel(I18n.translate('ui', 'probe_intro'))
        intro.setWordWrap(True)
        intro.setStyleSheet(f"color: {_theme.c('TEXT_SECONDARY')}; font-size: 10pt; background: transparent;")
        lay.addWidget(intro)

        self._step1 = self._step_label(lay, 'probe_step1')
        self._step2 = self._step_label(lay, 'probe_step2')
        self._step3_lbl = self._step_label(lay, 'probe_step3')
        self._step3_lbl.setText(I18n.translate('ui', 'probe_step3'))

        self._progress = QProgressBar()
        self._progress.setRange(0, 0)
        self._progress.setTextVisible(False)
        self._progress.setFixedHeight(6)
        self._progress.hide()
        lay.addWidget(self._progress)

        self._hint = QLabel()
        self._hint.setWordWrap(True)
        self._hint.setStyleSheet("color: #FFA040; font-size: 10pt; background: transparent;")
        self._hint.hide()
        lay.addWidget(self._hint)

        self._summary = QPlainTextEdit()
        self._summary.setReadOnly(True)
        self._summary.setStyleSheet(
            f"QPlainTextEdit {{ background-color: {_theme.c('BG_CARD')}; color: {_theme.c('TEXT_PRIMARY')}; "
            f"border: 1px solid {_theme.c('BORDER')}; border-radius: 6px; "
            f"font-family: monospace; font-size: 9pt; padding: 8px; }}")
        lay.addWidget(self._summary, 1)

        row = QHBoxLayout()
        self._run_btn = self._button(I18n.translate('ui', 'probe_run'), accent=True)
        self._run_btn.clicked.connect(self._run_probe)
        row.addWidget(self._run_btn)
        self._copy_btn = self._button(I18n.translate('ui', 'probe_copy'))
        self._copy_btn.clicked.connect(self._copy)
        self._copy_btn.setEnabled(False)
        row.addWidget(self._copy_btn)
        issue_btn = self._button(I18n.translate('ui', 'probe_open_issue'))
        issue_btn.clicked.connect(lambda: webbrowser.open(PROBE_ISSUE_URL))
        row.addWidget(issue_btn)
        row.addStretch()
        close = self._button(I18n.translate('ui', 'close'))
        close.clicked.connect(self.accept)
        row.addWidget(close)
        lay.addLayout(row)

        self._check_headset(status)
        self._refresh_holders()

    # -- construction helpers -------------------------------------------------

    def _step_label(self, lay: QVBoxLayout, _key: str) -> QLabel:
        lbl = QLabel()
        lbl.setWordWrap(True)
        lbl.setStyleSheet("font-size: 10pt; background: transparent;")
        lay.addWidget(lbl)
        return lbl

    def _button(self, text: str, accent: bool = False) -> QPushButton:
        b = QPushButton(text)
        bg = _theme.c('ACCENT') if accent else _theme.c('BG_BUTTON')
        fg = '#ffffff' if accent else _theme.c('TEXT_PRIMARY')
        b.setStyleSheet(_btn_ss(bg, fg, _theme.c('BG_BUTTON_HOVER')))
        return b

    # -- step 1: headset online -------------------------------------------------

    def _check_headset(self, status: dict | None) -> None:
        if status:
            self._show_headset(status)
            return
        self._step1.setText(I18n.translate('ui', 'probe_checking'))
        self._status_worker = _StatusWorker()
        self._status_worker.done.connect(self._show_headset)
        _start(self._status_worker)

    def _show_headset(self, status) -> None:
        if not status:
            text, color = I18n.translate('ui', 'probe_daemon_unreachable'), '#E04040'
        elif extract_power_status(status) == HeadsetPower.OFF:
            text, color = I18n.translate('ui', 'probe_headset_off'), '#FFA040'
        else:
            text, color = I18n.translate('ui', 'probe_headset_ok'), '#04C5A8'
        self._step1.setText(f"<span style='color:{color}'>●</span> {text}")

    # -- step 2: other processes ------------------------------------------------

    def _refresh_holders(self) -> None:
        try:
            holders = scan_hidraw_holders()
        except Exception:
            holders = []
        if holders:
            names = ', '.join(sorted({f'{n} (pid {p})' for p, n, _ in holders}))
            text = (f"<span style='color:#FFA040'>●</span> "
                    + I18n.translate('ui', 'probe_holders_found').format(names=names))
        else:
            text = (f"<span style='color:#04C5A8'>●</span> "
                    + I18n.translate('ui', 'probe_holders_none'))
        self._step2.setText(text)

    # -- step 3: run ------------------------------------------------------------

    def _run_probe(self) -> None:
        self._run_btn.setEnabled(False)
        self._copy_btn.setEnabled(False)
        self._hint.hide()
        self._summary.setPlainText(I18n.translate('ui', 'probe_running'))
        self._progress.show()
        self._refresh_holders()
        self._worker = _ProbeWorker()
        self._worker.done.connect(self._on_probe_done)
        _start(self._worker)

    def _on_probe_done(self, result) -> None:
        self._progress.hide()
        self._run_btn.setEnabled(True)
        if not isinstance(result, dict):
            result = {'ok': False, 'error': 'invalid_reply'}
        self._result = result
        lines = []
        for name, answered in summarize_probe(result):
            mark = I18n.translate('ui', 'probe_answered' if answered else 'probe_no_answer')
            lines.append(f"{'+' if answered else '-'} {name}: {mark}")
        if not lines:
            lines.append(str(result.get('error') or I18n.translate('ui', 'probe_failed')))
        self._summary.setPlainText('\n'.join(lines))
        key = probe_hint_key(result)
        if key:
            self._hint.setText(I18n.translate('ui', key))
            self._hint.show()
        self._copy_btn.setEnabled(bool(result.get('replies')))

    def _copy(self) -> None:
        if self._result is not None:
            QApplication.clipboard().setText(probe_markdown(self._result), QClipboard.Mode.Clipboard)
            self._copy_btn.setText(I18n.translate('ui', 'copied'))
