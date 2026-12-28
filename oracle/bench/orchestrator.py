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
from . import report_seed, units, versions
from ..explore import plan as planmod
from ..explore.runner import Explorer
from .provision import Bench, provision
from .scenario import start_streams
from .services import ServiceObserver

STRUCTURAL = ("Node", "Link", "Port", "Device")
ASM_UNITS = ("arctis-manager", "arctis-video-router", "arctis-stream-guard", "app-ArctisManager")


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


STEAMOS_NOTES: dict = {}


def asm_view() -> dict:
    """What ASM's own detection says about this bench (same code, same /proc,
    same PATH as its daemons): the init system and the WirePlumber version."""
    out = {}
    try:
        from arctis_sound_manager.init_system import detect_init
        out["ASM detect_init()"] = detect_init()
    except Exception as exc:  # noqa: BLE001
        out["ASM detect_init()"] = f"error: {exc!r}"
    try:
        from arctis_sound_manager.pw_utils import wireplumber_version
        v = wireplumber_version()
        out["ASM reads WirePlumber"] = ".".join(map(str, v)) if v else "unknown"
    except Exception as exc:  # noqa: BLE001
        out["ASM reads WirePlumber"] = f"error: {exc!r}"
    return out


def check_versions(args, running: dict) -> None:
    """Refuse to go on if the requested version is not what runs."""
    for want, key in ((args.pipewire, "pipewire server"), (args.wireplumber, "wireplumber binary")):
        if want and running.get(key) != want:
            raise BenchError(f"asked for {want} but the bench runs {running.get(key)!r} ({key})")


def steamos_churn(env: dict, b: Bench, cycles: int = 6) -> None:
    """Make the hidden ALSA stand-in come and go, as device churn does on a
    SteamOS box (suspend, headset replug, profile switch): WirePlumber <= 0.5.17
    keeps every id it ever hid."""
    node = versions.STEAMOS_HIDDEN_NODE
    spec = ("{ factory.name=support.null-audio-sink node.name=%s media.class=Audio/Sink "
            "audio.position=[FL FR] object.linger=true }" % node)
    done = 0
    for _ in range(cycles):
        dump = run_tool(["pw-dump"], env)
        import json as _json
        ids = [o["id"] for o in _json.loads(dump or "[]")
               if o.get("info", {}).get("props", {}).get("node.name") == node
               and o.get("type", "").endswith("Interface:Node")]
        for i in ids:
            run_tool(["pw-cli", "destroy", str(i)], env)
        time.sleep(1.0)
        run_tool(["pw-cli", "create-node", "adapter", spec], env)
        time.sleep(1.0)
        done += 1
    STEAMOS_NOTES["churn"] = f"{done} destroy/create cycles of {node} after ASM started"
    log(STEAMOS_NOTES["churn"])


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
    ap.add_argument("--explore", type=int, default=0, metavar="N",
                    help="after the rest window, run N random user-like actions and judge G1/G6")
    ap.add_argument("--seed", type=int, default=None, help="explorer seed (default: random, printed)")
    ap.add_argument("--replay", default=None, metavar="JSON",
                    help="rerun the action list of a previous run (its --json file)")
    ap.add_argument("--action-settle", type=float, default=4.0, metavar="S",
                    help="seconds without graph change that end an action's settling (default 4)")
    ap.add_argument("--action-settle-max", type=float, default=30.0, metavar="S",
                    help="longest wait for one action to settle (default 30)")
    ap.add_argument("--wireplumber", default=None, metavar="X.Y.Z",
                    help="run WirePlumber X.Y.Z from oracle/builds (built on demand by run.sh)")
    ap.add_argument("--pipewire", default=None, metavar="X.Y.Z",
                    help="run PipeWire X.Y.Z from oracle/builds (built on demand by run.sh)")
    ap.add_argument("--init", choices=("systemd", "dinit", "openrc"), default="systemd",
                    help="which init system the bench impersonates (default systemd)")
    ap.add_argument("--steamos-dsp", action="store_true",
                    help="SteamOS-like WirePlumber hide-parent rule on a stand-in ALSA node (#325)")
    ap.add_argument("--from-report", default=None, metavar="FILE",
                    help="seed the bench HOME with the settings, filter-chain fragments and "
                         "saved routing found in an ASM bug report (markdown)")
    ap.add_argument("--from-dir", default=None, metavar="DIR",
                    help="seed the bench HOME with a directory laid out like a HOME "
                         "(.config/arctis_manager/..., .config/pipewire/...)")
    ap.add_argument("--self-test", action="store_true",
                    help="inject a fault (stop ASM, unlink Game) and expect G1 and G6 to fire")
    return ap.parse_args(argv)


def main(argv: list[str]) -> int:
    sys.setswitchinterval(0.0005)   # keep the 5 ms /proc poll responsive
    args = parse_args(argv)
    if os.environ.get("ORACLE_ISOLATED") != "1":
        print("oracle: refusing to run outside oracle/run.sh (no isolation)", file=sys.stderr)
        return 2
    repo = Path(os.environ["ORACLE_REPO"])
    root = Path(os.environ["ORACLE_ROOT"])   # bind-mounted by run.sh
    b = Bench(root, repo, init=args.init, steamos=args.steamos_dsp)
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
    seed = None
    if args.from_report and args.from_dir:
        raise BenchError("--from-report and --from-dir are exclusive")
    if args.from_report:
        text = Path(args.from_report).read_text(errors="replace")
        seed = report_seed.parse_report(text, f"report:{os.environ.get('ORACLE_SEED_NAME') or Path(args.from_report).name}")
    elif args.from_dir:
        seed = report_seed.load_dir(Path(args.from_dir))
    seed_meta = provision(b, args.gui, seed)
    env = b.env()
    os.environ.update(env)
    log(f"bench home {b.home}")
    start_stack(b)
    preflight(b, env)
    running = versions.running_versions(env, lambda u: units.pid_of(u, b.sdir))
    for k, v in running.items():
        log(f"{k}: {v}")
    check_versions(args, running)
    running.update(asm_view())
    for k in ("ASM detect_init()", "ASM reads WirePlumber"):
        log(f"{k}: {running[k]}")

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
    dbus = DbusObserver(target, store, procs.role_of)
    dbus.start()
    services = ServiceObserver(b.sdir / "events.jsonl", store)
    services.start()
    observers += [services, dbus, logobs, resources, files, graph, procs]
    if not graph.tracker.ready:
        raise BenchError("pw-dump --monitor produced no initial dump")

    log("starting ASM from the source tree")
    order = ["arctis-manager", "arctis-video-router", "arctis-stream-guard"]
    if "display" in units.load_table(b.sdir):
        order.append("display")
    if args.gui:
        order.append("app-ArctisManager")
    for name in order:
        units.start_unit(name, b.sdir)
        time.sleep(1.0)
    if args.steamos_dsp:
        steamos_churn(env, b)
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
    dbus.drain()
    services.poll()
    alive_after = {u: units.pid_of(u, b.sdir) is not None for u in alive_before}
    try:   # process table at the end of the window, for post-mortems with --keep
        (b.logs / "ps-end.txt").write_text(
            run_tool(["ps", "-eo", "pid,ppid,etimes,args", "--width", "200"], env))
    except (OSError, subprocess.TimeoutExpired):
        pass

    # --- explore ---------------------------------------------------------------------------
    explore_data = None
    explore_findings: list[Finding] = []
    explore_info: list[str] = []
    run_end = end
    self_test_ok = None
    # A seeded run always gets the baseline G1/G6 check: a user's old files are
    # judged by what they do to the graph and the sound, not only by churn.
    if args.explore or args.replay or args.self_test or seed is not None:
        if args.self_test:
            seed, actions = None, [{"idx": 0, "kind": "fault_unlink", "params": {"channel": "game"}}]
        elif args.replay:
            seed, actions = planmod.load_replay(args.replay)
            if args.explore:
                actions = actions[:args.explore]
        else:
            seed = args.seed if args.seed is not None else int.from_bytes(os.urandom(3), "big")
            actions = planmod.plan(seed, args.explore)
        log(f"explorer: seed {seed}, {len(actions)} action(s)")
        explorer = Explorer(b, env, quiet.update, target.ignore_pids, units, seed=seed,
                            quiet_s=args.action_settle, settle_max=args.action_settle_max,
                            say=log, asm_units=tuple(u for u in alive_before if u in ASM_UNITS))
        observers.append(type("ExplorerCleanup", (), {"stop": lambda self_: explorer.cleanup()})())
        res = explorer.explore(actions, self_test=args.self_test)
        explore_findings = res.findings
        if not args.self_test:
            run_end = time.time()
        explore_data = {"seed": seed, "actions": actions, "log": res.log}
        explore_info = [f"seed {seed}, {len(actions)} action(s); replay: --replay <this json>"]
        for e in res.log:
            n = len(e.get("g1", [])) + len(e.get("g6", []))
            explore_info.append(f"#{e['idx']:<3} {e['kind']:<15} {str(e.get('params') or ''):<44} "
                                f"settled={e.get('settled', '-')!s:<5} "
                                f"{e.get('settle_s', 0):>5}s  {'VIOLATIONS: ' + str(n) if n else 'ok'}")
            for app_id, st in (e.get("apps") or {}).items():
                if st["sink"] != st["expected"]:
                    explore_info.append(f"      app {app_id} ({st['kind']}) is on {st['sink']}, "
                                        f"expected {st['expected']} (recorded, not judged)")
        if args.self_test:
            keys = {(f.rule, f.kind, f.key) for f in res.findings}
            self_test_ok = ("G1", "no-path", "game") in keys and ("G6", "silence", "game") in keys
            explore_info.append("SELF-TEST " + ("OK: G1 no-path and G6 silence fired on game"
                                                 if self_test_ok else
                                                 f"FAILED: expected G1 no-path + G6 silence on game, got {sorted(keys)}"))

    # --- judge ---------------------------------------------------------------------------
    duration = end - start
    findings: list[Finding] = []
    findings += judge_s1(store.window(start, end), duration, target)
    findings += judge_s2(resources.window_series(start, run_end), run_end - start)
    findings += judge_s3(logs.window(start, run_end), run_end - start)
    findings += explore_findings
    known = Path(args.known) if args.known else repo / "oracle/known.yaml"
    apply_baseline(findings, load_baseline(known), args.scenario)

    info = build_info(dbus, dbus_before, procs, files, alive_before, alive_after, b)
    if explore_info:
        info["explorer actions"] = explore_info
    meta = {"scenario": args.scenario, "gui": args.gui, "rest window": f"{duration:.0f}s",
            "settled": f"after {settle_s:.0f}s" if settled
            else f"NO (still active after {settle_s:.0f}s, judged anyway)",
            "file observer": files.method, "init": args.init}
    meta.update(running)
    if seed_meta is not None:
        meta["seeded_from"] = seed_meta
        log(f"seeded from {seed_meta['source']}: {len(seed_meta['files written'])} file(s), "
            f"{len(seed_meta['keys dropped'])} key(s) dropped, {len(seed_meta['targets rewritten'])} "
            f"target(s) rewritten, {len(seed_meta['sections skipped'])} section(s) skipped")
    if args.steamos_dsp:
        meta["steamos-dsp"] = "hide-parent rule on " + versions.STEAMOS_HIDDEN_NODE
        meta["steamos-dsp churn"] = STEAMOS_NOTES.get("churn", "")
    if explore_data is not None:
        meta["explore"] = f"{len(explore_data['actions'])} action(s), seed {explore_data['seed']}" \
            + (" (S1 judged on the rest window only; S2/S3 over the whole run)" if not args.self_test else " (self-test)")
    print()
    print(build_report(findings, meta, info), end="")
    if args.json:
        Path(args.json).write_text(to_json(findings, meta, info, explore_data))
    if args.self_test:
        return 0 if self_test_ok else 1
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
    for name in ["app-ArctisManager", "display", "arctis-stream-guard", "arctis-video-router",
                 "arctis-manager", "filter-chain", "pipewire-pulse", "wireplumber",
                 "pipewire"]:
        if name in table:
            units.stop_unit(name, b.sdir, timeout=3.0)
