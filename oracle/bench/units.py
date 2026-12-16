"""Bench service units: a tiny stand-in for ``systemctl --user``.

Standard library only: this module is imported both by the orchestrator and by
the ``systemctl`` shim that ASM's ``service_control`` calls. State lives in
files under ``$XDG_RUNTIME_DIR/bench-units/`` (pid files, per-unit logs, the
event log), so the shim, the orchestrator and any number of concurrent shim
calls agree without talking to each other.

Every shim call is appended to ``events.jsonl``: a restart of a service at rest
is an S1 violation, and this log is how the oracle sees it.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from pathlib import Path

ROLE_ENV = "ORACLE_ROLE"

# Logical systemd unit name -> (role, human description). The argv/env of each
# unit is written by the orchestrator into units.json, because it depends on
# the bench directory.
UNIT_ROLES = {
    "pipewire": "pipewire",
    "wireplumber": "wireplumber",
    "pipewire-pulse": "pipewire-pulse",
    "filter-chain": "filter-chain",
    "arctis-manager": "daemon",
    "arctis-video-router": "router",
    "arctis-stream-guard": "guard",
    "app-ArctisManager": "gui",
}


# Processes started by this interpreter (the orchestrator), to learn exit codes.
_children: dict[str, subprocess.Popen] = {}


def exit_code(unit: str) -> int | None:
    """Exit status of a unit the orchestrator started, once it has exited."""
    proc = _children.get(unit)
    return proc.poll() if proc else None


def state_dir() -> Path:
    return Path(os.environ["XDG_RUNTIME_DIR"]) / "bench-units"


def unit_name(raw: str) -> str:
    """``arctis-manager.service`` -> ``arctis-manager``."""
    return raw[:-8] if raw.endswith(".service") else raw


def load_table(sdir: Path | None = None) -> dict:
    sdir = sdir or state_dir()
    try:
        return json.loads((sdir / "units.json").read_text())
    except (OSError, ValueError):
        return {}


def pid_of(unit: str, sdir: Path | None = None) -> int | None:
    """Live pid of a unit, or None. A zombie counts as dead."""
    sdir = sdir or state_dir()
    try:
        pid = int((sdir / f"{unit}.pid").read_text().strip())
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("State:"):
                return None if "Z" in line.split(":", 1)[1].split()[0] else pid
    except (OSError, ValueError, IndexError):
        pass
    return None


def start_unit(unit: str, sdir: Path | None = None) -> bool:
    sdir = sdir or state_dir()
    table = load_table(sdir)
    spec = table.get(unit)
    if spec is None:
        return False
    if pid_of(unit, sdir) is not None:
        return True
    env = dict(os.environ)
    env.update(spec.get("env", {}))
    env[ROLE_ENV] = UNIT_ROLES.get(unit, unit)
    log = open(spec["log"], "ab", buffering=0)
    proc = subprocess.Popen(
        spec["argv"], env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
        start_new_session=True, cwd=spec.get("cwd") or None, close_fds=True)
    (sdir / f"{unit}.pid").write_text(str(proc.pid))
    _children[unit] = proc
    # Leave the child to the PID-1 reaper once we exit; nothing waits on it.
    return True


def stop_unit(unit: str, sdir: Path | None = None, sig: int = signal.SIGTERM,
              timeout: float = 5.0) -> bool:
    sdir = sdir or state_dir()
    pid = pid_of(unit, sdir)
    if pid is None:
        return True
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        return True
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pid_of(unit, sdir) is None:
            return True
        time.sleep(0.05)
    if sig != signal.SIGKILL:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        time.sleep(0.2)
    return pid_of(unit, sdir) is None


def log_event(argv: list[str], sdir: Path | None = None, tool: str = "systemctl",
              raw: list[str] | None = None) -> None:
    """Append a shim call (timestamp, argv, caller chain) to the event log.

    ``argv`` is the canonical form (verb first, then units) the S1 rule reads;
    ``tool`` names the fake that was called and ``raw`` keeps its literal argv
    when that differs (``rc-service <svc> <verb>``)."""
    sdir = sdir or state_dir()
    chain = []
    pid = os.getppid()
    for _ in range(6):
        if pid <= 1:
            break
        try:
            comm = Path(f"/proc/{pid}/comm").read_text().strip()
            environ = Path(f"/proc/{pid}/environ").read_bytes()
            stat = Path(f"/proc/{pid}/stat").read_text()
        except OSError:
            break
        role = ""
        for item in environ.split(b"\0"):
            if item.startswith(ROLE_ENV.encode() + b"="):
                role = item.split(b"=", 1)[1].decode(errors="replace")
        chain.append({"pid": pid, "comm": comm, "role": role})
        pid = int(stat.rsplit(")", 1)[1].split()[1])
    rec = {"ts": time.time(), "argv": argv, "caller": chain}
    if tool != "systemctl":
        rec["tool"] = tool
        rec["raw"] = raw if raw is not None else argv
    with open(sdir / "events.jsonl", "a") as fh:
        fh.write(json.dumps(rec) + "\n")


def run_systemctl(argv: list[str], out=None) -> int:
    """Emulate the ``systemctl --user`` verbs ASM uses. Returns the exit code."""
    import sys
    out = out or sys.stdout
    args = [a for a in argv if a != "--user"]
    flags = [a for a in args if a.startswith("-")]
    pos = [a for a in args if not a.startswith("-")]
    if not pos:
        return 0
    verb, names = pos[0], [unit_name(n) for n in pos[1:]]
    sdir = state_dir()
    if verb == "is-system-running":
        print("running", file=out)
        return 0
    if verb == "daemon-reload" or verb in ("enable", "disable", "reset-failed",
                                           "import-environment", "set-environment",
                                           "unset-environment", "mask", "unmask"):
        if verb == "enable" and "--now" in flags:
            for n in names:
                start_unit(n, sdir)
        return 0
    if verb in ("start", "stop", "restart", "try-restart", "reload", "kill"):
        rc = 0
        for n in names:
            if n not in load_table(sdir):
                print(f"Failed to {verb} {n}.service: Unit not found.", file=sys.stderr)
                rc = 5
                continue
            if verb == "start":
                start_unit(n, sdir)
            elif verb == "stop":
                stop_unit(n, sdir)
            elif verb in ("restart", "try-restart", "reload"):
                stop_unit(n, sdir)
                start_unit(n, sdir)
            else:  # kill
                sig = signal.SIGTERM
                for f in flags:
                    if f.startswith("--signal="):
                        sig = getattr(signal, f.split("=", 1)[1], signal.SIGTERM)
                pid = pid_of(n, sdir)
                if pid:
                    os.kill(pid, sig)
        return rc
    if verb == "is-active":
        n = names[0] if names else ""
        active = n in load_table(sdir) and pid_of(n, sdir) is not None
        print("active" if active else "inactive", file=out)
        return 0 if active else 3
    if verb == "is-enabled":
        known = bool(names) and names[0] in load_table(sdir)
        print("enabled" if known else "not-found", file=out)
        return 0 if known else 1
    if verb == "show":
        prop = ""
        for i, a in enumerate(args):
            if a in ("-p", "--property") and i + 1 < len(args):
                prop = args[i + 1]
        if prop == "NRestarts":
            print("NRestarts=0", file=out)
        elif prop:
            print(f"{prop}=", file=out)
        return 0
    if verb == "list-unit-files":
        table = load_table(sdir)
        for n in names or table:
            if n in table:
                print(f"{n}.service enabled enabled", file=out)
        return 0
    if verb == "status":
        n = names[0] if names else ""
        return 0 if pid_of(n, sdir) else 3
    # Unknown verb: succeed, but the event log still records it.
    return 0


# --- dinit and OpenRC stand-ins ---------------------------------------------------
#
# Same units layer, other front ends. What ASM's service_control expects:
#   dinit    ``dinitctl <start|stop|restart|enable|disable> <svc>`` (one service
#            per call) and ``dinitctl status <svc>`` whose stdout holds
#            ``State: STARTED`` for a running service. There is no is-enabled:
#            ASM walks the service directories for a ``boot.d/<svc>`` or
#            ``*.waits-for.d/<svc>`` entry, so enable/disable here create and
#            remove ``$HOME/.config/dinit.d/boot.d/<svc>``.
#   OpenRC   ASM has no support (issue #320): nothing in src/ calls these. They
#            exist so the bench can show what a user would see and so any call
#            ASM may one day make is logged.

#: Names that differ from the logical (systemd) name in the real init.
DINIT_ALIASES = {"pipewire-filter-chain": "filter-chain"}

#: Services ``asm-setup`` enables on dinit (symlinks in boot.d).
DINIT_ENABLED = ("arctis-manager", "arctis-video-router", "arctis-stream-guard")


def logical_name(real: str) -> str:
    return DINIT_ALIASES.get(real, real)


def real_dinit_name(logical: str) -> str:
    for real, log in DINIT_ALIASES.items():
        if log == logical:
            return real
    return logical


def dinit_dir(home: str | None = None) -> Path:
    return Path(home or os.environ.get("HOME", "~")) / ".config" / "dinit.d"


def openrc_dir(home: str | None = None, level: str = "default") -> Path:
    return Path(home or os.environ.get("HOME", "~")) / ".config" / "rc" / "runlevels" / level


def provision_dinit(home: Path, table: dict) -> None:
    """Service description files + boot.d entries, as ``asm-setup`` leaves them."""
    d = home / ".config" / "dinit.d"
    (d / "boot.d").mkdir(parents=True, exist_ok=True)
    for name in table:
        real = real_dinit_name(name)
        if name == "app-ArctisManager":
            continue    # the GUI is XDG autostart on dinit, not a service
        (d / real).write_text(f"type = process\ncommand = /bin/true  # bench stand-in for {real}\n")
    for name in DINIT_ENABLED:
        link = d / "boot.d" / name
        if not link.is_symlink() and not link.exists():
            link.symlink_to(f"../{name}")


def provision_openrc(home: Path) -> None:
    (home / ".config" / "rc" / "runlevels" / "default").mkdir(parents=True, exist_ok=True)


def run_dinitctl(argv: list[str], out=None, err=None, sdir: Path | None = None,
                 home: str | None = None) -> int:
    """Emulate ``dinitctl``. Returns the exit code."""
    import sys
    out = out or sys.stdout
    err = err or sys.stderr
    sdir = sdir or state_dir()
    args = [a for a in argv if not a.startswith("-")]
    if not args:
        print("dinitctl: no command specified", file=err)
        return 1
    verb, names = args[0], [logical_name(n) for n in args[1:]]
    table = load_table(sdir)
    if verb == "list":
        for n in table:
            if n == "app-ArctisManager":
                continue
            st = "[{+}     ]" if pid_of(n, sdir) else "[     {-}]"
            print(f"{st} {real_dinit_name(n)}", file=out)
        return 0
    if not names:
        print(f"dinitctl: no service name specified for '{verb}'", file=err)
        return 1
    rc = 0
    for n in names:
        shown = real_dinit_name(n)
        if n not in table or n == "app-ArctisManager":
            print(f"dinitctl: failed to find service description for service '{shown}'.",
                  file=err)
            rc = 1
            continue
        if verb == "start":
            start_unit(n, sdir)
            print(f"Service '{shown}' started.", file=out)
        elif verb == "stop":
            stop_unit(n, sdir)
            print(f"Service '{shown}' stopped.", file=out)
        elif verb in ("restart", "try-restart"):
            if verb == "try-restart" and pid_of(n, sdir) is None:
                continue
            stop_unit(n, sdir)
            start_unit(n, sdir)
            print(f"Service '{shown}' restarted.", file=out)
        elif verb == "status":
            pid = pid_of(n, sdir)
            print(f"Service: {shown}", file=out)
            print(f"    State: {'STARTED' if pid else 'STOPPED'}", file=out)
            if pid:
                print("    Activation: explicitly started", file=out)
                print(f"    Process ID: {pid}", file=out)
        elif verb == "is-started":
            rc = rc or (0 if pid_of(n, sdir) else 1)
        elif verb == "is-failed":
            rc = rc or 1
        elif verb in ("enable", "disable"):
            link = dinit_dir(home) / "boot.d" / n
            if verb == "enable":
                if not (dinit_dir(home) / shown).exists():   # dinit enables known services only
                    print(f"dinitctl: failed to find service description for service '{shown}'.",
                          file=err)
                    rc = 1
                    continue
                link.parent.mkdir(parents=True, exist_ok=True)
                if not (link.is_symlink() or link.exists()):
                    link.symlink_to(f"../{shown}")
                print(f"Service '{shown}' has been enabled.", file=out)
            else:
                if link.is_symlink() or link.exists():
                    link.unlink()
                print(f"Service '{shown}' has been disabled.", file=out)
        else:
            print(f"dinitctl: unknown command: {verb}", file=err)
            return 1
    return rc


def canonical_dinit(argv: list[str]) -> list[str]:
    """``dinitctl --user restart pipewire-filter-chain`` -> [restart, filter-chain]."""
    args = [a for a in argv if not a.startswith("-")]
    return [args[0]] + [logical_name(a) for a in args[1:]] if args else []


def canonical_openrc(prog: str, argv: list[str]) -> list[str]:
    """Verb-first form: ``rc-service svc restart`` -> [restart, svc];
    ``rc-update add svc`` -> [enable, svc]; ``rc-update del svc`` -> [disable, svc]."""
    args = [a for a in argv if not a.startswith("-")]
    if prog == "rc-service" and len(args) >= 2:
        return [args[1], logical_name(args[0])]
    if prog == "rc-update" and len(args) >= 2:
        verb = {"add": "enable", "del": "disable", "delete": "disable"}.get(args[0], args[0])
        return [verb, logical_name(args[1])]
    return args


def run_openrc(prog: str, argv: list[str], out=None, err=None, sdir: Path | None = None,
               home: str | None = None) -> int:
    """Emulate ``rc-service``, ``rc-update`` and ``rc-status``."""
    import sys
    out = out or sys.stdout
    err = err or sys.stderr
    sdir = sdir or state_dir()
    table = load_table(sdir)
    args = [a for a in argv if not a.startswith("-")]
    flags = [a for a in argv if a.startswith("-")]
    known = [n for n in table if n != "app-ArctisManager"]
    if prog == "rc-status":
        for n in known:
            state = "started" if pid_of(n, sdir) else "stopped"
            print(f" {real_dinit_name(n):<30} [  {state}  ]", file=out)
        return 0
    if prog == "rc-service":
        if "-l" in flags or "--list" in flags:
            for n in known:
                print(real_dinit_name(n), file=out)
            return 0
        if "-e" in flags or "--exists" in flags:
            return 0 if args and logical_name(args[0]) in known else 1
        if len(args) < 2:
            print("rc-service: service and command required", file=err)
            return 1
        n, verb = logical_name(args[0]), args[1]
        if n not in known:
            print(f"rc-service: service '{args[0]}' does not exist", file=err)
            return 1
        if verb == "start":
            if pid_of(n, sdir):
                print(f" * WARNING: {args[0]} has already been started", file=err)
                return 0
            start_unit(n, sdir)
        elif verb == "stop":
            stop_unit(n, sdir)
        elif verb == "restart":
            stop_unit(n, sdir)
            start_unit(n, sdir)
        elif verb == "status":
            up = pid_of(n, sdir) is not None
            print(f" * status: {'started' if up else 'stopped'}", file=out)
            return 0 if up else 3
        elif verb == "zap":
            stop_unit(n, sdir)
        else:
            print(f" * ERROR: {args[0]}: unknown command '{verb}'", file=err)
            return 1
        return 0
    if prog == "rc-update":
        if not args:
            for n in sorted(p.name for p in openrc_dir(home).glob("*")):
                print(f" {n} | default", file=out)
            return 0
        verb = args[0]
        if verb in ("add", "del", "delete") and len(args) >= 2:
            n = logical_name(args[1])
            level = args[2] if len(args) > 2 else "default"
            link = openrc_dir(home, level) / n
            if verb == "add":
                if n not in known:
                    print(f"rc-update: service '{args[1]}' does not exist", file=err)
                    return 1
                link.parent.mkdir(parents=True, exist_ok=True)
                link.touch()
                print(f" * service {args[1]} added to runlevel {level}", file=err)
            else:
                if link.exists():
                    link.unlink()
                print(f" * service {args[1]} removed from runlevel {level}", file=err)
            return 0
        if verb == "show":
            for p in sorted(openrc_dir(home).glob("*")):
                print(f" {p.name} | default", file=out)
            return 0
        print(f"rc-update: unknown command '{verb}'", file=err)
        return 1
    return 1
