# ASM behaviour oracle, step 1: the bench

`oracle/CATALOG.md` lists the rules ASM must always obey. Step 1 implements the
stability rules **S1, S2 and S3** with a disposable PipeWire bench that runs the
real ASM processes from the source tree, lets them settle, then watches them at
rest.

| Rule | Violation |
|---|---|
| S1 at rest nothing churns | a PipeWire/Pulse client, node, link or port created and destroyed; a process spawned by an ASM process; a file rewritten under the bench HOME; a service restarted; a stream moved or a default changed; a session-bus connection opened/closed by a process (D-Bus connection churn) |
| S2 bounded resources | per ASM process: fds, threads or RSS growing over the window; mean CPU above the budget (default 2 % of a core) |
| S3 no log flood | a normalised log line repeated more than 6 times a minute; any Python traceback |

It reports. It never fixes anything and never edits `src/`.

## Running the bench (contributors)

The bench runs **the code of your clone** (`src/`), not an installed ASM, in a
disposable PipeWire/WirePlumber/D-Bus of its own. It never touches your session:
no sudo, no `systemctl` on real units, no `pactl`/`pw-*` against your PipeWire,
your real home is mounted read-only inside it (details under "Why it cannot
touch your session").

**Prerequisites**

* A clone of the repo with a `.venv` holding the dependencies (the bench runs
  `.venv/bin/python`; `dbus-next` is needed by the D-Bus observer, PySide6 only
  for `--gui`):
  `python -m venv .venv && .venv/bin/pip install -e '.[dev]'`
* Linux with **unprivileged user namespaces** (`unshare -r true` must work) and
  `unshare`/`mount` from util-linux.
* The audio stack: `pipewire`, `wireplumber`, `pipewire-pulse`, `pw-dump`,
  `pw-cli`, `pw-link`, `pactl`, `pacat`, `parec`, `dbus-run-session`
  (Debian/Ubuntu: `pipewire pipewire-pulse wireplumber pipewire-bin pulseaudio-utils dbus-daemon`).
  `inotifywait` (inotify-tools) is optional.
* `meson`, `ninja`, a C compiler and the build dependencies of PipeWire/WirePlumber
  (glib, lua, alsa, ...) **only** for `--wireplumber` / `--pipewire`: those
  build the requested version from the sources in `~/upstream-src` into
  `~/.cache/asm-oracle/builds/` (no root, nothing installed system-wide).

`oracle/run.sh` checks all of this first and exits **2** with the missing
tools, or with the fix for the switch that blocks user namespaces: on Ubuntu
23.10+/24.04 AppArmor (`sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0`),
on Debian/older kernels `kernel.unprivileged_userns_clone=1`, otherwise
`user.max_user_namespaces`. Only the switch that is actually set is printed,
with how to make it permanent and a one-line security note.

**Commands**

```
oracle/run.sh --duration 40                                  # idle: rest window of 40 s
oracle/run.sh --duration 40 --scenario streams               # + a "Firefox" and a Steam game playing
oracle/run.sh --duration 40 --gui                            # + asm-gui --systray (offscreen)
oracle/run.sh --duration 30 --explore 15 --seed 1 --json run.json   # random user-like actions, G1/G6
oracle/run.sh --replay run.json                              # the same actions again
oracle/run.sh --self-test --duration 5                       # do the detectors still fire?
oracle/run.sh --duration 40 --wireplumber 0.5.14             # another WirePlumber
oracle/run.sh --duration 40 --pipewire 1.0.5                 # another PipeWire (+ matching WirePlumber)
oracle/run.sh --duration 40 --rust [--gui]                   # the Rust version (build it first: cargo build --release)
oracle/run.sh --duration 40 --init dinit                     # the bench impersonates dinit (or openrc)
```

**Reading the result.** The report groups findings by rule (S1 churn, S2
resources, S3 log flood, and G1/G6 with `--explore`), each with a count, a rate
and raw examples; the INFO sections say whether each unit was still running.
The `meta` header records what actually ran (versions, init, what ASM detected).
`--json` writes the same as data. `--keep` keeps the bench directory (every
unit log, the `systemctl`/`dinitctl`/`rc-service` call log).

**Exit codes.** `0` no untracked violation, `1` at least one untracked
violation (a finding listed in `known.yaml` is "tracked" and does not count),
`2` the bench could not start (missing prerequisite, no user namespaces, a
failed isolation check, a requested version that is not what runs).

**Several versions and inits.**

* `--wireplumber X.Y.Z` / `--pipewire X.Y.Z` run that version in the namespace
  only (`PATH`, `LD_LIBRARY_PATH`, `SPA_PLUGIN_DIR`, `PIPEWIRE_MODULE_DIR`,
  `WIREPLUMBER_*_DIR`); ASM's own `pw-dump`/`pw-cli`/`pactl` calls use the same
  version's tools. `oracle/builds/build.sh <component> <version> [<pipewire-dir>]`
  builds one (idempotent, prints the prefix). With only `--pipewire`, the
  WirePlumber of that era is built against it: 0.5.14 for 1.x, 0.4.5 for 0.3.x.
  The versions actually running are queried inside the bench and printed in the
  report meta; the run aborts (exit 2) if they differ from the request.
  ASM reads the WirePlumber version from the name of `/usr/lib/libwireplumber-0.N.so.0.*`
  (for #325); inside the bench `/usr/lib` is overlaid so that name matches the
  requested version.
* `--steamos-dsp` adds a hidden stand-in ALSA node and a SteamOS-style
  `node.software-dsp` `hide-parent` rule for it, churns that node a few times
  after ASM started, then runs as usual (WirePlumber 0.5.x only).
* `--init systemd|dinit|openrc` (default systemd): pid 1 of the bench gets that
  init's name in `/proc/1/comm`, only that init's fake front end is on `PATH`
  (`systemctl`, `dinitctl`, or `rc-service`/`rc-update`/`rc-status`; the host's
  `systemctl` is hidden), all backed by the same units layer and logged to
  `logs/systemctl-calls.jsonl`. On dinit the bench home gets the service
  directory `asm-setup` would create (`~/.config/dinit.d`, `boot.d/` links).
  ASM only recognises OpenRC (#320): under `--init openrc` `detect_init()`
  answers `openrc`, its service calls are skipped (no service definitions are
  shipped) and filter-chain health is not judged, so no safe mode is entered.

## Running it

```
oracle/run.sh [--duration SECONDS=120] [--scenario idle|streams] [--gui]
              [--keep] [--json PATH]
              [--explore N] [--seed N] [--replay JSON] [--action-settle S]
              [--self-test]
              [--wireplumber X.Y.Z] [--pipewire X.Y.Z] [--init systemd|dinit|openrc]
              [--steamos-dsp] [--from-report FILE | --from-dir DIR]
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

## Reproducing a user's files (`--from-report`, `--from-dir`)

A clean bench cannot show a bug that comes from a user's old or odd files (the
16/12 report: a pre-1.2.24 `sonar-media-eq.conf` kept forever and silencing
Media). Seed the bench's **private** HOME with what the user's bug report
contains, before ASM starts:

```
oracle/run.sh --scenario streams --duration 60 --from-report "message (2).txt" --json out.json
oracle/run.sh --from-dir ~/some-home-like-dir          # .config/arctis_manager/..., .config/pipewire/...
```

What `--from-report` restores (the markdown `bug_reporter.py` writes; anything
else is ignored):

| Report section | Written under the bench HOME |
|---|---|
| `ASM settings (redacted)` (JSON) | `general_settings.yaml`, merged **under** the bench defaults |
| `ASM filter-chain configs` (`### name.conf`) | `.config/pipewire/filter-chain.conf.d/name.conf` (`*.bak` skipped) |
| `Saved app routing` | `.config/arctis_manager/routing_overrides.json` (a head cut by the report is recovered entry by entry) |
| `User device YAML overrides` | nothing: the report lists names and sizes only (noted as skipped) |

Rewrites, so the bench keeps no link to hardware it does not have: settings
that name the user's devices (`preferred_device`, `generic_*`,
`external_output_device`, `redirect_audio_on_disconnect_*`, non-auto
`micro_*_source`) and `<redacted>` values are dropped; `alsa_output.*` /
`alsa_input.*` / `bluez_*` targets in confs and routing become `bench_headset`
(SteelSeries) / `bench_hdmi` / `bench_mic`; the user's `/home/<name>` becomes
the bench HOME (HRIR path of the convolvers). Sonar EQ fragments imply Sonar
mode, so `.eq_mode` is set to `sonar` (listed under `inferred`). A truncated or
unparseable section is skipped and listed, never fatal.

The run always includes the G1/G6/G7 baseline check (as `--explore 0`), and the
JSON `meta.seeded_from` lists the files written, keys dropped, targets
rewritten, inferred files and sections skipped. The report is copied into the
bench; the real HOME stays read-only. `--from-dir` copies a directory laid out
like a HOME the same way (same rewrites).

Contributors: attach nothing personal to an issue; to add a regression, trim the
user's report into `tests/fixtures/` (see `bug_report_trimmed.md`), replace the
user name, host name, city and serials, and test the parser in
`tests/test_oracle_report_seed.py`. Seeded filter-chain confs with convolvers
make the bench slow to start (the graph dump waits up to 60 s).

Prerequisites: see "Running the bench (contributors)" above. `inotifywait` is
used when present (otherwise an mtime scan); the D-Bus observer needs
`dbus_next` from the venv.

## The explorer (rules G1 and G6)

`--explore N` runs, after the rest window, N random user-like actions and judges
**G1** (graph integrity) and **G6** (real sound) after each one. The rest window
is the only one S1 judges (actions legitimately cause activity); S2 and S3 cover
the whole run. Exit code unchanged: 1 on an untracked violation.

```
oracle/run.sh --duration 30 --explore 15 --seed 1 --json /path/run.json
oracle/run.sh --replay /path/run.json                  # same actions again
oracle/run.sh --self-test --duration 5                 # the detectors themselves
```

* `--seed N`: the action list is a pure function of the seed (default random,
  always printed). A shorter run of the same seed is a prefix of a longer one.
* `--replay JSON`: reruns the exact action list of a previous `--json` file (its
  `explore.actions`) or of a bare list; `--explore N` with it keeps the first N.
* `--action-settle S` (default 4): seconds without graph change that end an
  action's settling; `--action-settle-max S` (default 30) is the longest wait.
* `--self-test`: freezes ASM (SIGSTOP), destroys the Game channel's links, and expects both
  `G1 no-path` and `G6 silence` on `game` (exit 0 if both fire, 1 otherwise).

**Actions** (each goes through ASM's own surface where one exists):

| Action | How |
|---|---|
| `volume` / `mute` | `asm-cli volume <channel> <pct>\|mute\|unmute` |
| `aux`, `streamer`, `generic_output` | D-Bus `SetSetting` |
| `eq_mode` Sonar / Custom | the GUI toggle's sequence: `ensure_sonar_eq_configs`, `.eq_mode`, `service_control.restart('filter-chain')`, D-Bus `RecreateLoopbacksGameMedia` |
| `spatial` on / off / auto | `sonar_spatial_audio*.json` + D-Bus `ApplySpatialAudio` (Sonar mode only) |
| `preset` | `asm-cli preset <channel> <name>` (Sonar mode only; the name is picked from the channel's catalogue) |
| `channel_output` (headset / bench_hdmi) | `channel_output_devices.json` + D-Bus `ApplyChannelOutputs`, as the GUI does |
| `app_start` / `app_stop` | a labelled fake app (game with Steam env, Firefox, Discord, Spotify) playing silence; where it ends up is recorded in the report, not judged (R rules come later) |
| `route` | `asm-cli route <app> <channel>` |
| `restart` filter-chain / wireplumber / pipewire-pulse | `systemctl --user restart` through the bench shim |
| `repair` | `asm-cli repair` (D-Bus `RepairAudio`) |
| `device_unplug` / `device_replug` | destroy / re-create the `bench_headset` or `bench_hdmi` null sink with the same name |

TODO (not feasible or meaningful in the bench yet): ChatMix and dial (no USB),
per-output profile (needs saved profiles), output balance and ducking (need an
expected-gain model for G6), restarting PipeWire itself (it kills the observers'
connection), GUI-driven actions.

**G1 model.** `Arctis_<Ch>` (Game, Chat, Media, and Aux only when `aux_enabled`)
is a `pw-loopback` pair: the sink and `Arctis_<Ch>_sink_out`, joined *inside*
the module (same `node.link-group`, no PipeWire link); filter-chains
(`effect_input.X` -> `effect_output.X`) work the same. The check builds a
node-level graph from the links not in state `error` plus these in-module
crossings, and requires a path from every enabled channel's sink to the
channel's device: `channel_output_devices.json[channel]` if that node exists,
else the headset sink. It does not assume which stages sit between (plain
loopback in Custom mode; EQ, optional spatial chain in Sonar mode). Violations:
`duplicate-node` (an ASM-owned name more than once), `missing-sink`,
`unexpected-node` (Aux present while disabled), `dangling-link` (a link or an
ASM node's `target.object` pointing at a node or port that is gone),
`no-path`, `wrong-device` (also reaches a device that is not its own). A device
that is absent (unplugged) skips the path check: ASM waits for it. A violation
must survive a second look 7 s later (about one watchdog period) to be reported.

**G6 method.** For each enabled channel: a 1 kHz sine, 1 s, -20 dBFS peak, is
played into the channel's sink (`pacat`, unique client name) while the monitor
of its device is recorded (`parec`). The level is taken over the loud blocks
only. Violations: `silence` (below -60 dBFS on a channel that should be audible),
`clipping` (peak >= -0.1 dBFS), `level` (further than the tolerance from the
expectation). Expectation = level measured at the baseline (before the first
action, neutral settings) moved by the channel sink's own volume as read from
the live node (`volume` x mean `channelVolumes`: PipeWire's cubic mapping is
therefore not modelled, it is read). Tolerance +-3 dB; **+-12 dB in v1 whenever
Sonar mode is on or a preset was applied** (no per-preset gain model yet). A
channel muted or at volume 0 is expected silent. If the tone stream was moved
off its channel by the router, the channel is not judged for that pass and the
move is noted.

**G7 (EQ chains keep their ports).** After each check: an
`effect_output.sonar-<x>-eq` whose `effect_input` is fed must have as many
output ports as the input has playback ports (`no-ports`, `partial-ports`), and
a generated `sonar-{game,chat,media}-eq.conf` must carry `ASM-CONF-VERSION`
(`outdated-conf`: ASM kept a pre-1.2.24 file). Only a seeded bench
(`--from-report`) normally has such a file.

**Reading a finding.** Each G finding carries `reproduce: seed=S action #K after:
...`, and the JSON has the full action list up to K (`reproducer.actions`) plus
every action with its result, settle time and measurements (`explore.log`). To
replay: `oracle/run.sh --replay run.json` (the file is the whole run; use
`--explore K+1` to stop at the failing action). The bench is not bit-for-bit
deterministic (timings), so a replay confirms rather than guarantees. An ASM
process that dies during the run is reported as `Y3 process died`.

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
* **D-Bus** (`dbus.py`): in-process monitor (dbus_next, `BecomeMonitor`).
  Message counts per sender and member stay INFO. `NameOwnerChanged` of a unique
  name (`:1.N`) is a connection opened/closed: the process is read at that
  instant over a persistent connection (`GetConnectionUnixProcessID`) and the
  event (`dbus`, `connection opened`/`closed`, key = first call or requested
  name) is judged by S1 inside the rest window. A connection gone before it can
  be read is `unattributed`. The bench's own connections are excluded.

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

## In CI and before a release

`.github/workflows/oracle.yaml` runs the bench on every push to `develop` and
on pull requests: `oracle/ci.sh` inside an Arch Linux container (current
PipeWire and WirePlumber; Ubuntu's runner ships WirePlumber 0.4), two 60 s
passes, at rest and at rest with the GUI. An untracked violation fails the
run; the reports are kept as the `oracle-report` artifact. `release.sh
preflight` runs the same two passes locally and stops the release on an
untracked violation. A finding that is intended goes to `known.yaml` with its
reason, never silenced in the rules.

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
* G6 in v1 has no gain model for EQ, presets or spatial audio (wide tolerance);
  it catches silence, clipping and gross level errors, not a 3 dB EQ slip.
* `asm-gui` refuses to start without `DISPLAY` or `WAYLAND_DISPLAY` even with
  `QT_QPA_PLATFORM=offscreen`, so the bench sets a dummy `DISPLAY`. There is no
  StatusNotifierWatcher in the bench, so the tray itself is not exercised.
* **Next step: a watch mode** reusing `oracle/observe/` on the real session
  (no namespaces, read-only): build a `Target` for the live system (processes
  found by command line, logs from `journalctl --user`) and call the same
  observers and rules.
