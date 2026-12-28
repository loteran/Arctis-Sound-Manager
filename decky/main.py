# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later
"""Arctis Sound Manager for Decky — backend.

A remote control: every action runs the ``asm-cli`` of the ASM already
installed on the machine (status, volume, preset, route, repair). Nothing
about audio lives here, so the plugin never drifts from what ASM does.

Runs as the Deck's user (no "root" flag): ASM's daemon and PipeWire live on
that user's session bus, which a root process could not reach without
impersonating the user anyway.
"""
import asyncio
import json
import os
import shutil

import decky

_TIMEOUT = 20.0      # a preset that restarts the filter-chain takes ~2 s
_REPAIR_TIMEOUT = 60.0
_LOG_LINES = 20      # stderr lines kept per failed call in the plugin log
_last_logged: dict[str, tuple[int, str]] = {}


def _env() -> dict:
    """The user's environment, minus what Decky's bundled Python adds.

    Decky is a PyInstaller bundle: its LD_LIBRARY_PATH points at its own
    libraries, which would be loaded by the system Python behind asm-cli and
    break it. PyInstaller keeps the original value in *_ORIG.
    """
    env = dict(os.environ)
    for var in ("LD_LIBRARY_PATH", "LD_PRELOAD", "PYTHONHOME", "PYTHONPATH"):
        orig = env.pop(var + "_ORIG", None)
        env.pop(var, None)
        if orig:
            env[var] = orig
    home = decky.DECKY_USER_HOME
    run = f"/run/user/{os.getuid()}"
    env["HOME"] = home
    env.setdefault("XDG_RUNTIME_DIR", run)
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={run}/bus")
    env["PATH"] = ":".join(p for p in (
        f"{home}/.local/bin", "/usr/local/bin", "/usr/bin", "/bin", env.get("PATH", "")) if p)
    return env


def _asm_cli(env: dict) -> str | None:
    return shutil.which("asm-cli", path=env["PATH"])


# Distrobox installs (SteamOS) export asm-cli as a wrapper that starts the
# container when it is stopped, which it is after every reboot. Each such
# start waits for the container's setup on ONE fifo per container name,
# deleted and recreated by every waiter: the three calls get_state() makes at
# once stole each other's fifo and failed or hung until the timeout, so the
# panel came up empty the first time it was opened (#467, distrobox #2271,
# fixed in distrobox 2.0). Until one call has gone through, calls run one at a time.
_cli_ready = False
_start_lock: tuple[asyncio.AbstractEventLoop, asyncio.Lock] | None = None
_START_FAILED = ("Container Setup Failure", "could not start entrypoint", "mkfifo:",
                 "failed to start container")
# distrobox 2.0 turns every exit code into 1 and adds this as the last line of
# stderr, where the panel looks for asm-cli's own message.
_DISTROBOX_NOISE = "failed to execute enter command:"


def _lock() -> asyncio.Lock:
    global _start_lock
    loop = asyncio.get_running_loop()
    if _start_lock is None or _start_lock[0] is not loop:
        _start_lock = (loop, asyncio.Lock())
    return _start_lock[1]


async def _run(*args: str, timeout: float = _TIMEOUT) -> tuple[int, str, str]:
    global _cli_ready
    if _cli_ready:
        return await _run_once(*args, timeout=timeout)
    async with _lock():
        if _cli_ready:
            return await _run_once(*args, timeout=timeout)
        code, out, err = result = await _run_once(*args, timeout=timeout)
        _cli_ready = code not in (124, 127) and not any(m in err for m in _START_FAILED)
        return result


async def _run_once(*args: str, timeout: float = _TIMEOUT) -> tuple[int, str, str]:
    env = _env()
    exe = _asm_cli(env)
    if exe is None:
        return _logged(args, 127, "", "asm-cli not found: is Arctis Sound Manager installed?")
    proc = await asyncio.create_subprocess_exec(
        exe, *args, env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return _logged(args, 124, "", f"asm-cli {args[0]} timed out")
    code, text = proc.returncode, err.decode(errors="replace")
    result = _logged(args, code, out.decode(errors="replace"), text)
    own = "\n".join(l for l in text.splitlines() if _DISTROBOX_NOISE not in l)
    return result[0], result[1], own if own.strip() else text


def _logged(args: tuple, code: int, out: str, err: str) -> tuple[int, str, str]:
    """Copy asm-cli's stderr into the plugin log: the panel only shows its last
    line, and an empty panel otherwise leaves nothing to report (#467)."""
    tail = "\n".join(err.strip().splitlines()[-_LOG_LINES:])
    # The panel polls status/preset/route while open: log a failure once, not
    # on every refresh, and again only when it changes.
    key = args[0] if args else ""
    if (code, tail) != _last_logged.get(key, (0, "")):
        _last_logged[key] = (code, tail)
        if code or tail:
            decky.logger.warning("asm-cli %s -> exit %s%s", " ".join(args), code,
                                 f"\n{tail}" if tail else "")
    return code, out, err


def _result(code: int, err: str) -> dict:
    return {"ok": code == 0, "error": err.strip().splitlines()[-1] if code and err.strip() else ""}


async def _json(*args: str):
    code, out, err = await _run(*args)
    try:
        if not out.strip():
            # No answer at all: say why, whatever the code (distrobox 2.0
            # reports every failure as 1).
            return None, err.strip() if code else ""
        return json.loads(out), ("" if code in (0, 1) else err.strip())
    except ValueError:
        return None, err.strip() or "unreadable answer from asm-cli"


class Plugin:
    async def get_state(self) -> dict:
        """Everything the panel shows, in one call."""
        if _asm_cli(_env()) is None:
            return {"installed": False}
        (status, e1), (presets, e2), (streams, e3) = await asyncio.gather(
            _json("status", "--json"), _json("preset", "--json"), _json("route", "--json"))
        return {"installed": True, "status": status, "presets": presets,
                "streams": streams or [], "error": e1 or e2 or e3}

    async def set_volume(self, channel: str, value: int) -> dict:
        code, _, err = await _run("volume", channel, str(int(value)))
        return _result(code, err)

    async def set_mute(self, channel: str, muted: bool) -> dict:
        code, _, err = await _run("volume", channel, "mute" if muted else "unmute")
        return _result(code, err)

    async def apply_preset(self, channel: str, name: str) -> dict:
        code, _, err = await _run("preset", channel, name)
        return _result(code, err)

    async def route(self, app: str, channel: str) -> dict:
        code, _, err = await _run("route", app, channel)
        return _result(code, err)

    async def repair(self) -> dict:
        code, out, err = await _run("repair", timeout=_REPAIR_TIMEOUT)
        if code == 1:   # asm-cli prints the daemon's answer, with its error, as JSON
            try:
                err = json.loads(out).get("error") or err
            except ValueError:
                pass
        return _result(code, err)

    async def _main(self):
        decky.logger.info("ASM plugin loaded; asm-cli: %s", _asm_cli(_env()))

    async def _unload(self):
        pass
