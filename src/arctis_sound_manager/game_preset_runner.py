# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later
"""Automatic Sonar Game preset per game, without a window.

It used to live in the tray, so it only worked while the tray did. In the
Steam Deck's Game Mode there is no tray: gamescope shows no desktop, and the
tray started by the Plasma session dies with it — so games never got their
preset there (#325). This runs in asm-router, which has no window and runs in
every session.

The tray starts one too, as a fallback for a setup where the router is not
running. A lock file makes exactly one of them act; the other stays idle and
takes over if the first one exits (the kernel drops the lock with the process).

Each tick detects the game (``game_presets``), lets ``AutoPresetController``
decide, and applies the preset through ``asm-cli preset`` in a child process:
importing the Sonar page here would keep ~40 MB of Qt in the router for good.

What the tray shows (the game's submenu, the "preset applied" bubble) comes
from a small state file this writes: ``STATE_FILE``.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from arctis_sound_manager import game_presets as gp
from arctis_sound_manager.sonar_preset_files import (
    CFG,
    active_preset_name,
    list_preset_files,
)

log = logging.getLogger(__name__)

POLL_SECONDS = 5.0
APPLY_TIMEOUT = 60.0
LOCK_FILE = CFG / ".game_preset.lock"
STATE_FILE = CFG / ".game_preset_state.json"


def _eq_mode(cfg: Path = CFG) -> str:
    try:
        return (cfg / ".eq_mode").read_text().strip() or "custom"
    except OSError:
        return "custom"


def apply_with_cli(name: str) -> bool:
    """Apply *name* on the Game channel the way ``asm-cli preset`` does."""
    cmd = [sys.executable, "-m", "arctis_sound_manager.scripts.cli", "preset", "game", name]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=APPLY_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.warning("game preset: could not apply %r: %s", name, exc)
        return False
    if r.returncode != 0:
        log.warning("game preset: applying %r failed: %s", name, (r.stderr or r.stdout).strip()[-300:])
        return False
    return True


def read_state(path: Path | None = None) -> dict:
    """``{"game": {"key", "title"} | None, "event": {...} | None}``, empty on any error."""
    try:
        raw = json.loads((path or STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"game": None, "event": None}
    if not isinstance(raw, dict):
        return {"game": None, "event": None}
    game = raw.get("game") if isinstance(raw.get("game"), dict) else None
    event = raw.get("event") if isinstance(raw.get("event"), dict) else None
    return {"game": game, "event": event}


class GamePresetRunner:
    def __init__(self, *, detect=None, apply=None, list_presets=None,
                 current_preset=None, eq_mode=None,
                 lock_file: Path | None = None, state_file: Path | None = None):
        self._detect = detect or gp.detect_current_game
        self._apply = apply or apply_with_cli
        self._list = list_presets or (lambda: list(list_preset_files("game").keys()))
        self._current = current_preset or (lambda: active_preset_name("game") or None)
        self._eq_mode = eq_mode or _eq_mode
        self._lock_file = lock_file or LOCK_FILE
        self._state_file = state_file or STATE_FILE
        self._lock_fd: int | None = None
        self._controller = gp.AutoPresetController(self._resolve_target, self._can_remember)
        self._was_enabled = False
        self._assoc_seen: tuple[str, tuple[bool, str | None]] | None = None
        self._state = read_state(self._state_file)
        self._seq = int((self._state.get("event") or {}).get("seq", 0) or 0)

    # ── decisions ───────────────────────────────────────────────────────────

    def _resolve_target(self, game) -> str | None:
        return gp.target_preset(game, self._list())

    @staticmethod
    def _can_remember(game) -> bool:
        # An explicit "Do not change" is the user's choice, not ours to overwrite.
        has_entry, preset = gp.get_association(game.key)
        return not (has_entry and preset is None)

    # ── the one process that acts ───────────────────────────────────────────

    def _owns_lock(self) -> bool:
        if self._lock_fd is not None:
            return True
        import fcntl
        try:
            self._lock_file.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self._lock_file, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError:
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        self._lock_fd = fd
        log.info("game preset: this process applies the automatic game presets")
        return True

    def close(self) -> None:
        if self._lock_fd is not None:
            os.close(self._lock_fd)
            self._lock_fd = None

    # ── state shown by the tray ─────────────────────────────────────────────

    def _write_state(self, game=None, event: dict | None = None) -> None:
        game_d = {"key": game.key, "title": game.title} if game is not None else None
        state = {"game": game_d, "event": self._state.get("event")}
        if event is not None:
            self._seq += 1
            state["event"] = {"seq": self._seq, **event}
        if state == self._state:
            return
        self._state = state
        tmp = self._state_file.with_name(self._state_file.name + ".tmp")
        try:
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self._state_file)
        except OSError as exc:
            log.debug("game preset: could not write state: %s", exc)

    # ── one tick ────────────────────────────────────────────────────────────

    def tick(self, now: float | None = None) -> None:
        if not gp.is_enabled():
            if self._was_enabled:
                self._was_enabled = False
                self._assoc_seen = None
                self._controller.reset()
                if self._lock_fd is not None:
                    self._write_state(None)
            return
        if not self._owns_lock():
            return
        self._was_enabled = True
        if self._eq_mode() != "sonar":
            return          # Custom EQ: no Sonar preset to apply

        game = self._detect()
        self._write_state(game)
        if game is not None:
            # The user changed this game's choice (tray menu): re-resolve now.
            assoc = (game.key, gp.get_association(game.key))
            if (self._assoc_seen is not None and self._assoc_seen[0] == game.key
                    and self._assoc_seen != assoc):
                self._controller.reassess()
            self._assoc_seen = assoc
        else:
            self._assoc_seen = None

        action = self._controller.tick(game, self._current(),
                                       time.monotonic() if now is None else now)
        if action is None:
            return
        if action.kind == "remember":
            gp.set_association(action.game.key, action.game.title, action.preset)
            self._assoc_seen = (action.game.key, (True, action.preset))
            self._write_state(game, {"kind": "remembered", "preset": action.preset,
                                     "game": action.game.title})
            return
        log.info("game preset: %s → %s", action.game.title if action.game else "?", action.preset)
        if self._apply(action.preset):
            self._write_state(game, {"kind": "applied", "preset": action.preset,
                                     "game": action.game.title if action.game else ""})
        else:
            self._controller.apply_failed(action.preset)

    # ── background loop ─────────────────────────────────────────────────────

    def run_forever(self, stop: threading.Event, interval: float = POLL_SECONDS) -> None:
        while not stop.is_set():
            try:
                self.tick()
            except Exception:  # noqa: BLE001 — a bad tick must not end the loop
                log.exception("game preset: tick failed")
            stop.wait(interval)
        self.close()


def start_thread(interval: float = POLL_SECONDS) -> tuple[threading.Thread, threading.Event]:
    """Run a runner in a daemon thread; set the returned event to stop it."""
    stop = threading.Event()
    runner = GamePresetRunner()
    t = threading.Thread(target=runner.run_forever, args=(stop, interval),
                         name="asm-game-preset", daemon=True)
    t.start()
    return t, stop
