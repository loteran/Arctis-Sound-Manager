"""File-churn observer: inotify when ``inotifywait`` exists, else an mtime scan."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time

from .events import EventStore
from .normalise import normalise_path
from .target import Target

_EVENTS = "close_write,create,delete,moved_to,moved_from"


def parse_inotify_line(line: str) -> tuple[str, str] | None:
    """``<epoch>|<EVENTS>|<path>`` -> (events, path)."""
    parts = line.rstrip("\n").split("|", 2)
    if len(parts) != 3:
        return None
    return parts[1], parts[2]


def snapshot(dirs: list[str], ignore: list[re.Pattern]) -> dict[str, tuple[int, int, int]]:
    """path -> (mtime_ns, size, inode) of every file below *dirs*."""
    snap: dict[str, tuple[int, int, int]] = {}
    for base in dirs:
        for root, subdirs, files in os.walk(base):
            for name in files:
                path = os.path.join(root, name)
                if any(p.search(path) for p in ignore):
                    continue
                try:
                    st = os.lstat(path)
                except OSError:
                    continue
                snap[path] = (st.st_mtime_ns, st.st_size, st.st_ino)
    return snap


def diff_snapshots(old: dict, new: dict) -> list[tuple[str, str]]:
    out = [(p, "created") for p in new if p not in old]
    out += [(p, "deleted") for p in old if p not in new]
    out += [(p, "rewritten") for p in new if p in old and new[p] != old[p]]
    return out


class FileObserver:
    def __init__(self, target: Target, store: EventStore, scan_interval: float = 0.5):
        self.target = target
        self.store = store
        self.scan_interval = scan_interval
        self.ignore = [re.compile(p) for p in target.ignore_paths]
        self.method = "none"
        self._proc: subprocess.Popen | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _emit(self, path: str, what: str) -> None:
        path = self.target.alias(path)
        self.store.add("file", "unattributed", what, normalise_path(path), path)

    def start(self) -> None:
        dirs = [d for d in self.target.watch_dirs if os.path.isdir(d)]
        if not dirs:
            return
        if shutil.which("inotifywait"):
            self.method = "inotify"
            self._proc = subprocess.Popen(
                ["inotifywait", "-m", "-r", "-q", "-e", _EVENTS, "--format",
                 "%T|%e|%w%f", "--timefmt", "%s", *dirs],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            self.target.ignore_pids.add(self._proc.pid)
            self._thread = threading.Thread(target=self._run_inotify, daemon=True,
                                            name="file-observer")
        else:
            self.method = "mtime-scan"
            self._snap = snapshot(dirs, self.ignore)
            self._dirs = dirs
            self._thread = threading.Thread(target=self._run_scan, daemon=True,
                                            name="file-observer")
        self._thread.start()
        time.sleep(0.3)   # let inotify establish its watches

    def _run_inotify(self) -> None:
        assert self._proc and self._proc.stdout
        for line in self._proc.stdout:
            parsed = parse_inotify_line(line)
            if not parsed:
                continue
            events, path = parsed
            if any(p.search(path) for p in self.ignore) or "ISDIR" in events:
                continue
            what = ("deleted" if "DELETE" in events or "MOVED_FROM" in events
                    else "created" if "CREATE" in events else "rewritten")
            self._emit(path, what)

    def _run_scan(self) -> None:
        while not self._stop.wait(self.scan_interval):
            new = snapshot(self._dirs, self.ignore)
            for path, what in diff_snapshots(self._snap, new):
                self._emit(path, what)
            self._snap = new

    def stop(self) -> None:
        self._stop.set()
        if self._proc:
            self._proc.terminate()
