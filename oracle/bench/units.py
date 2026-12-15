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


def log_event(argv: list[str], sdir: Path | None = None) -> None:
    """Append a shim call (timestamp, argv, caller chain) to the event log."""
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
