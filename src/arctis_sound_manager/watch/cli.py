# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later
"""asm-cli watch on|off|status|live."""
from __future__ import annotations

import json
import time

from . import store
from .monitor import setting_enabled


def set_enabled(on: bool) -> bool:
    """Flip the setting.  Through the daemon when it runs (it holds the
    settings in memory and would write its own copy back over a file edit),
    straight into the file otherwise.  Returns True when done."""
    if _set_via_daemon(on):
        return True
    try:
        from arctis_sound_manager.settings import GeneralSettings
        gs = GeneralSettings.read_from_file()
        gs.behaviour_watch = on
        gs.write_to_file()
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"asm-cli watch: could not write the setting: {exc!r}")
        return False


def _set_via_daemon(on: bool) -> bool:
    import asyncio

    from dbus_next.aio.message_bus import MessageBus
    from dbus_next.constants import MessageType
    from dbus_next.message import Message

    from arctis_sound_manager.constants import (DBUS_BUS_NAME,
                                                DBUS_SETTINGS_INTERFACE_NAME,
                                                DBUS_SETTINGS_OBJECT_PATH)

    async def _call() -> bool:
        bus = None
        try:
            bus = await asyncio.wait_for(MessageBus().connect(), timeout=2.0)
            reply = await asyncio.wait_for(bus.call(Message(
                destination=DBUS_BUS_NAME, path=DBUS_SETTINGS_OBJECT_PATH,
                interface=DBUS_SETTINGS_INTERFACE_NAME, member='SetSetting',
                signature='ss', body=['behaviour_watch', json.dumps(on)],
                message_type=MessageType.METHOD_CALL)), timeout=3.0)
            return bool(reply and reply.message_type != MessageType.ERROR and reply.body[0])
        except Exception:
            return False
        finally:
            if bus is not None:
                bus.disconnect()

    try:
        return asyncio.run(_call())
    except Exception:
        return False


def status_lines() -> list[str]:
    from . import report
    data = report.fetch_daemon()
    if data is None:
        on, findings = setting_enabled(), store.summary()
        head = f"behaviour watch: {'on' if on else 'off'} (daemon not answering; reading the files)"
    else:
        on, findings = bool(data.get("enabled")), data.get("findings") or {}
        head = f"behaviour watch: {'on' if on else 'off'}"
    lines = [head, f"findings are in {store.state_dir()}"]
    found = store.format_summary(findings)
    lines += found or (["nothing noted yet"] if on else ["turn it on with: asm-cli watch on"])
    return lines


def live(duration: float = 0.0, interval: float = 5.0, out=print, sleep=time.sleep) -> int:
    """Print findings as they appear, until Ctrl+C or *duration* seconds."""
    from .judge import describe
    seen: set[tuple] = set()
    for role in store.ROLES:        # what is already there is history
        for r in store.read(role):
            seen.add((role, r.get("t"), r.get("kind"), r.get("key"), r.get("type")))
    out("watching for new findings (Ctrl+C to stop)"
        + ("" if setting_enabled() else "; the watch is OFF: asm-cli watch on"))
    end = time.time() + duration if duration else None
    try:
        while end is None or time.time() < end:
            for role in store.ROLES:
                for r in store.read(role):
                    k = (role, r.get("t"), r.get("kind"), r.get("key"), r.get("type"))
                    if k in seen:
                        continue
                    seen.add(k)
                    if r.get("type") == "finding":
                        out(store.scrub(f"{role}: {describe(r)}"))
            sleep(interval)
    except KeyboardInterrupt:
        pass
    return 0


def run(action: str, duration: float = 0.0) -> int:
    if action in ("on", "off"):
        ok = set_enabled(action == "on")
        if ok:
            print(f"behaviour watch {action} (running processes pick it up within a minute)")
        return 0 if ok else 1
    if action == "status":
        print("\n".join(status_lines()))
        return 0
    return live(duration)
