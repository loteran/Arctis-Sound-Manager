# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""
game_preset_watcher.py — the tray's view of the automatic game preset.

The decisions are made by ``game_preset_runner`` in asm-router, so they also
happen where there is no tray (Steam Deck Game Mode, #325). The tray starts a
runner as well, as a fallback for a setup where the router is not running; a
lock file makes only one of them act.

This class only reads what the acting runner writes: the game being played,
for the "Preset for <game>" submenu, and the last thing it did, for the bubble.
"""
from __future__ import annotations

import logging

from PySide6.QtCore import QObject, QTimer, Signal, Slot

from arctis_sound_manager.i18n import I18n

logger = logging.getLogger(__name__)

_POLL_INTERVAL_MS = 2000


def event_message(event: dict) -> str | None:
    kind = event.get("kind")
    if kind == "applied":
        return I18n.translate("ui", "auto_preset_applied").format(preset=event.get("preset", ""))
    if kind == "remembered":
        return I18n.translate("ui", "auto_preset_remembered").format(
            preset=event.get("preset", ""), game=event.get("game", ""))
    return None


class GamePresetWatcher(QObject):
    # Emitted when the runner applied or remembered a preset: (message)
    notify = Signal(str)

    def __init__(self, parent: QObject | None = None, *, start_fallback_runner: bool = True):
        super().__init__(parent)
        from arctis_sound_manager import game_preset_runner as gpr

        self._gpr = gpr
        state = gpr.read_state()
        # Things done before the tray started are not news.
        self._last_seq = int((state.get("event") or {}).get("seq", 0) or 0)
        self._game = None
        self._stop = None
        # The profile-per-output runner (asm-router) reports through the same
        # bubble: read its last event here rather than add a second timer.
        from arctis_sound_manager import output_profiles as op
        self._op = op
        self._last_out_seq = int((op.read_state().get("event") or {}).get("seq", 0) or 0)
        if start_fallback_runner:
            try:
                _thread, self._stop = gpr.start_thread()
            except Exception as e:  # noqa: BLE001
                logger.warning("Automatic game preset fallback unavailable: %s", e)

        self._timer = QTimer(self)
        self._timer.setInterval(_POLL_INTERVAL_MS)
        self._timer.timeout.connect(self._poll)

    # ── public ──────────────────────────────────────────────────────────────

    def start(self) -> None:
        self._timer.start()
        self._poll()

    def stop(self) -> None:
        self._timer.stop()
        if self._stop is not None:
            self._stop.set()

    @property
    def current_game(self):
        """Game being played, as the acting runner sees it (None if none)."""
        return self._game

    def association_changed(self) -> None:
        """The user changed a per-game choice: the runner sees it on its next tick."""

    # ── internals ───────────────────────────────────────────────────────────

    @Slot()
    def _poll(self) -> None:
        try:
            from arctis_sound_manager import game_presets as gp
            state = self._gpr.read_state()
            g = state.get("game")
            self._game = (gp.DetectedGame(str(g.get("key", "")), str(g.get("title", "")), None)
                          if g and g.get("key") and gp.is_enabled() else None)
            event = state.get("event") or {}
            seq = int(event.get("seq", 0) or 0)
            if seq > self._last_seq:
                self._last_seq = seq
                msg = event_message(event)
                if msg:
                    self.notify.emit(msg)
            elif seq < self._last_seq:
                self._last_seq = seq      # the state file was reset
            ev = self._op.read_state().get("event") or {}
            oseq = int(ev.get("seq", 0) or 0)
            if oseq > self._last_out_seq:
                self._last_out_seq = oseq
                self.notify.emit(I18n.translate("ui", "output_profile_applied").format(
                    profile=ev.get("profile", ""), output=ev.get("output", "")))
            elif oseq < self._last_out_seq:
                self._last_out_seq = oseq
        except Exception:
            logger.exception("game preset: reading the state failed")
