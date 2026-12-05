# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""
ReportBugDialog — modal dialog to review and submit a bug report to GitHub.
"""
import subprocess
import webbrowser
from typing import Optional

from PySide6.QtCore import QTimer, Qt, QUrl
from PySide6.QtGui import QClipboard, QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)

from arctis_sound_manager.i18n import I18n
from arctis_sound_manager.bug_reporter import (
    clear_crash_report,
    format_bug_report,
    format_bug_report_short,
    github_issue_url,
    is_gh_cli_ready,
    submit_via_gh_cli,
    write_full_report_to_file,
)
import arctis_sound_manager.gui.theme as _theme

def _btn_ss(bg: str, fg: str, hover: str) -> str:
    return (
        f"QPushButton {{ background-color: {bg}; color: {fg}; border: none; "
        f"border-radius: 6px; padding: 8px 18px; font-size: 10pt; }}"
        f"QPushButton:hover {{ background-color: {hover}; }}"
    )


class ReportBugDialog(QDialog):
    """
    Shows a previewable bug report. Two artefacts:
      - a short summary that goes into the GitHub URL `?body=` (fits in
        the URL, no truncation).
      - a full diagnostic file written to ~/.cache/arctis-sound-manager/
        reports/ that the user drag-and-drops into the issue editor.
    """

    def __init__(
        self,
        traceback_str: Optional[str] = None,
        is_crash: bool = False,
        parent=None,
        live_snapshot=None,
    ):
        super().__init__(parent)
        # State captured at click time by the tray's "Report a problem now";
        # reused for every report variant so they all show the same moment.
        self._live_snapshot = live_snapshot
        self._is_crash = is_crash
        self._traceback = traceback_str
        self._report_path = None  # set when the user clicks "Open issue"
        self.setWindowTitle("Report a bug — Arctis Sound Manager")  # brand name stays fixed
        self.setMinimumSize(720, 580)
        self.setStyleSheet(f"background-color: {_theme.c('BG_MAIN')}; color: {_theme.c('TEXT_PRIMARY')};")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(28, 28, 28, 20)
        layout.setSpacing(14)

        # ── Title / subtitle ────────────────────────────────────────────────
        if is_crash:
            title_text = I18n.translate('ui', 'report_crash_title')
            sub_text = I18n.translate('ui', 'report_crash_sub')
        else:
            title_text = I18n.translate('ui', 'report_bug')
            sub_text = I18n.translate('ui', 'report_bug_sub')

        title_lbl = QLabel(title_text)
        title_lbl.setStyleSheet(
            f"color: {_theme.c('TEXT_PRIMARY')}; font-size: 15pt; font-weight: bold; background: transparent;"
        )
        layout.addWidget(title_lbl)

        sub_lbl = QLabel(sub_text)
        sub_lbl.setStyleSheet(
            f"color: {_theme.c('TEXT_SECONDARY')}; font-size: 10pt; background: transparent;"
        )
        sub_lbl.setWordWrap(True)
        layout.addWidget(sub_lbl)

        # ── User description (free-form, prepended to both body + file) ──────
        desc_hint = QLabel(I18n.translate('ui', 'report_desc_hint'))
        desc_hint.setStyleSheet(
            f"color: {_theme.c('TEXT_SECONDARY')}; font-size: 9pt; background: transparent;"
        )
        layout.addWidget(desc_hint)

        self._description = QPlainTextEdit()
        self._description.setStyleSheet(
            f"QPlainTextEdit {{"
            f"  background-color: {_theme.c('BG_CARD')}; color: {_theme.c('TEXT_PRIMARY')};"
            f"  border: 1px solid {_theme.c('BORDER')}; border-radius: 6px;"
            f"  font-size: 10pt; padding: 8px;"
            f"}}"
        )
        self._description.setPlaceholderText(I18n.translate('ui', 'report_desc_placeholder'))
        self._description.setMaximumHeight(140)
        layout.addWidget(self._description)

        # ── Preview of the FULL report (read-only, just for review) ─────────
        hint = QLabel(I18n.translate('ui', 'report_preview_hint'))
        hint.setStyleSheet(
            f"color: {_theme.c('TEXT_SECONDARY')}; font-size: 9pt; background: transparent;"
        )
        layout.addWidget(hint)

        self._editor = QPlainTextEdit()
        self._editor.setReadOnly(True)
        self._editor.setStyleSheet(
            f"QPlainTextEdit {{"
            f"  background-color: {_theme.c('BG_CARD')}; color: {_theme.c('TEXT_PRIMARY')};"
            f"  border: 1px solid {_theme.c('BORDER')}; border-radius: 6px;"
            f"  font-family: monospace; font-size: 9pt; padding: 8px;"
            f"}}"
        )
        self._editor.setPlainText(format_bug_report(traceback_str, self._live_snapshot))
        layout.addWidget(self._editor, stretch=1)

        # ── Status line shown after the report file is written ──────────────
        self._status_lbl = QLabel("")
        self._status_lbl.setStyleSheet(
            f"color: {_theme.c('ACCENT')}; font-size: 9pt; background: transparent;"
        )
        self._status_lbl.setWordWrap(True)
        layout.addWidget(self._status_lbl)

        # ── Buttons ─────────────────────────────────────────────────────────
        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)

        self._copy_btn = QPushButton(I18n.translate('ui', 'copy_full_report'))
        self._copy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._copy_btn.setStyleSheet(
            _btn_ss(_theme.c('BG_BUTTON'), _theme.c('TEXT_PRIMARY'), _theme.c('BG_BUTTON_HOVER'))
        )
        self._copy_btn.clicked.connect(self._copy)
        btn_row.addWidget(self._copy_btn)

        self._open_folder_btn = QPushButton(I18n.translate('ui', 'open_folder'))
        self._open_folder_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._open_folder_btn.setStyleSheet(
            _btn_ss(_theme.c('BG_BUTTON'), _theme.c('TEXT_PRIMARY'), _theme.c('BG_BUTTON_HOVER'))
        )
        self._open_folder_btn.clicked.connect(self._open_folder)
        self._open_folder_btn.setEnabled(False)
        btn_row.addWidget(self._open_folder_btn)

        btn_row.addStretch()

        close_btn = QPushButton(I18n.translate('ui', 'close'))
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setStyleSheet(
            _btn_ss(_theme.c('BG_BUTTON'), _theme.c('TEXT_PRIMARY'), _theme.c('BG_BUTTON_HOVER'))
        )
        close_btn.clicked.connect(self.accept)
        btn_row.addWidget(close_btn)

        # If `gh` CLI is installed and authenticated, offer one-click auto-
        # submission (creates a secret gist with the full diagnostic + an
        # issue linking to it, all without leaving ASM). Falls back to the
        # manual drag-and-drop flow otherwise.
        self._gh_ready = is_gh_cli_ready()

        if self._gh_ready:
            self._auto_btn = QPushButton(I18n.translate('ui', 'submit_auto_gh'))
            self._auto_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self._auto_btn.setToolTip(
                "Creates a secret GitHub gist with the full diagnostic, "
                "then opens a new issue linking to it. Uses your gh CLI auth."
            )
            self._auto_btn.setStyleSheet(
                _btn_ss(_theme.c('ACCENT'), "#ffffff", _theme.c('BG_BUTTON_HOVER'))
            )
            self._auto_btn.clicked.connect(self._submit_auto)
            btn_row.addWidget(self._auto_btn)

        self._github_btn = QPushButton(
            I18n.translate('ui', 'open_github_issue') if not self._gh_ready else I18n.translate('ui', 'open_manually')
        )
        self._github_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        gh_bg = _theme.c('BG_BUTTON') if self._gh_ready else _theme.c('ACCENT')
        gh_fg = _theme.c('TEXT_PRIMARY') if self._gh_ready else "#ffffff"
        self._github_btn.setStyleSheet(
            _btn_ss(gh_bg, gh_fg, _theme.c('BG_BUTTON_HOVER'))
        )
        self._github_btn.clicked.connect(self._open_github)
        btn_row.addWidget(self._github_btn)

        layout.addLayout(btn_row)

        # Clear crash file as soon as the dialog is shown
        if is_crash:
            clear_crash_report()

    def _user_description_block(self) -> str:
        """Markdown block with the user's free-form description, or empty
        string if they didn't write anything. Goes at the TOP of both the
        short URL body and the full diagnostic file so it's the first thing
        a maintainer sees on the issue."""
        text = (self._description.toPlainText() if hasattr(self, '_description') else '').strip()
        if not text:
            return ''
        return f'## What happened\n{text}\n\n'

    def _write_full_report_with_description(self) -> None:
        """Write the full diagnostic to disk with the user's description
        prepended. Stored in self._report_path."""
        body = format_bug_report(self._traceback, self._live_snapshot)
        prefix = self._user_description_block()
        full = prefix + body if prefix else body
        target = write_full_report_to_file(self._traceback, self._live_snapshot)
        if prefix:
            target.write_text(full, encoding='utf-8')
        self._report_path = target

    def _copy(self) -> None:
        self.activateWindow()
        QApplication.clipboard().setText(self._editor.toPlainText(), QClipboard.Mode.Clipboard)
        self._copy_btn.setText(I18n.translate('ui', 'copied'))
        self._copy_btn.setEnabled(False)
        # context=self: cancels the timer if the dialog is destroyed before it
        # fires, avoiding a shiboken use-after-free on the button (issue #100).
        QTimer.singleShot(2000, self, lambda: (self._copy_btn.setText(I18n.translate('ui', 'copy_full_report')), self._copy_btn.setEnabled(True)))

    def _open_folder(self) -> None:
        if self._report_path is None:
            return
        # Prefer the FreeDesktop file manager so the file is selected, not
        # just the folder opened. Fallback to QDesktopServices if dbus call
        # isn't available (no DE / minimal session).
        try:
            subprocess.Popen([
                "dbus-send", "--session", "--print-reply",
                "--dest=org.freedesktop.FileManager1",
                "/org/freedesktop/FileManager1",
                "org.freedesktop.FileManager1.ShowItems",
                f"array:string:file://{self._report_path}",
                "string:",
            ])
        except Exception:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._report_path.parent)))

    def _submit_auto(self) -> None:
        """One-click submission via gh CLI: write the full report → upload as
        secret gist → create the issue with the gist link → open the new issue
        URL in the browser. Falls back to the manual flow if anything fails."""
        try:
            self._write_full_report_with_description()
        except Exception as e:
            self._status_lbl.setText(f"Could not write diagnostic file: {e!r}")
            return

        title = I18n.translate('ui', 'crash_report_title') if self._is_crash else I18n.translate('ui', 'bug_report_title')
        short = self._user_description_block() + format_bug_report_short(
            self._traceback, attachment_path=None, live_snapshot=self._live_snapshot)

        self._auto_btn.setEnabled(False)
        self._auto_btn.setText(I18n.translate('ui', 'uploading'))
        QApplication.processEvents()

        issue_url = submit_via_gh_cli(title, short, self._report_path)
        if not issue_url:
            self._status_lbl.setText(
                "gh CLI submission failed (auth expired or network issue). "
                "Falling back to the manual flow — opening browser now."
            )
            self._auto_btn.setEnabled(True)
            self._auto_btn.setText(I18n.translate('ui', 'submit_auto_gh'))
            self._open_github()
            return

        self._status_lbl.setText(f"Issue filed: {issue_url}")
        webbrowser.open(issue_url)
        self._auto_btn.setText(I18n.translate('ui', 'issue_filed'))
        self._open_folder_btn.setEnabled(True)

    def _open_github(self) -> None:
        # 1. Save the full report (with user description prepended) to a local
        # file the user can drag-and-drop into the GitHub editor.
        try:
            self._write_full_report_with_description()
        except Exception as e:
            self._status_lbl.setText(f"Could not write diagnostic file: {e!r}")
            return

        # 2. Build a short URL body that fits in `?body=`, including the user's
        # description at the top.
        title = I18n.translate('ui', 'crash_report_title') if self._is_crash else I18n.translate('ui', 'bug_report_title')
        short = self._user_description_block() + format_bug_report_short(
            self._traceback, attachment_path=self._report_path,
            live_snapshot=self._live_snapshot,
        )
        url = github_issue_url(title, body=short)

        # 3. Open the browser. Browsers cap URLs around 8 kB; if we exceed,
        # fall back to a body-less URL and put the short summary on the
        # clipboard so the user can paste manually.
        if len(url) > 7500:
            QApplication.clipboard().setText(short, QClipboard.Mode.Clipboard)
            url = github_issue_url(title)
            self._status_lbl.setText(
                f"Diagnostic saved to {self._report_path}. "
                "Short summary copied to clipboard (URL was too long for the browser) — "
                "paste it as the issue body, then drag-and-drop the file as an attachment."
            )
        else:
            self._status_lbl.setText(
                f"Diagnostic saved to {self._report_path}. "
                "GitHub editor will open with the summary pre-filled — drag-and-drop "
                "the file from the folder below into the editor as an attachment."
            )

        webbrowser.open(url)
        self._open_folder_btn.setEnabled(True)
        self._github_btn.setText(I18n.translate('ui', 'issue_opened'))
        self._github_btn.setEnabled(False)
        QTimer.singleShot(
            6000,
            lambda: (self._github_btn.setText(I18n.translate('ui', 'open_github_issue')), self._github_btn.setEnabled(True)),
        )
