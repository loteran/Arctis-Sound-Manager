"""PipeWire graph observer: one long-lived ``pw-dump --monitor`` client.

``pw-dump -m`` prints a sequence of top-level JSON arrays: the initial dump,
then one array per batch of changes. A removed object is ``{"id": N,
"info": null}``. Objects are attributed to the process that owns their client.
"""
from __future__ import annotations

import json
import subprocess
import threading
import time
from typing import Callable, Iterator

from .events import EventStore
from .normalise import normalise_name
from .target import Target

TRACKED_TYPES = ("Client", "Node", "Link", "Port", "Device")
# Metadata keys whose change means a stream moved or a default changed.
MOVE_KEYS = ("target.object", "target.node", "default.audio.sink", "default.audio.source",
             "default.configured.audio.sink", "default.configured.audio.source")
_RETARGET_PROPS = ("target.object", "node.target")


class PwDumpParser:
    """Incremental parser for the concatenated-arrays output of ``pw-dump -m``."""

    def __init__(self):
        self._buf = ""
        self._dec = json.JSONDecoder()
        self.batches = 0

    def feed(self, text: str) -> Iterator[list[dict]]:
        self._buf += text
        while True:
            self._buf = self._buf.lstrip()
            if not self._buf:
                return
            try:
                obj, end = self._dec.raw_decode(self._buf)
            except ValueError:
                return  # incomplete: wait for more data
            self._buf = self._buf[end:]
            self.batches += 1
            yield obj if isinstance(obj, list) else [obj]


def short_type(t: str) -> str:
    return t.rsplit(":", 1)[-1].split("/")[0]


class GraphTracker:
    """Keeps the object table and turns batches into add/remove/move events."""

    def __init__(self, store: EventStore, role_of_pid: Callable[[int | None], str | None]):
        self.store = store
        self.role_of_pid = role_of_pid
        self.objects: dict[int, dict] = {}     # id -> {"type", "props"}
        self.meta: dict[int, dict] = {}        # metadata id -> {(subject,key): value}
        self.ready = False                     # initial dump consumed

    # -- attribution -----------------------------------------------------------
    def client_role(self, client_id) -> tuple[str, str]:
        c = self.objects.get(client_id)
        if not c:
            return "unattributed", ""
        p = c["props"]
        pid = p.get("pipewire.sec.pid") or p.get("application.process.id")
        try:
            pid = int(pid) if pid is not None else None
        except (TypeError, ValueError):
            pid = None
        role = self.role_of_pid(pid) or "unattributed"
        return role, str(p.get("application.name", ""))

    def owner(self, obj_id: int) -> tuple[str, str]:
        o = self.objects.get(obj_id)
        if not o:
            return "unattributed", ""
        t, p = o["type"], o["props"]
        if t == "Client":
            return self.client_role(obj_id)
        if "client.id" in p:
            return self.client_role(p["client.id"])
        for key in ("node.id", "link.output.node", "link.input.node"):
            if key in p and p[key] in self.objects and p[key] != obj_id:
                return self.owner(p[key])
        if "device.id" in p and p["device.id"] in self.objects:
            return self.owner(p["device.id"])
        return "unattributed", ""

    @staticmethod
    def label(o: dict) -> str:
        t, p = o["type"], o["props"]
        if t == "Client":
            return str(p.get("application.name") or p.get("pipewire.access") or "client")
        if t == "Node":
            return str(p.get("node.name") or p.get("node.description") or "node")
        if t == "Port":
            return f"{p.get('port.alias') or p.get('port.name') or 'port'}"
        if t == "Link":
            return f"link {p.get('link.output.node')}->{p.get('link.input.node')}"
        return str(p.get("device.name") or p.get("device.description") or t)

    # -- batches ---------------------------------------------------------------
    def apply(self, batch: list[dict], ts: float | None = None) -> None:
        ts = ts if ts is not None else time.time()
        for obj in batch:
            oid = obj.get("id")
            if oid is None:
                continue
            if "info" in obj and obj["info"] is None and "type" not in obj:
                self._removed(oid, ts)
                continue
            typ = short_type(obj.get("type", ""))
            if typ == "Metadata":
                self._metadata(oid, obj, ts)
                continue
            if typ not in TRACKED_TYPES:
                continue
            info = obj.get("info") or {}
            props = dict(info.get("props") or {})
            if typ == "Port":
                props.setdefault("node.id", props.get("node.id"))
            new = oid not in self.objects
            before = self.objects.get(oid, {}).get("props", {})
            self.objects[oid] = {"type": typ, "props": props}
            if new and self.ready:
                role, app = self.owner(oid)
                lab = self.label(self.objects[oid])
                self.store.add("graph", role, f"added:{typ}", normalise_name(lab),
                               f"{typ} #{oid} {lab} (client {app})", ts)
            elif not new and self.ready and typ == "Node":
                for k in _RETARGET_PROPS:
                    if before.get(k) != props.get(k):
                        role, _ = self.owner(oid)
                        lab = self.label(self.objects[oid])
                        self.store.add("graph", role, "retarget:Node", normalise_name(lab),
                                       f"{lab}: {k} {before.get(k)!r} -> {props.get(k)!r}", ts)

    def _removed(self, oid: int, ts: float) -> None:
        o = self.objects.pop(oid, None)
        self.meta.pop(oid, None)
        if o is None or not self.ready:
            return
        self.objects[oid] = o            # attribute with the object still known
        role, app = self.owner(oid)
        lab = self.label(o)
        del self.objects[oid]
        self.store.add("graph", role, f"removed:{o['type']}", normalise_name(lab),
                       f"{o['type']} #{oid} {lab} (client {app})", ts)

    def _metadata(self, oid: int, obj: dict, ts: float) -> None:
        entries = obj.get("metadata")
        if entries is None:
            return
        cur = {(e.get("subject"), e.get("key")): e.get("value") for e in entries}
        prev = self.meta.get(oid)
        self.meta[oid] = cur
        if prev is None or not self.ready:
            return
        for k, v in cur.items():
            if k[1] in MOVE_KEYS and prev.get(k) != v:
                self.store.add("metadata", "unattributed", f"changed:{k[1]}", f"{k[1]}",
                               f"subject {k[0]}: {prev.get(k)!r} -> {v!r}", ts)

    def end_initial(self) -> None:
        self.ready = True


class GraphObserver:
    """Runs ``pw-dump --monitor`` and feeds the tracker."""

    def __init__(self, target: Target, store: EventStore,
                 role_of_pid: Callable[[int | None], str | None]):
        self.target = target
        self.tracker = GraphTracker(store, role_of_pid)
        self.parser = PwDumpParser()
        self.proc: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self.last_batch = 0.0

    def start(self) -> None:
        self.proc = subprocess.Popen(["pw-dump", "--monitor"], env=self.target.env,
                                     stdout=subprocess.PIPE, stdin=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, text=True, bufsize=1)
        self.target.ignore_pids.add(self.proc.pid)
        self._thread = threading.Thread(target=self._run, name="graph-observer", daemon=True)
        self._thread.start()
        deadline = time.time() + 10
        while not self.tracker.ready and time.time() < deadline:
            time.sleep(0.05)

    def _run(self) -> None:
        assert self.proc and self.proc.stdout
        first = True
        for chunk in iter(lambda: self.proc.stdout.readline(), ""):
            for batch in self.parser.feed(chunk):
                self.tracker.apply(batch)
                self.last_batch = time.time()
                if first:
                    first = False
                    self.tracker.end_initial()

    def stop(self) -> None:
        if self.proc:
            self.proc.terminate()
            try:
                self.proc.wait(2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
