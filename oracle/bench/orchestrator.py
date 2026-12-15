"""Bench orchestrator: build the isolated stack, run ASM, observe it at rest.

Everything that starts, stops or restarts anything lives here and in
``units.py``; the observers (``oracle/observe``) are passive and receive a
:class:`Target` describing the bench.
"""
from __future__ import annotations

import argparse
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from ..observe.events import EventStore
from ..observe.dbus import DbusObserver
from ..observe.files import FileObserver
from ..observe.findings import (Finding, apply_baseline, build_report, load_baseline,
                                to_json, untracked)
from ..observe.graph import GraphObserver
from ..observe.logs import LogObserver, LogStore
from ..observe.proc import ProcTracker
from ..observe.resources import ResourceObserver
from ..observe.rules import judge_s1, judge_s2, judge_s3
from ..observe.target import LogSource, Target
from . import units
from .provision import Bench, provision
from .scenario import start_streams
from .services import ServiceObserver

STRUCTURAL = ("Node", "Link", "Port", "Device")


class BenchError(Exception):
    pass


def log(msg: str) -> None:
    print(f"[oracle {time.strftime('%H:%M:%S')}] {msg}", flush=True)


def wait_for(path: Path, what: str, timeout: float = 15.0) -> None:
    end = time.time() + timeout
    while time.time() < end:
        if path.exists():
            return
        time.sleep(0.1)
    raise BenchError(f"{what} did not come up ({path})")


def run_tool(argv: list[str], env: dict[str, str], timeout: float = 10.0) -> str:
    return subprocess.run(argv, env=env, capture_output=True, text=True,
                          timeout=timeout).stdout


def preflight(b: Bench, env: dict[str, str]) -> None:
    """The bench graph must hold the null sinks and nothing real."""
    sinks = run_tool(["pactl", "list", "short", "sinks"], env)
    for name in ("bench_headset", "bench_hdmi"):
        if name not in sinks:
            raise BenchError(f"null sink {name} missing:\n{sinks}")
    ports = run_tool(["pw-link", "-o"], env)
    if "bench_mic:capture_MONO" not in ports:
        raise BenchError("the null microphone has no ports (WirePlumber would stall):\n" + ports)
    devices = run_tool(["pw-cli", "ls", "Device"], env)
    if "id " in devices:
        raise BenchError("the bench graph contains real devices; refusing to go on:\n" + devices)


class Quiet:
    """Settle detector: quiet = no structural change, service call or new thing."""

    def __init__(self, store: EventStore):
        self.store = store
        self.index = 0
        self.seen: set[tuple] = set()
        self.last_activity = time.time()

    def update(self) -> float:
        with self.store._lock:
            fresh = self.store.events[self.index:]
            self.index = len(self.store.events)
        for e in fresh:
            structural = (e.cat == "graph" and e.kind.split(":")[-1] in STRUCTURAL) \
                or e.cat in ("service", "metadata")
            sig = (e.cat, e.role, e.kind, e.key)
            novel = sig not in self.seen
            self.seen.add(sig)
            if structural or (novel and e.cat in ("proc", "file")):
                self.last_activity = max(self.last_activity, e.ts)
        return self.last_activity


def start_stack(b: Bench) -> None:
    sdir = b.sdir
    units.start_unit("pipewire", sdir)
    wait_for(b.runtime / "pipewire-0", "pipewire")
    units.start_unit("wireplumber", sdir)
    units.start_unit("pipewire-pulse", sdir)
    wait_for(b.runtime / "pulse/native", "pipewire-pulse")
    time.sleep(1.5)
    units.start_unit("filter-chain", sdir)
    time.sleep(1.0)


def parse_args(argv: list[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="oracle/run.sh", description=__doc__)
    ap.add_argument("--duration", type=float, default=120.0, help="rest window, seconds")
    ap.add_argument("--scenario", choices=("idle", "streams"), default="idle")
    ap.add_argument("--gui", action="store_true", help="also run asm-gui --systray offscreen")
    ap.add_argument("--keep", action="store_true", help="keep the bench directory")
    ap.add_argument("--json", metavar="PATH", help="also write the findings as JSON")
    ap.add_argument("--quiet", type=float, default=15.0, help="seconds of quiet that end settling")
    ap.add_argument("--settle-max", type=float, default=120.0)
    ap.add_argument("--exec", dest="exec_cmd", default=None,
                    help="debug aid: run this shell command in the bench after settling")
    ap.add_argument("--known", default=None, help="baseline file (default oracle/known.yaml)")
    return ap.parse_args(argv)


def main(argv: list[str]) -> int:
    sys.setswitchinterval(0.0005)   # keep the 5 ms /proc poll responsive
    args = parse_args(argv)
    if os.environ.get("ORACLE_ISOLATED") != "1":
        print("oracle: refusing to run outside oracle/run.sh (no isolation)", file=sys.stderr)
        return 2
    repo = Path(os.environ["ORACLE_REPO"])
    root = Path(os.environ["ORACLE_ROOT"])   # bind-mounted by run.sh
    b = Bench(root, repo)
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    observers: list = []
    apps: list[subprocess.Popen] = []
    try:
        return _run(args, b, repo, observers, apps)
    except BenchError as exc:
        print(f"oracle: bench failed to start: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("oracle: interrupted", file=sys.stderr)
        return 2
    finally:
        teardown(b, observers, apps)


def _run(args, b: Bench, repo: Path, observers: list, apps: list) -> int:
    provision(b, args.gui)
    env = b.env()
    os.environ.update(env)
    log(f"bench home {b.home}")
    start_stack(b)
    preflight(b, env)

    store = EventStore()
    logs = LogStore()
    target = Target(
        env=env, watch_dirs=[str(b.home)], judge_unattributed=True,
        path_aliases={str(b.home): "$HOME", str(b.bin): "<bench>/bin", str(b.root): "<bench>"},
        log_sources=[LogSource(role, "file", str(b.logs / f"{unit}.log"))
                     for unit, role in units.UNIT_ROLES.items()])
    procs = ProcTracker(target, store)
    procs.start()
    graph = GraphObserver(target, store, procs.role_of)
    graph.start()
    files = FileObserver(target, store)
    files.start()
    resources = ResourceObserver(target, procs)
    resources.start()
    logobs = LogObserver(target, logs)
    logobs.start()
    dbus = DbusObserver(target)
    dbus.start()
    services = ServiceObserver(b.sdir / "events.jsonl", store)
    services.start()
    observers += [services, dbus, logobs, resources, files, graph, procs]
    if not graph.tracker.ready:
        raise BenchError("pw-dump --monitor produced no initial dump")

    log("starting ASM from the source tree")
    order = ["arctis-manager", "arctis-video-router", "arctis-stream-guard"]
    if args.gui:
        order.append("app-ArctisManager")
    for name in order:
        units.start_unit(name, b.sdir)
        time.sleep(1.0)
    if args.scenario == "streams":
        apps += start_streams(env, str(b.logs))
        target.ignore_pids.update(p.pid for p in apps)

    # --- settle -----------------------------------------------------------------
    quiet = Quiet(store)
    t0 = time.time()
    settled = False
    while time.time() - t0 < args.settle_max:
        time.sleep(1.0)
        if time.time() - quiet.update() >= args.quiet:
            settled = True
            break
    settle_s = time.time() - t0
    log(f"settled after {settle_s:.0f}s" if settled else
        f"NOT quiet after {settle_s:.0f}s (max reached): proceeding anyway")

    if args.exec_cmd:
        out = subprocess.run(args.exec_cmd, shell=True, env=env, capture_output=True,
                             text=True, timeout=60)
        print(out.stdout + out.stderr)

    # --- rest window -----------------------------------------------------------------
    alive_before = {u: units.pid_of(u, b.sdir) is not None for u in units.UNIT_ROLES
                    if u in units.load_table(b.sdir)}
    dbus_before = dbus.snapshot()
    start = time.time()
    log(f"rest window: {args.duration:.0f}s")
    while time.time() - start < args.duration:
        time.sleep(min(1.0, args.duration - (time.time() - start)))
    end = time.time()
    services.poll()
    alive_after = {u: units.pid_of(u, b.sdir) is not None for u in alive_before}
    try:   # process table at the end of the window, for post-mortems with --keep
        (b.logs / "ps-end.txt").write_text(
            run_tool(["ps", "-eo", "pid,ppid,etimes,args", "--width", "200"], env))
    except (OSError, subprocess.TimeoutExpired):
        pass

    # --- judge ---------------------------------------------------------------------------
    duration = end - start
    findings: list[Finding] = []
    findings += judge_s1(store.window(start, end), duration, target)
    findings += judge_s2(resources.window_series(start, end), duration)
    findings += judge_s3(logs.window(start, end), duration)
    known = Path(args.known) if args.known else repo / "oracle/known.yaml"
    apply_baseline(findings, load_baseline(known))

    info = build_info(dbus, dbus_before, procs, files, alive_before, alive_after, b)
    meta = {"scenario": args.scenario, "gui": args.gui, "rest window": f"{duration:.0f}s",
            "settled": f"after {settle_s:.0f}s" if settled
            else f"NO (still active after {settle_s:.0f}s, judged anyway)",
            "file observer": files.method}
    print()
    print(build_report(findings, meta, info), end="")
    if args.json:
        Path(args.json).write_text(to_json(findings, meta, info))
    return 1 if untracked(findings) else 0


def build_info(dbus, before, procs, files, alive_before, alive_after, b: Bench) -> dict:
    rows = []
    delta = dbus.snapshot()
    delta.subtract(before)
    pid_role: dict[str, str] = {}
    for (sender, member), n in sorted(delta.items(), key=lambda kv: -kv[1])[:12]:
        if n <= 0:
            continue
        if sender not in pid_role:
            pid = dbus.sender_pid(sender)
            pid_role[sender] = procs.role_of(pid) or (f"pid {pid}" if pid else "?")
        rows.append(f"{n:5d}  {pid_role[sender]:<12} {sender} {member}")
    status = [f"{u}: {'running' if alive_after.get(u) else 'NOT RUNNING'}"
              + ("" if alive_after.get(u) or units.exit_code(u) is None
                 else f" (exit code {units.exit_code(u)})")
              + f"{'' if alive_before.get(u) else ' (was already down at window start)'}"
              for u in alive_before]
    notes = [f"processes seen too late to read (not attributed): {procs.missed}"]
    notes += [f"PROC OBSERVER ERROR: {e.strip().splitlines()[-1]}" for e in procs.errors[:3]]
    return {"D-Bus message counts in the window (sender, member)": rows,
            "units at the end of the window": status, "observer notes": notes}


def teardown(b: Bench, observers: list, apps: list) -> None:
    for o in observers:
        try:
            o.stop()
        except Exception:  # noqa: BLE001 - teardown must go on
            pass
    for p in apps:
        try:
            p.terminate()
        except OSError:
            pass
    try:   # keep the shim event log next to the other logs (useful with --keep)
        shutil.copy(b.sdir / "events.jsonl", b.logs / "systemctl-calls.jsonl")
    except OSError:
        pass
    table = units.load_table(b.sdir)
    for name in ["app-ArctisManager", "arctis-stream-guard", "arctis-video-router",
                 "arctis-manager", "filter-chain", "pipewire-pulse", "wireplumber",
                 "pipewire"]:
        if name in table:
            units.stop_unit(name, b.sdir, timeout=3.0)
