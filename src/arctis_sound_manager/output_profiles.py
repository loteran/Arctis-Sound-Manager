# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later
"""A profile per output device, applied when that output becomes active.

Off by default. The user ties one of their profiles to an output (the headset,
the TV's HDMI, a pair of USB speakers…), and optionally a fallback profile for
outputs never seen before. When the active output changes and stays changed
for ``SETTLE_SECONDS``, its profile is applied — in asm-router, so it also
happens with the window closed and in Steam's Game Mode.

**The active output** is the physical device the Game channel reaches: while
the system's default output is one of ASM's channels, that is the device the
Game channel plays on (its own output choice, or the Arctis headset); when the
headset is off and the default is the TV or speakers, it is that device.

**An automatic apply is lighter than a click on the profile**: it leaves out
the per-channel output devices (re-routing while the output just changed could
send sound to a device that is gone, or bounce back and forth), the DAC/OLED
settings (nothing to do with where the sound goes), and the visible cards; the
volumes are applied unless the user turned that off. A profile picked by hand
stays until the next change of output.

The apply itself runs ``asm-cli profile <name> --auto`` in a child process, so
the router never loads the Sonar page's Qt.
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

from arctis_sound_manager.sonar_preset_files import CFG

log = logging.getLogger(__name__)

CONFIG_FILE = CFG / "output_profiles.json"
STATE_FILE = CFG / ".output_profile_state.json"
STEELSERIES_VENDOR_ID = "0x1038"
POLL_SECONDS = 2.0
SETTLE_SECONDS = 3.0
APPLY_TIMEOUT = 90.0


# ── settings ────────────────────────────────────────────────────────────────

def load_config(path: Path | None = None) -> dict:
    """``{"enabled", "include_volumes", "fallback", "outputs": {key: {"label", "profile"}}}``."""
    cfg = {"enabled": False, "include_volumes": True, "fallback": None, "outputs": {}}
    try:
        raw = json.loads((path or CONFIG_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return cfg
    if not isinstance(raw, dict):
        return cfg
    cfg["enabled"] = bool(raw.get("enabled", False))
    cfg["include_volumes"] = bool(raw.get("include_volumes", True))
    fb = raw.get("fallback")
    cfg["fallback"] = fb if isinstance(fb, str) and fb else None
    outs = raw.get("outputs")
    if isinstance(outs, dict):
        cfg["outputs"] = {k: v for k, v in outs.items()
                          if isinstance(v, dict) and isinstance(v.get("profile"), str)}
    return cfg


def save_config(cfg: dict, path: Path | None = None) -> None:
    p = path or CONFIG_FILE
    tmp = p.with_name(p.name + ".tmp")
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)
    except OSError as exc:
        log.warning("could not save %s: %s", p, exc)


def set_enabled(on: bool) -> None:
    cfg = load_config()
    cfg["enabled"] = bool(on)
    save_config(cfg)


def set_include_volumes(on: bool) -> None:
    cfg = load_config()
    cfg["include_volumes"] = bool(on)
    save_config(cfg)


def set_output_profile(key: str, label: str, profile: str | None) -> None:
    """Tie *profile* to output *key*; None unties it."""
    cfg = load_config()
    if profile:
        cfg["outputs"][key] = {"label": label, "profile": profile}
    else:
        cfg["outputs"].pop(key, None)
    save_config(cfg)


def set_fallback(profile: str | None) -> None:
    cfg = load_config()
    cfg["fallback"] = profile or None
    save_config(cfg)


def profile_for(key: str, cfg: dict) -> str | None:
    entry = cfg["outputs"].get(key)
    if entry is not None:
        return entry["profile"]
    return cfg["fallback"]


# ── which output is active ──────────────────────────────────────────────────

def _is_asm_node(name: str) -> bool:
    return name.startswith(("Arctis_", "effect_", "asm"))


def _channel_output(channel: str) -> str | None:
    try:
        data = json.loads((CFG / "channel_output_devices.json").read_text())
    except (OSError, ValueError):
        return None
    v = data.get(channel) if isinstance(data, dict) else None
    return v if isinstance(v, str) and v else None


def active_output(pulse) -> tuple[str, str] | None:
    """``(sink name, description)`` of the device the Game channel reaches."""
    try:
        default = pulse.server_info().default_sink_name or ""
        sinks = pulse.sink_list()
    except Exception:  # noqa: BLE001 — Pulse going away
        return None
    by_name = {s.name: s for s in sinks}

    def pick(name: str | None):
        s = by_name.get(name or "")
        return (s.name, s.description or s.name) if s is not None else None

    if default and not _is_asm_node(default):
        return pick(default)
    # The default is an ASM channel: follow the Game channel to its device.
    chosen = pick(_channel_output("game"))
    if chosen is not None:
        return chosen
    for s in sinks:
        if (not _is_asm_node(s.name)
                and s.proplist.get("device.vendor.id", "") == STEELSERIES_VENDOR_ID):
            return s.name, s.description or s.name
    return None


def current_output() -> tuple[str, str] | None:
    """One-shot version for the GUI and the CLI."""
    try:
        import pulsectl
        from arctis_sound_manager import shared_pulse
        with shared_pulse.connection() as pulse:
            return active_output(pulse)
    except Exception:  # noqa: BLE001
        return None


# ── state shared with the tray ──────────────────────────────────────────────

def read_state(path: Path | None = None) -> dict:
    try:
        raw = json.loads((path or STATE_FILE).read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_state(state: dict, path: Path | None = None) -> None:
    p = path or STATE_FILE
    tmp = p.with_name(p.name + ".tmp")
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)
    except OSError as exc:
        log.debug("output profile: could not write state: %s", exc)


def apply_with_cli(name: str) -> bool:
    cmd = [sys.executable, "-m", "arctis_sound_manager.scripts.cli", "profile", name, "--auto"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=APPLY_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.warning("output profile: could not apply %r: %s", name, exc)
        return False
    if r.returncode != 0:
        log.warning("output profile: applying %r failed: %s", name, (r.stderr or r.stdout).strip()[-300:])
        return False
    return True


# ── the runner ──────────────────────────────────────────────────────────────

class OutputProfileRunner:
    """Applies the profile of an output once that output has settled.

    Only a *change* of output acts. The last output handled is kept on disk,
    so a change that happened while ASM was not running is caught at start,
    and a plain restart applies nothing.
    """

    def __init__(self, *, output=None, apply=None, active_profile=None, profile_names=None,
                 config_file: Path | None = None, state_file: Path | None = None):
        self._output = output
        self._apply = apply or apply_with_cli
        self._active_profile = active_profile or _active_profile_name
        self._profile_names = profile_names or _profile_names
        self._config_file = config_file
        self._state_file = state_file
        self._state = read_state(state_file)
        self._candidate: tuple[str, str] | None = None
        self._since = 0.0

    def tick(self, pulse=None, now: float | None = None) -> None:
        cfg = load_config(self._config_file)
        if not cfg["enabled"]:
            self._candidate = None
            return
        now = time.monotonic() if now is None else now
        out = self._output() if self._output else active_output(pulse)
        if out is None:
            self._candidate = None
            return
        if self._candidate is None or out[0] != self._candidate[0]:
            self._candidate, self._since = out, now
            return
        if now - self._since < SETTLE_SECONDS:
            return
        key, label = out
        if key == self._state.get("last_output"):
            return
        target = profile_for(key, cfg)
        self._state["last_output"] = key
        self._state["last_label"] = label
        if (target and target in self._profile_names()
                and target != self._active_profile()):
            log.info("output profile: %s is now the output → profile %r", label, target)
            if self._apply(target):
                self._state["event"] = {"seq": int((self._state.get("event") or {}).get("seq", 0)) + 1,
                                        "profile": target, "output": label}
        _write_state(self._state, self._state_file)

    def run_forever(self, stop: threading.Event, interval: float = POLL_SECONDS) -> None:
        import pulsectl
        pulse = None
        while not stop.is_set():
            try:
                if load_config(self._config_file)["enabled"]:
                    if pulse is None:
                        pulse = pulsectl.Pulse("asm-output-profile")
                    self.tick(pulse)
                elif pulse is not None:
                    pulse.close()
                    pulse = None
            except Exception:  # noqa: BLE001 — never end the loop on a bad tick
                log.exception("output profile: tick failed")
                if pulse is not None:
                    try:
                        pulse.close()
                    except Exception:  # noqa: BLE001
                        pass
                    pulse = None
            stop.wait(interval)
        if pulse is not None:
            pulse.close()


def _active_profile_name() -> str | None:
    try:
        return (CFG / ".active_profile").read_text().strip() or None
    except OSError:
        return None


def _profile_names() -> list[str]:
    names = []
    for p in sorted((CFG / "profiles").glob("*.json")):
        try:
            n = json.loads(p.read_text()).get("name")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(n, str) and n:
            names.append(n)
    return names


def start_thread(interval: float = POLL_SECONDS) -> threading.Event:
    stop = threading.Event()
    runner = OutputProfileRunner()
    threading.Thread(target=runner.run_forever, args=(stop, interval),
                     name="asm-output-profile", daemon=True).start()
    return stop
