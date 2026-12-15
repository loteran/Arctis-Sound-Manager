# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later
"""Automatic ducking: lower Game, Media and Aux while someone speaks on Chat.

Off by default (``GeneralSettings.ducking_enabled``); the depth is
``ducking_amount_db``. Runs in a daemon thread of asm-daemon, which is up in
every session (Steam Deck Game Mode included).

**Where the dip is applied.** On the channels' loopback output streams
(``Arctis_<Ch>_sink_out``): the stage after the user's channel slider, the same
streams ChatMix drives. They exist whatever the EQ mode, and nothing shows their
volume except as the ChatMix level. So the dip is a *factor on top of* ChatMix:

    stream volume = mix_to_volume(chatmix level) × factor

``pactl.apply_mix_to_streams`` multiplies by it when it writes the mix, and
``pactl.mix_stream_levels`` divides it out when it reads one back, so the dial,
the ChatMix bar and the OSD keep seeing the user's own mix while Game is ducked.
The factor lives in ``STATE_FILE``, in the config folder rather than the runtime
one on purpose: WirePlumber restores these streams' last volume after a reboot,
and a dip left by a crash must still be known — and undone — next time.

**How speech is detected.** While an unpaused stream plays into Chat, a
``pw-record`` of the Chat sink's monitor (8 kHz mono, ~16 KB/s) gives its peak
every 50 ms; above ``VOICE_DB`` counts as speech. Nothing is recorded while
nothing plays into Chat, so the meter never keeps the graph awake by itself.
"""
from __future__ import annotations

import json
import logging
import math
import os
import select
import shutil
import subprocess
import threading
import time
from array import array
from pathlib import Path
from typing import Callable

log = logging.getLogger(__name__)

STATE_FILE = Path.home() / ".config" / "arctis_manager" / ".ducking_state.json"
DUCKED_CHANNELS = ("game", "media", "aux")
CHAT_SINK = "Arctis_Chat"
METER_NODE = "asm-ducking-meter"

RATE = 8000
CHUNK_SECONDS = 0.05
CHUNK_BYTES = int(RATE * CHUNK_SECONDS) * 2          # s16 mono
VOICE_DB = -45.0       # Chat peak above this = someone is speaking
HOLD_SECONDS = 0.6     # stay down this long after the last word
ATTACK_SECONDS = 0.15  # time to go fully down
RELEASE_SECONDS = 0.8  # time to come fully back
IDLE_POLL = 1.0        # how often Chat is checked while nothing plays on it
CHAT_GONE_SECONDS = 5.0  # meter stops after Chat has been silent of streams this long
MIN_STEP_DB = 0.25     # smaller moves are not written

DEFAULT_AMOUNT_DB = 12
AMOUNT_RANGE = (3, 30)


# ── the shared factor ────────────────────────────────────────────────────────

def db_to_volume_factor(db: float) -> float:
    """Pulse volumes are cubic: a gain of *db* is this factor on a volume."""
    return (10 ** (db / 20)) ** (1 / 3)


def read_factor(path: Path | None = None) -> float:
    """Current dip factor on Game/Media/Aux streams (1.0 = not ducked)."""
    try:
        raw = json.loads((path or STATE_FILE).read_text())
        f = float(raw.get("factor", 1.0))
    except (OSError, ValueError, TypeError, AttributeError):
        return 1.0
    return f if 0.0 < f <= 1.0 else 1.0


def recently_moved(window: float = 1.5, path: Path | None = None) -> bool:
    """True while the dip is moving or just moved: the ChatMix OSD stays quiet."""
    try:
        raw = json.loads((path or STATE_FILE).read_text())
        return time.time() - float(raw.get("changed_at", 0)) < window
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def factor_for(channel: str, path: Path | None = None) -> float:
    return read_factor(path) if channel in DUCKED_CHANNELS else 1.0


def _write_factor(factor: float, path: Path | None = None) -> None:
    p = path or STATE_FILE
    tmp = p.with_name(p.name + ".tmp")
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps({"factor": round(factor, 6), "changed_at": time.time()}))
        os.replace(tmp, p)
    except OSError as exc:
        log.debug("ducking: could not write state: %s", exc)


# ── the dip itself ───────────────────────────────────────────────────────────

def peak_db(chunk: bytes) -> float:
    if len(chunk) < 2:
        return -120.0
    samples = array("h")
    samples.frombytes(chunk[: len(chunk) // 2 * 2])
    peak = max(max(samples), -min(samples))
    return 20 * math.log10(peak / 32768) if peak > 0 else -120.0


class Envelope:
    """Where the dip should be, in dB (0 = up, -amount = fully down)."""

    def __init__(self):
        self.db = 0.0
        self._last_voice = -1e9

    def step(self, voice: bool, now: float, amount_db: float, dt: float) -> float:
        if voice:
            self._last_voice = now
        target = -amount_db if now - self._last_voice < HOLD_SECONDS else 0.0
        if target < self.db:
            self.db = max(target, self.db - amount_db * dt / ATTACK_SECONDS)
        elif target > self.db:
            self.db = min(target, self.db + amount_db * dt / RELEASE_SECONDS)
        return self.db


def rescale_streams(pulse, old_factor: float, new_factor: float) -> None:
    """Move the ducked channels' streams from *old_factor* to *new_factor*,
    keeping whatever ChatMix level each one carries."""
    from arctis_sound_manager.pactl import MIX_STREAM_NAMES
    names = {MIX_STREAM_NAMES[ch] for ch in DUCKED_CHANNELS if ch in MIX_STREAM_NAMES}
    if old_factor <= 0:
        return
    for si in pulse.sink_input_list():
        if si.proplist.get("node.name", "") not in names:
            continue
        try:
            vol = min(1.0, si.volume.value_flat / old_factor) * new_factor
            pulse.volume_set_all_chans(si, max(0.0, min(1.0, vol)))
        except Exception as exc:  # noqa: BLE001 — stream gone mid-write
            log.debug("ducking: write failed: %r", exc)


def chat_is_playing(pulse) -> bool:
    """An unpaused app stream plays into the Chat channel."""
    try:
        chat = pulse.get_sink_by_name(CHAT_SINK)
    except Exception:  # noqa: BLE001 — no Chat sink right now
        return False
    for si in pulse.sink_input_list():
        if si.sink == chat.index and not si.corked:
            return True
    return False


class Meter:
    """``pw-record`` of the Chat sink's monitor, read in 50 ms chunks."""

    def __init__(self):
        self.proc: subprocess.Popen | None = None

    def start(self) -> bool:
        exe = shutil.which("pw-record")
        if exe is None:
            log.warning("ducking: pw-record not found, Chat cannot be measured")
            return False
        cmd = [exe, "--target", CHAT_SINK,
               "-P", f"{{ stream.capture.sink=true node.name={METER_NODE} "
                     "node.dont-reconnect=true media.role=Production }",
               "--rate", str(RATE), "--channels", "1", "--format", "s16",
               "--latency", "50ms", "--raw", "-"]
        try:
            self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError as exc:
            log.warning("ducking: could not start pw-record: %s", exc)
            return False
        return True

    def read(self, timeout: float) -> bytes | None:
        """One chunk; b"" when none came in time; None when the meter died."""
        if self.proc is None or self.proc.stdout is None or self.proc.poll() is not None:
            return None
        ready, _, _ = select.select([self.proc.stdout], [], [], timeout)
        if not ready:
            return b""
        data = os.read(self.proc.stdout.fileno(), CHUNK_BYTES)
        return data if data else None

    def stop(self) -> None:
        if self.proc is not None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=2)
            except Exception:  # noqa: BLE001
                try:
                    self.proc.kill()
                except Exception:  # noqa: BLE001
                    pass
            self.proc = None


class DuckingEngine:
    def __init__(self, settings: Callable[[], object], *, state_file: Path | None = None):
        self._settings = settings
        self._state_file = state_file
        self._factor = 1.0

    def _enabled_and_amount(self) -> tuple[bool, float]:
        gs = self._settings()
        enabled = bool(getattr(gs, "ducking_enabled", False))
        try:
            amount = float(getattr(gs, "ducking_amount_db", DEFAULT_AMOUNT_DB))
        except (TypeError, ValueError):
            amount = DEFAULT_AMOUNT_DB
        return enabled, max(AMOUNT_RANGE[0], min(AMOUNT_RANGE[1], amount))

    def _set(self, pulse, factor: float) -> None:
        if factor == self._factor:
            return
        # A volume factor is the cube root of a gain: 60·log10 gives its dB.
        moved_db = abs(60 * math.log10(max(factor, 1e-6) / max(self._factor, 1e-6)))
        if moved_db < MIN_STEP_DB and factor != 1.0:
            return
        # Factor first: a reader woken by the volume event must already see it.
        _write_factor(factor, self._state_file)
        rescale_streams(pulse, self._factor, factor)
        self._factor = factor

    def recover(self, pulse) -> None:
        """A dip left by a crash (or kept by WirePlumber over a reboot): undo it."""
        left = read_factor(self._state_file)
        self._factor = left
        if left < 1.0:
            log.info("ducking: undoing a dip left from last time (%.2f)", left)
            self._set(pulse, 1.0)

    def run(self, stop: threading.Event) -> None:
        import pulsectl
        meter = Meter()
        env = Envelope()
        chat_seen = 0.0
        pulse = None
        try:
            while not stop.is_set():
                try:
                    if pulse is None:
                        pulse = pulsectl.Pulse("asm-ducking")
                        self.recover(pulse)
                    enabled, amount = self._enabled_and_amount()
                    now = time.monotonic()
                    playing = enabled and chat_is_playing(pulse)
                    if playing:
                        chat_seen = now
                    if not enabled or now - chat_seen > CHAT_GONE_SECONDS:
                        if meter.proc is not None:
                            meter.stop()
                        env = Envelope()
                        self._set(pulse, 1.0)
                        stop.wait(IDLE_POLL)
                        continue
                    if meter.proc is None and not meter.start():
                        stop.wait(10)
                        continue
                    # Read for ~1 s, then look at Chat and the settings again.
                    until = time.monotonic() + IDLE_POLL
                    while time.monotonic() < until and not stop.is_set():
                        chunk = meter.read(0.2)
                        if chunk is None:      # pw-record ended: retry a bit later
                            meter.stop()
                            stop.wait(2)
                            break
                        t = time.monotonic()
                        voice = bool(chunk) and peak_db(chunk) > VOICE_DB
                        db = env.step(voice, t, amount, CHUNK_SECONDS)
                        self._set(pulse, db_to_volume_factor(db))
                except pulsectl.PulseError as exc:
                    log.debug("ducking: pulse connection lost: %r", exc)
                    meter.stop()
                    if pulse is not None:
                        try:
                            pulse.close()
                        except Exception:  # noqa: BLE001
                            pass
                    pulse = None
                    stop.wait(2)
                except Exception:  # noqa: BLE001 — never end the loop on a bad tick
                    log.exception("ducking: tick failed")
                    stop.wait(2)
        finally:
            meter.stop()
            if pulse is not None:
                try:
                    self._set(pulse, 1.0)
                except Exception:  # noqa: BLE001
                    pass
                pulse.close()


def start_thread(settings: Callable[[], object]) -> threading.Event:
    """Run the engine in a daemon thread; set the returned event to stop it
    (the dip is undone on the way out)."""
    stop = threading.Event()
    engine = DuckingEngine(settings)
    threading.Thread(target=engine.run, args=(stop,), name="asm-ducking", daemon=True).start()
    return stop
