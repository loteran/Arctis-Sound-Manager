"""D-Bus observer: message counts (INFO) and session-bus connection churn (S1).

An in-process monitor (dbus_next, ``Monitoring.BecomeMonitor``) sees every
message. ``NameOwnerChanged`` for a unique name (``:1.N``) tells when a process
opens or closes a bus connection; the process behind it is looked up *at that
moment* from a second, persistent connection (short-lived connections are gone
by the end of the window). A connection gone before that lookup answers is
attributed through what could still be read: the ancestry of its pid when the
bus gave one, else the processes that had just started when it appeared
(``proc.fresh_processes``). Only when none of these leads to a role is it
"unattributed", described by its first call and the suspects seen.
"""
from __future__ import annotations

import asyncio
import re
import threading
import time
from collections import Counter
from typing import Callable

from .events import EventStore
from .proc import ancestry, fresh_processes
from .target import Target

_BUS = "org.freedesktop.DBus"
_FINALISE_DELAY = 0.3       # seconds a new connection gets to send its first call
_UNIQUE = re.compile(r":\d+\.\d+")


def parse_header(line: str) -> tuple[str, str] | None:
    """(sender, 'interface.member') of a dbus-monitor message header line.

    Kept for the text format (tests, ``dbus-monitor`` output pasted in a bug)."""
    m = re.match(r"^(signal|method call|method return|error)\s", line)
    s, mem = re.search(r"sender=(\S+)", line), re.search(r"member=([^\s;]+)", line)
    if not (m and s and mem):
        return None
    i = re.search(r"interface=([^\s;]+)", line)
    return s.group(1), (f"{i.group(1)}." if i else "") + mem.group(1)


def parse_owner_change(body) -> tuple[str, str] | None:
    """('open'|'close', unique name) from a NameOwnerChanged body, else None."""
    try:
        name, old, new = body
    except (TypeError, ValueError):
        return None
    if not isinstance(name, str) or not _UNIQUE.fullmatch(name):
        return None
    if not old and new:
        return "open", name
    if old and not new:
        return "close", name
    return None


def call_signature(dest: str | None, member: str | None, body=None) -> str:
    """Stable identity of a method call (unique destination names collapsed)."""
    dest = _UNIQUE.sub("<unique>", dest or "?")
    sig = f"{dest} {member or '?'}"
    if member == "RequestName" and body:
        sig += f" {body[0]}"
    return sig


class ConnectionTracker:
    """Synchronous core: turns opens/closes into Events, ignoring the bench's own."""

    def __init__(self, store: EventStore, role_of_pid: Callable[[int | None], str | None],
                 ignore_pids: Callable[[], set[int]] = lambda: set()):
        self.store = store
        self.role_of_pid = role_of_pid
        self.ignore_pids = ignore_pids
        self.ignore_names: set[str] = set()
        self._conns: dict[str, dict] = {}

    def own(self, name: str) -> None:
        self.ignore_names.add(name)

    def opened(self, name: str, ts: float) -> None:
        if name not in self.ignore_names:
            self._conns[name] = {"ts": ts, "pid": None, "first": None, "done": False,
                                 "role": "unattributed", "key": "", "detail": "",
                                 "chain": [], "suspects": []}

    def set_pid(self, name: str, pid: int | None) -> None:
        if name in self._conns:
            self._conns[name]["pid"] = pid
            if pid is not None:
                # Read now: the process may be gone by finalise().
                self._conns[name]["chain"] = ancestry(pid)

    def set_suspects(self, name: str, suspects: list[dict]) -> None:
        if name in self._conns:
            self._conns[name]["suspects"] = suspects

    def _role_from_trail(self, c: dict) -> tuple[str | None, str]:
        """Role through the recorded ancestry, else through the suspects."""
        for pid, _comm in c["chain"][1:]:
            role = self.role_of_pid(pid)
            if role:
                return role, "via parent " + " < ".join(f"{cm}[{p}]" for p, cm in c["chain"])
        roles = {}
        for sp in c["suspects"]:
            for pid, _comm in [(sp["pid"], sp["comm"])] + sp["chain"][1:]:
                role = self.role_of_pid(pid)
                if role:
                    roles.setdefault(role, sp)
                    break
        if len(roles) == 1:
            role, sp = next(iter(roles.items()))
            return role, ("by start time: " + sp["argv0"] + " < "
                          + " < ".join(cm for _p, cm in sp["chain"][1:]))
        return None, ""

    def call(self, name: str, dest: str | None, member: str | None, body=None) -> None:
        c = self._conns.get(name)
        if c and c["first"] is None and member != "Hello":
            c["first"] = call_signature(dest, member, body)

    def finalise(self, name: str) -> None:
        """Emit the 'opened' event once the first call had a chance to arrive."""
        c = self._conns.get(name)
        if not c or c["done"]:
            return
        c["done"] = True
        pid = c["pid"]
        if pid is not None and (pid in self.ignore_pids() or pid == _own_pid()):
            del self._conns[name]
            return
        role = self.role_of_pid(pid) if pid is not None else None
        how = ""
        if role is None:
            role, how = self._role_from_trail(c)
        first = c["first"]
        c["key"] = first or "(no call seen)"
        if role is None:
            role = "unattributed"
            suspects = ", ".join(
                f"{sp['argv0']} (parent {sp['chain'][1][1] if len(sp['chain']) > 1 else '?'})"
                for sp in c["suspects"][:4])
            c["detail"] = (f"pid {pid}, " if pid is not None else "process gone, ") \
                + f"first call: {first or 'none seen'}" \
                + (f"; just started: {suspects}" if suspects else "; no process started just before")
        else:
            c["detail"] = f"{name} pid {pid}, first call: {first or 'none seen'}" \
                + (f", {how}" if how else "")
        c["role"] = role
        self.store.add("dbus", role, "connection opened", c["key"], c["detail"], ts=c["ts"])

    def closed(self, name: str, ts: float) -> None:
        if name not in self._conns:
            return
        self.finalise(name)          # a connection gone before its delay elapsed
        c = self._conns.pop(name, None)
        if c:
            self.store.add("dbus", c["role"], "connection closed", c["key"], c["detail"], ts=ts)

    def flush(self) -> None:
        for name in list(self._conns):
            self.finalise(name)


def _own_pid() -> int:
    import os
    return os.getpid()


class DbusObserver:
    def __init__(self, target: Target, store: EventStore | None = None,
                 role_of_pid: Callable[[int | None], str | None] | None = None):
        self.target = target
        self.counts: Counter = Counter()
        self.tracker = ConnectionTracker(store, role_of_pid or (lambda p: None),
                                         lambda: self.target.ignore_pids) if store else None
        self.available = False
        self.error = ""
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._stop: asyncio.Event | None = None
        self._query = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True, name="dbus-observer")
        self._thread.start()
        self._ready.wait(10)

    def _run(self) -> None:
        try:
            asyncio.run(self._main())
        except Exception as e:  # noqa: BLE001 - the observer is best effort
            self.error = f"{type(e).__name__}: {e}"
        finally:
            self._ready.set()

    async def _main(self) -> None:
        from dbus_next import Message, MessageType
        from dbus_next.aio import MessageBus
        addr = self.target.env.get("DBUS_SESSION_BUS_ADDRESS")
        self._loop = asyncio.get_running_loop()
        self._stop = asyncio.Event()
        query = await MessageBus(bus_address=addr).connect()
        mon = await MessageBus(bus_address=addr).connect()
        self._query = query
        if self.tracker:
            self.tracker.own(query.unique_name)
            self.tracker.own(mon.unique_name)
        tasks: set[asyncio.Task] = set()

        async def lookup(name: str) -> None:
            pid = None
            try:
                r = await asyncio.wait_for(query.call(Message(
                    destination=_BUS, path="/org/freedesktop/DBus", interface=_BUS,
                    member="GetConnectionUnixProcessID", signature="s", body=[name])), 1.0)
                if r.message_type == MessageType.METHOD_RETURN:
                    pid = r.body[0]
            except Exception:  # noqa: BLE001 - connection already gone
                pass
            self.tracker.set_pid(name, pid)
            await asyncio.sleep(_FINALISE_DELAY)
            self.tracker.finalise(name)

        def on_message(msg) -> bool:
            sender = msg.sender or ""
            if msg.message_type == MessageType.METHOD_CALL:
                self.counts[(sender, f"{msg.interface}.{msg.member}" if msg.interface
                             else msg.member)] += 1
                if self.tracker and sender:
                    self.tracker.call(sender, msg.destination, msg.member, msg.body)
            elif msg.message_type == MessageType.SIGNAL:
                self.counts[(sender, f"{msg.interface}.{msg.member}")] += 1
                if self.tracker and msg.member == "NameOwnerChanged" and sender == _BUS:
                    hit = parse_owner_change(msg.body)
                    if hit and hit[0] == "open":
                        self.tracker.opened(hit[1], time.time())
                        # Before any await: a short-lived client can be gone
                        # by the time the pid lookup is answered.
                        try:
                            self.tracker.set_suspects(hit[1], fresh_processes(
                                ignore=set(self.target.ignore_pids)))
                        except Exception:  # noqa: BLE001 - best effort
                            pass
                        t = asyncio.ensure_future(lookup(hit[1]))
                        tasks.add(t)
                        t.add_done_callback(tasks.discard)
                    elif hit:
                        self.tracker.closed(hit[1], time.time())
            return True     # never answer: a monitor must not send anything

        mon.add_message_handler(on_message)
        r = await mon.call(Message(destination=_BUS, path="/org/freedesktop/DBus",
                                   interface="org.freedesktop.DBus.Monitoring",
                                   member="BecomeMonitor", signature="asu", body=[[], 0]))
        if r.message_type != MessageType.METHOD_RETURN:
            self.error = f"BecomeMonitor refused: {r.body}"
            return
        self.available = True
        self._ready.set()
        await self._stop.wait()
        mon.disconnect()
        query.disconnect()

    def snapshot(self) -> Counter:
        return Counter(self.counts)

    def drain(self) -> None:
        """Emit connections still waiting for their first call (end of window)."""
        time.sleep(_FINALISE_DELAY + 0.2)
        if self.tracker:
            self.tracker.flush()

    def sender_pid(self, name: str) -> int | None:
        """Read-only lookup of the process behind a unique bus name."""
        if not (self._loop and self._query):
            return None
        from dbus_next import Message, MessageType

        async def go():
            r = await self._query.call(Message(
                destination=_BUS, path="/org/freedesktop/DBus", interface=_BUS,
                member="GetConnectionUnixProcessID", signature="s", body=[name]))
            return r.body[0] if r.message_type == MessageType.METHOD_RETURN else None
        try:
            return asyncio.run_coroutine_threadsafe(go(), self._loop).result(2)
        except Exception:  # noqa: BLE001
            return None

    def stop(self) -> None:
        if self._loop and self._stop:
            self._loop.call_soon_threadsafe(self._stop.set)
