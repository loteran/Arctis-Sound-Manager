"""D-Bus observer (info only): message rates per sender and member."""
from __future__ import annotations

import re
import subprocess
import threading
from collections import Counter

from .target import Target

_SENDER = re.compile(r"sender=(\S+)")
_MEMBER = re.compile(r"member=([^\s;]+)")
_IFACE = re.compile(r"interface=([^\s;]+)")
_HEAD = re.compile(r"^(signal|method call|method return|error)\s")


def parse_header(line: str) -> tuple[str, str] | None:
    """(sender, 'interface.member') of a dbus-monitor message header line."""
    if not _HEAD.match(line):
        return None
    s, m = _SENDER.search(line), _MEMBER.search(line)
    if not (s and m):
        return None
    i = _IFACE.search(line)
    return s.group(1), (f"{i.group(1)}." if i else "") + m.group(1)


class DbusObserver:
    def __init__(self, target: Target):
        self.target = target
        self.counts: Counter = Counter()
        self.proc: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self.available = False

    def start(self) -> None:
        try:
            self.proc = subprocess.Popen(["dbus-monitor", "--session"], env=self.target.env,
                                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                         stdin=subprocess.DEVNULL, text=True)
        except OSError:
            return
        self.available = True
        self.target.ignore_pids.add(self.proc.pid)
        self._thread = threading.Thread(target=self._run, daemon=True, name="dbus-observer")
        self._thread.start()

    def _run(self) -> None:
        assert self.proc and self.proc.stdout
        for line in self.proc.stdout:
            hit = parse_header(line)
            if hit:
                self.counts[hit] += 1

    def snapshot(self) -> Counter:
        return Counter(self.counts)

    def sender_pid(self, name: str) -> int | None:
        """Read-only lookup of the process behind a unique bus name."""
        try:
            out = subprocess.run(
                ["dbus-send", "--session", "--print-reply", "--dest=org.freedesktop.DBus",
                 "/org/freedesktop/DBus", "org.freedesktop.DBus.GetConnectionUnixProcessID",
                 f"string:{name}"], env=self.target.env, capture_output=True, text=True,
                timeout=3).stdout
            return int(out.split("uint32")[1].split()[0])
        except (OSError, subprocess.TimeoutExpired, IndexError, ValueError):
            return None

    def stop(self) -> None:
        if self.proc:
            self.proc.terminate()
