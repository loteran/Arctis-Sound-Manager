"""Process observer: ASM processes and everything they spawn (read-only /proc).

Works on a full system /proc: a process counts only if it is an ASM process
(identified by command line) or a descendant of one. Pre-exec forks briefly
show the parent's command line, so a new child is re-read for a few ticks until
its command line settles.
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from .events import EventStore
from .normalise import normalise_argv
from .target import ASM_ROLES, Target

_SETTLE_TICKS = 6
# How long a new child may still turn out to be a role of its own.
_YOUNG_S = 2.0


def read_stat(pid: int) -> tuple[str, int] | None:
    """(comm, ppid) from /proc/<pid>/stat, or None if the process is gone."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
        head, _, tail = raw.rpartition(")")
        return head.split("(", 1)[1], int(tail.split()[1])
    except (OSError, ValueError, IndexError):
        return None


def read_cmdline(pid: int) -> list[str] | None:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return None
    return [a.decode(errors="replace") for a in raw.split(b"\0") if a]


def _start_age(pid: int) -> float | None:
    """Seconds since *pid* started, from /proc (None if gone or unreadable)."""
    try:
        tail = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()
        start_ticks = int(tail[19])                     # field 22, starttime
        uptime = float(Path("/proc/uptime").read_text().split()[0])
        return uptime - start_ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        return None


def ancestry(pid: int, depth: int = 8) -> list[tuple[int, str]]:
    """[(pid, comm), (ppid, comm), ...] while the chain can still be read."""
    out: list[tuple[int, str]] = []
    cur = pid
    for _ in range(depth):
        st = read_stat(cur)
        if st is None:
            break
        out.append((cur, st[0]))
        if st[1] <= 1:
            break
        cur = st[1]
    return out


def fresh_processes(max_age: float = 2.0, ignore: set[int] | None = None) -> list[dict]:
    """Processes started in the last *max_age* seconds, read right now.

    For connections that are gone before anyone can ask the bus for their pid:
    whoever opened one had just started (a short-lived tool), so the processes
    that are new at the moment the connection appears are the suspects.
    """
    out = []
    for pid in sorted(list_pids() - (ignore or set())):
        age = _start_age(pid)
        if age is None or age > max_age:
            continue
        st = read_stat(pid)
        if st is None:
            continue
        argv = read_cmdline(pid) or []
        out.append({"pid": pid, "comm": st[0], "ppid": st[1],
                    "argv0": os.path.basename(argv[0]) if argv else st[0],
                    "chain": ancestry(pid)})
    return out


def list_pids() -> set[int]:
    try:
        return {int(n) for n in os.listdir("/proc") if n.isdigit()}
    except OSError:
        return set()


class ProcTracker:
    """Tracks role processes and ASM-owned descendants; emits spawn/exit events."""

    def __init__(self, target: Target, store: EventStore):
        self.target = target
        self.store = store
        self.roles: dict[int, str] = {}                 # live role processes
        self.owner: dict[int, tuple[str, int]] = {}     # history: pid -> (role, root pid)
        self.missed = 0
        self.errors: list[str] = []
        self._seen: set[int] = set()
        self._pending: dict[int, dict] = {}
        self._young: dict[int, float] = {}              # pid -> relabel deadline
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    # -- queries -------------------------------------------------------------
    def role_of(self, pid: int | None) -> str | None:
        """Role owning *pid* (itself an ASM/infra process, or an ASM descendant)."""
        if pid is None:
            return None
        with self._lock:
            if pid in self.owner:
                return self.owner[pid][0]
            if pid in self.roles:
                return self.roles[pid]
        # Not seen yet (started between ticks): walk the live ancestry.
        cur = pid
        for _ in range(8):
            st = read_stat(cur)
            if st is None:
                return None
            cur = st[1]
            with self._lock:
                if cur in self.owner:
                    return self.owner[cur][0]
                if cur in self.roles:
                    return self.roles[cur]
        return None

    def pids_of(self, role: str) -> list[int]:
        with self._lock:
            return [p for p, r in self.roles.items() if r == role]

    # -- scanning ------------------------------------------------------------
    def scan(self, initial: bool = False) -> None:
        now = time.time()
        cur = list_pids()
        for pid in sorted(cur - self._seen):
            if pid in self.target.ignore_pids:
                continue
            self._on_new(pid, now, initial)
        for pid in list(self._young):
            self._relabel(pid, now)
        for pid in list(self._pending):
            self._refresh_pending(pid, now)
        for pid in self._seen - cur:
            if pid in self.roles:
                role = self.roles.pop(pid)
                if not initial:
                    self.store.add("proc", role, "role-exit", role, f"pid {pid} exited", now)
        self._seen = cur

    def _on_new(self, pid: int, now: float, initial: bool) -> None:
        st = read_stat(pid)
        argv = read_cmdline(pid)
        if st is None or argv is None:
            if not initial:
                self.missed += 1
            return
        comm, ppid = st
        empty = not argv          # mid-exec: the command line is not there yet
        if empty:
            argv = [f"({comm})"]
        with self._lock:
            parent = self.owner.get(ppid) or (
                (self.roles[ppid], ppid) if ppid in self.roles else None)
        role = self.target.classify(pid, argv)
        parent_argv = read_cmdline(ppid) if parent else None
        forked_copy = parent is not None and (empty or argv == parent_argv)
        if role is not None and not forked_copy:
            with self._lock:
                self.roles[pid] = role
                self.owner[pid] = (role, pid)
            if not initial:
                self.store.add("proc", role, "role-start", role,
                               f"pid {pid}: {' '.join(argv)[:160]}", now)
            return
        if parent is not None and parent[0] in ASM_ROLES:
            with self._lock:
                self.owner[pid] = (parent[0], parent[1])
            self._young[pid] = time.monotonic() + _YOUNG_S
            if initial and not forked_copy:
                return
            rec = {"role": parent[0], "ppid": ppid, "argv": argv, "ts": now,
                   "ticks": 0, "forked_copy": forked_copy, "initial": initial}
            if forked_copy:
                self._pending[pid] = rec
            else:
                self._emit_spawn(pid, rec)

    def _relabel(self, pid: int, now: float) -> None:
        """Give a young child its own role once its exec shows it has one.

        The daemon starts the stream guard through systemctl. Seen between fork
        and exec (the parent's command line, then an empty one), the guard was
        kept as the daemon's child and all it runs was blamed on the daemon.
        """
        argv = read_cmdline(pid)
        if argv is None or time.monotonic() > self._young[pid]:
            del self._young[pid]
            return
        role = self.target.classify(pid, argv)
        if role is None or role == self.owner[pid][0]:
            return
        del self._young[pid]
        self._pending.pop(pid, None)
        with self._lock:
            self.roles[pid] = role
            self.owner[pid] = (role, pid)
        self.store.add("proc", role, "role-start", role,
                       f"pid {pid}: {' '.join(argv)[:160]}", now)

    def _refresh_pending(self, pid: int, now: float) -> None:
        rec = self._pending[pid]
        rec["ticks"] += 1
        argv = read_cmdline(pid)
        if argv and argv != rec["argv"]:      # empty: mid-exec, not settled yet
            rec["argv"] = argv
            rec["forked_copy"] = False
        if argv is None or not rec["forked_copy"] or rec["ticks"] >= _SETTLE_TICKS:
            del self._pending[pid]
            if not rec["initial"]:
                self._emit_spawn(pid, rec)

    def _emit_spawn(self, pid: int, rec: dict) -> None:
        argv = [self.target.alias(a) for a in rec["argv"]]
        if argv and os.path.basename(argv[0]) == "env" and len(argv) > 1:
            argv = argv[1:]            # `env python3 script`: the script is what runs
        self.store.add("proc", rec["role"], "spawn", normalise_argv(argv),
                       f"pid {pid} ppid {rec['ppid']}: {' '.join(argv)[:200]}", rec["ts"])

    # -- thread --------------------------------------------------------------
    def start(self) -> None:
        self.scan(initial=True)
        self._thread = threading.Thread(target=self._run, name="proc-observer", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.scan()
            except Exception:  # noqa: BLE001 - an observer must never die silently
                import traceback
                self.errors.append(traceback.format_exc())
            time.sleep(self.target.proc_interval)

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(2)
