# ASM behaviour oracle, step 1: the bench

`oracle/CATALOG.md` lists the rules ASM must always obey. Step 1 implements the
stability rules **S1, S2 and S3** with a disposable PipeWire bench that runs the
real ASM processes from the source tree, lets them settle, then watches them at
rest.

| Rule | Violation |
|---|---|
| S1 at rest nothing churns | a PipeWire/Pulse client, node, link or port created and destroyed; a process spawned by an ASM process; a file rewritten under the bench HOME; a service restarted; a stream moved or a default changed |
| S2 bounded resources | per ASM process: fds, threads or RSS growing over the window; mean CPU above the budget (default 2 % of a core) |
| S3 no log flood | a normalised log line repeated more than 6 times a minute; any Python traceback |

It reports. It never fixes anything and never edits `src/`.

## Running it

```
oracle/run.sh [--duration SECONDS=120] [--scenario idle|streams] [--gui]
              [--keep] [--json PATH]
```

* `--scenario streams` keeps two fake apps playing silence the whole run: a
  "Firefox" (router class Media) and a Steam-launched game (`SteamGameId` set).
* `--gui` also runs `asm-gui --systray` with `QT_QPA_PLATFORM=offscreen`.
* `--keep` keeps the bench directory (`logs/` has every unit log, the
  `systemctl` calls, and the process table at the end of the window).
* Advanced: `--quiet N` (seconds of quiet that end settling, default 15),
  `--settle-max N` (default 120), `--known FILE`, `--exec CMD` (debug aid: run a
  shell command inside the bench after settling).
* Exit code: `0` no untracked violation, `1` violations, `2` the bench could not
  start (or an isolation check failed).

Needs `unshare` (user namespaces), `pipewire`, `wireplumber`, `pipewire-pulse`,
`pw-dump`, `pactl`, `dbus-run-session` and the repo `.venv`. `inotifywait` and
`dbus-monitor` are used when present (otherwise an mtime scan / no D-Bus info).

## Why it cannot touch your session

1. `run.sh` enters new user, PID, mount and network namespaces, then, in the
   private mount namespace only: mounts empty tmpfs over `/run/user/$UID`,
   `/run/dbus`, `/tmp`, `/dev/shm`, `/dev/snd`, `/dev/bus/usb`,
   `/sys/bus/usb/devices` and `/sys/class/hidraw`, and remounts your real home
   read-only. The host's PipeWire/Pulse/D-Bus sockets, USB devices and
   single-instance sockets (`/tmp/ArctisManagerGui`) are simply not there.
2. A second user namespace maps you back to your real uid. The process tree
   lives in its own PID namespace: `kill`, `pgrep`, `/proc` only see the bench,
   and everything dies with the namespace's init.
3. `oracle/bench/inner.sh` asserts all of this before starting anything (PID 1,
   empty tmpfs mounts, no host sockets, empty USB/sound dirs, real home
   read-only) and aborts with exit 2 otherwise. There is no fallback to the host.
4. The bench graph is checked: null sinks present, **no real device**.
5. Nothing is sudo or pkexec. ASM's `systemctl --user` calls land on a shim
   (`oracle/bench/bin/systemctl`) that manages bench processes only.

## How it observes

All observers live in `oracle/observe/` and are strictly passive (read-only
commands, `/proc` reads, inotify, log tails). They get a `Target` (environment
to reach PipeWire/D-Bus, how to find ASM processes by command line, directories
to watch, where logs come from) and know nothing about the bench. Anything that
starts or stops something lives in `oracle/bench/`.

* **graph** (`graph.py`): one long-lived `pw-dump --monitor`; added/removed
  Client, Node, Link, Port, Device objects (the `info: null` removal form
  included), node retargets and default/target metadata changes, attributed to
  the process behind the owning client.
* **processes** (`proc.py`): polls `/proc` every 5 ms; a new pid counts only if
  it is an ASM process or a descendant of one (full-system safe). Reports
  spawns, ASM process starts and exits.
* **files** (`files.py`): `inotifywait` on the bench HOME, mtime scan fallback.
* **services** (`bench/services.py`): every `systemctl` shim call, with its
  caller chain; start/stop/restart/kill at rest are S1 violations.
* **resources** (`resources.py`): `/proc/<pid>` CPU ticks, RSS, threads, fds every
  2 s for every ASM and audio-stack process; growth = last quartile mean minus
  first quartile mean.
* **logs** (`logs.py`): tails each unit log (a `journalctl --user -f` source
  exists for a real session); lines are normalised (timestamps, ids, hex,
  digits) and counted in the busiest 60 s window.
* **D-Bus** (`dbus.py`): `dbus-monitor --session`; message counts per sender and
  member, INFO only.

Startup is never judged: after the units start, the bench waits until nothing
new happened for 15 s (no node/link/port/device change, no service call, no
first-seen process or file), or 120 s at most (then says so and goes on).

## Reading a report

Findings are grouped by rule, then by process role (`daemon`, `router`, `guard`,
`gui`, `filter-chain`, `pipewire`, ... or `unattributed`). Each line is
`kind: object  xCOUNT, rate/min`, with up to two raw examples. A finding marked
`TRACKED` matches an entry of `oracle/known.yaml` and does not fail the run.
The INFO sections list D-Bus rates, whether each unit was running, and observer
notes.

## Known findings (baseline)

`oracle/known.yaml` is a list of `{rule, match, reason, issue}`; `match` is a
regex searched in `"<role> <kind> <key>"` of the finding. Add an entry only for
something deliberate or already filed:

```yaml
known:
  - rule: S1
    match: 'daemon process spawned /usr/bin/pw-dump'
    reason: loopback watchdog polls the graph
    issue: '#NNN'
```

It ships empty on purpose: every finding of the first runs is a real one.

## Limits and next steps

* Writer attribution of file changes is not available with inotify (the report
  gives the path and count only).
* The bench has no hardware: nothing here checks USB behaviour (rules D*).
* `asm-gui` refuses to start without `DISPLAY` or `WAYLAND_DISPLAY` even with
  `QT_QPA_PLATFORM=offscreen`, so the bench sets a dummy `DISPLAY`. There is no
  StatusNotifierWatcher in the bench, so the tray itself is not exercised.
* **Next step: a watch mode** reusing `oracle/observe/` on the real session
  (no namespaces, read-only): build a `Target` for the live system (processes
  found by command line, logs from `journalctl --user`) and call the same
  observers and rules.
