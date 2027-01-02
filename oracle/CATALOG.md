# ASM behaviour oracle — rule catalog (draft)

Every rule states what ASM must **always** or **never** do, in general terms.
Each one is distilled from fixed bugs (CHANGELOG "Fixed" entries, issues,
root-cause notes) but is written so it also catches the bugs' unseen cousins.

Columns:
- **Check** — how the oracle decides, from observable state.
- **Bench** — `B` = checkable in the disposable PipeWire bench (CI),
  `H` = needs a real or emulated headset, `U` = needs the GUI (offscreen Qt).

A rule is violated → the oracle reports the rule id, the observed vs expected
state, and the action sequence that led there (shrunk by the explorer).

---

## R — Routing of application streams

| Id | Rule | Check | Bench | From |
|---|---|---|---|---|
| R1 | A stream's channel changes only through a user action (ASM UI, CLI, desktop sound settings) or a declared rule (router classification, game preset). Never because the stream reopened, the device was replugged, an EQ/profile/preset changed, WirePlumber flipped it, or the headset went off. | Track every stream's channel over time; each change must be attributable to an action of the explorer or a rule in the router's log. | B | #458 #444 #343 #353 #382 #386 #304 #102 #64 #22 · 1.4.15 apps changed channel after EQ change · 1.2.8 drift back · 1.2.1 shuffled while headset off · 1.1.46 · 1.1.74 |
| R2 | Every application stream plays into an ASM channel or an output the user picked — never straight into the physical sink, a removed loopback, or a node with no path to a device. Exception: a stream that itself asks for the DualSense's sink stays there, and no pin, router pass or put-back moves it. | For each sink-input: follow links to a physical sink; the path must exist and pass through the expected channel. | B | 1.2.34 stuck on headset · 1.2.7 Output into silence · 1.4.28 Aux dead end · 1.1.32 #50 dead loopbacks · 1.1.73 · 1.0.4 |
| R3 | A user override is recorded only from a user action — never from a WirePlumber flip, a replug adoption, or a reopened stream. | Diff the overrides file after each step; a new entry must match an explorer "move" action. | B | #102 #353 #458 · 1.1.90 rapid flips |
| R4 | Classification: a game goes to Game, a browser/video to Media, a recorder or visualiser stays where it was put, another app's virtual microphone is never captured. | Explorer launches labelled fake apps (Steam env, browser names, recorders); expected channel per class. | B | #424 #398 #185 #291 #225 · 1.4.30 native Steam games on Media · 1.3.0 clips labelled after browser · 1.1.81 browser silent |
| R5 | Two apps with the same name are told apart; a stream with no name is still routed (by serial / client). | Two fake apps with equal `application.name`, one nameless native stream. | B | #108 #291 · 1.4.25 nameless native stream |

## G — Audio graph integrity

| Id | Rule | Check | Bench | From |
|---|---|---|---|---|
| G1 | Each enabled channel has exactly one complete chain to its target device (virtual sink → EQ → optional spatial → device), and every ASM node exists exactly once. | **Implemented** (`oracle/explore/g1.py`, after each explorer action): a path from every enabled channel's sink to its device through links + in-module crossings; duplicate/missing/unexpected ASM nodes; dangling links and loopback targets; chain also reaching a foreign device. Model in README. | B | 1.2.7 duplicated Arctis_* · 1.4.19 silent channel · 1.7.11 Media silent · #129 #100 #14 #28 #23 · 1.2.33 · 1.1.69 · 1.1.80 Output after profile switch |
| G2 | A disabled feature has no active node: Spatial Off, Aux off, flat EQ load nothing that processes audio. | Expected graph has no convolver/EQ nodes for disabled features; `pw-top` shows none running. | B | #470 #460 |
| G3 | Links ASM owns stay as ASM made them: not stolen by WirePlumber, another device or another app. | After each step and at rest, owned links match the expected graph. | B | 1.1.91 loopbacks stolen · #242 Chat mono · #127 mic EQ stolen · 1.2.24 Chat EQ lost target · #185 |
| G4 | The microphone chain reads the chosen real microphone (never a monitor, never the headset's own output) and passes through the mic EQ when it is on. | Follow the capture chain from the ASM mic source back to its device. | B | #80 #318 #206 · 1.2.20 mic fed by headset output · 1.1.67 mic bypassed EQ · 1.1.31 · #509 card on an output-only profile, no microphone at all |
| G5 | A missing or failing component is handled once, not in a loop: no recreate/relink/restart cycles. | Count recreate/relink/restart events per minute (see S1). | B | 1.1.91 endless "target absent" · 1.1.89 relink loop · #74 recreate storm · #84 recreate every 5 s · #233 restart storm · #88 crash loop · #490 filter-chain restarted every 13–25 s (cause open; the log now names who asks) |
| G6 | Sound reaches the device at the expected level: no extra attenuation, no doubled gain, no clipping from ASM's own processing. | **Implemented** (`oracle/explore/g6.py`, after each explorer action): a -20 dBFS 1 kHz tone into each channel, level at the device monitor vs the baseline moved by the channel's volume; silence / clipping / level. Tolerance ±3 dB, ±12 dB with Sonar mode or a preset (v1: no gain model for EQ/spatial). | B | #268 double attenuation · #76 near-inaudible · 1.4.29 volume twice as far · 1.2.5 surround oversaturating · 1.4.24 Boost no effect |
| G7 | A chain's EQ output node is never left without ports or links while its input is fed: an `effect_output.*` node that is suspended with no ports, or an EQ whose hop to the next stage stays unlinked, means a silent channel. A generated conf older than the current format is rebuilt (from the saved curve, else from the conf itself, else flat) — never kept as-is. | **Implemented** (`oracle/explore/g1.py`, `check_g7`/`check_g7_files`; reproduce with `--from-report`): after settling, for each ASM EQ chain whose input sink has a linked stream: its `effect_output.*` node has ports and a link to the next stage. | B | user report 16/12, Nova Pro Omni: Media silent, pre-v1.2.24 `sonar-media-eq.conf` kept because no `sonar_eq_state_media.json` existed · 1.4.19 silent channel · 1.7.11 Media silent |

## P — User intent and persistence

| Id | Rule | Check | Bench | From |
|---|---|---|---|---|
| P1 | A setting the user chose survives restart, upgrade, resume, headset power-cycle and repair — never replaced by a default, a stale copy or a readback. | Set random settings; run lifecycle events; compare settings files, D-Bus and device writes. | B/H | #359 #376 #221 #62 #413 #356 #177 #134 · 1.4.13 · 1.1.85 mic reset to min · 1.6.4 Custom EQ flattened · 1.4.5 EQ survives repair · 1.2.8 output reverted · 1.7.24 HDMI output lost when its nick changed (Q95A ↔ HDMI 0) |
| P2 | ASM leaves no mute, volume or default-sink change behind that the user did not make (temporary mutes during a rebuild are lifted). | Compare mute/volume/default of every node before an action and after it settles. | B | #452 · 1.7.15 muted after stop · 1.2.2 volume back to 100% · 1.1.81 tray forced default sink · #135 |
| P3 | One setting, one value: the Settings page, the Channels page, the tray, D-Bus, the Plasma widget and `asm-cli` agree. | Read the same setting through every surface after each step. | B/U | 1.3.0 Output device disagreed across three tabs · 1.2.8 · #318 · #357 · #330 · 1.7.13 card names |

## E — Lifecycle events converge

| Id | Rule | Check | Bench | From |
|---|---|---|---|---|
| E1 | Headset off → sound moves to the chosen fallback within a bounded time (even if that device was renamed); headset back → sound returns; a momentary blip does nothing. | Simulate the device sink vanishing / returning / blipping; measure where streams end up and when. | B | #349 #423 #97 #128 #48 · 1.7.16 renamed device · 1.1.94 on quit · 1.2.1 no sound after off/on |
| E2 | Replug, re-enumeration, suspend/resume: the device is found again, its settings replayed, apps back on their channels — without restarting ASM. The DualSense gets the speaker and vibration levels set in ASM back. | Simulate (bench) or perform (hardware) the event; then R1, G1, P1 must hold. | B/H | #325 #353 #343 #238 #435 · 1.2.7 silent minutes after replug |
| E3 | A restart of PipeWire, WirePlumber, filter-chain or the daemon recovers fully: no duplicate nodes, no lost routing; a second daemon started by hand does not cut the running one. | Explorer restarts each service; G1, R1 after settling. | B | 1.1.74 · 1.1.81 · 1.4.5 · #88 · #90 |
| E4 | Stop, quit and uninstall leave the system clean: no orphan nodes or processes, no mute, USB interfaces handed back, no screen/shortcut grabbed. | Snapshot after stop vs before start. | B/H | #317 #24 #349 · 1.2.7 USB limbo · 1.7.15 · 1.4.2 Clips kept screen |
| E5 | Every action settles: after it, the state stops changing within a bounded time and stays put (no oscillation). | After each step, poll until stable; timeout = violation. | B | #397 auto-spatial flip every 5 min · #102 |

## S — Stability at rest

| Id | Rule | Check | Bench | From |
|---|---|---|---|---|
| S1 | At rest nothing churns: no audio client created and destroyed, no link or loopback recreated, no file rewritten, no service restarted, no stream re-moved, no list item duplicated per tick, no session-bus connection opened and closed per tick (a long-lived connection reused is fine). | Leave the bench idle (window closed / open on each page / headset off); any change in clients, links, files, services, moves, D-Bus connections (NameOwnerChanged of a unique name, attributed to its process at that instant) = violation. | B/U | #469 #84 #74 #233 #349 (move re-sent every 5 s) · 1.4.9 app listed once per tick · #182 scanning after window closed · 1.4.5 Clips polling · #493 preset with a pass filter restarted filter-chain |
| S2 | Resources stay bounded: idle CPU under budget, file descriptors, threads and memory do not grow. | Sample `/proc` of every ASM process over the idle run. | B | #369 #460 #336 · 1.1.90 pyudev thread leak |
| S3 | The log does not flood: no line repeated more than N times a minute, no traceback swallowed silently. | Parse the journal of the run. | B | #74 #100 #85 · 1.4.13 · 1.1.78 |

## D — Device (USB) — hardware or emulated headset

| Id | Rule | Check | Bench | From |
|---|---|---|---|---|
| D1 | Status values are in range and mean what they say: battery 0–100, "offline" ≠ "no battery", no value invented for a field the frame does not carry. | Validate every status payload against the profile's ranges. | H | #388 #372 #363 #305 · 1.4.5 absurd % · 1.4.3 · 1.2.18 WoW battery · 1.4.5 Nova 7 invented values |
| D2 | The reported online state matches the headset: no false offline, no false online. | Compare against the emulated device's state. | H | #67 #198 #124 #507 · 1.2.0 |
| D3 | Only commands from the profile are sent, to the right interface, at the profile's pace; status polling stays within its budget. | Count and check every HID write per minute against the profile. | H | #348 #364 #271 #337 #216 #217 #59 |
| D4 | A setting changed on the device itself (base station, knob, GG) is not overwritten by ASM. | Emulated device changes a value; ASM must adopt it, not write back. | H | #359 #376 #433 |
| D5 | Every control the UI shows has an effect on the device or the sound of its own channel; controls the device lacks are not shown. | Toggle each control; the emulated device must receive the matching command. | H/U | #146 #201 #161 #70 #499 · 1.2.19 EQ sliders did nothing · 1.1.72 |
| D6 | ChatMix and dials are read in the right direction and over their whole range. | Sweep the emulated dial; ASM's mix must follow monotonically. | H | #352 #211 #220 #213 #388 · 0/0 report muting everything (upstream-watch #508) |

## Y — System hygiene

| Id | Rule | Check | Bench | From |
|---|---|---|---|---|
| Y1 | ASM only touches what it owns: kills only its own processes, never overwrites a system or service file, never writes root-owned files into the user's home. | Diff the filesystem and process table outside ASM's own paths and PIDs. | B | 1.4.5 kills only its own · #206 · home elevation drift |
| Y2 | One instance of each ASM process. | Count processes per role. | B | 1.2.25 two copies at login |
| Y3 | No crash under hostile timings: quick toggles, another program holding the device or the D-Bus name, PipeWire not answering. | Explorer injects these; every ASM process must stay alive. | B/H | #374 #387 #349 #432 #63 #123 · 1.1.48 |
| Y4 | A failure is never reported as a success, and never silent. | Inject failures; the UI/D-Bus/log must say so. | B/U | 1.4.3 silent USB timeouts · 1.4.13 EQ apply lies · 1.2.14 updater success doing nothing |

## U — Interface (offscreen Qt, later)

| Id | Rule | Check | Bench | From |
|---|---|---|---|---|
| U1 | No raw i18n key, no duplicated or dead widget is ever shown. | Walk every page; scan texts for `snake_case` keys, duplicate labels. | U | #368 · 1.4.28 raw key · 1.4.32 missing strings · 1.5.1 Aux twice |
| U2 | The UI shows the daemon's state within a bounded delay. | Change state through D-Bus; read the widget. | U | #318 · 1.2.8 |

---

## Two ways to run the oracle

1. **Bench** (step 1): a disposable PipeWire stack in Linux namespaces, with
   fake outputs and ASM in no-headset mode. Safe to break, runs in CI, used by
   the explorer (random action sequences, shrinking). Rules marked `B`.
2. **Watch mode** (step 2): the same observers and rules, strictly read-only,
   on a real session — the developer's or a user's — with the real headset,
   apps and suspend cycles. Covers the `H` rules and real-life interplay
   (Discord, other audio tools, Steam). Every change ASM makes, and every user
   action coming through the UI, CLI or D-Bus, is logged by ASM so the oracle
   can attribute each observed change: one explained by neither the user nor a
   declared ASM rule is a violation. Runs as a light user service; its journal
   can be attached to bug reports. Shipped inside ASM, **off by default**
   (a Settings toggle and `asm-cli watch`): the rules and observers move to
   `src/arctis_sound_manager/` at that step, and the bench imports them from
   there.

## When the oracle runs

- **Bench**: by hand (`oracle/run.sh`); in CI on every push to develop (a
  short run: idle, idle with streams, a brief exploration — an untracked
  violation fails the run); nightly long explorer runs; and in
  `release.sh preflight`, which blocks on an untracked violation and on a
  "Fixed" entry not mapped in `coverage.yaml`.
- **Watch mode** (if enabled): event-driven — after a stream appears or moves,
  a setting changes, the headset goes on/off, a resume, a service restart or a
  replug, it waits for the state to settle and checks the rules concerned,
  diffing before/after for side effects. During quiet periods it applies the
  at-rest rules on a sliding window, plus resources and logs. Nothing is judged
  while the user is acting. Disabled = not running at all.
- **One-shot check in every bug report** (even with watch mode off): a
  read-only, about one-second check of the current state — graph, routing,
  mutes, settings vs reality — whose violations are included in the report, so
  each report says which rules are broken at the moment the user sees the
  problem.

## Not covered by the oracle

Packaging, installers, CI and distribution delivery (about a fifth of the
CHANGELOG): already guarded by `check-packaging-drift`, `check-deps-drift`,
the packaging-auditor and the release delivery check. Pure hardware firmware
quirks with no observable software state (crackles, a DAC fault) stay out.
D-Bus message volume over one persistent connection is INFO only; only
connection churn is judged (the #469 class). A connection that closes before its
process can be read is reported as `unattributed` with its first call as key.

## Keeping the catalog current

1. **Every fixed bug** answers "which rule would have caught this?" in its
   fix: extend a rule, add one, or record a one-line exemption below with the
   reason. The `issue-reply` skill and the release procedure ask the question.
2. **Release gate**: `release.sh preflight` checks that every new CHANGELOG
   "Fixed" entry is mapped in `oracle/coverage.yaml` (rule id or exemption);
   an unmapped entry stops the release, like a packaging drift does.
3. **Daily watch**: the existing upstream-watch CI also lists new bug issues
   and drafts a rule mapping to triage.
4. **Explorer findings**: a violation found by the explorer is shrunk to the
   shortest action sequence, saved as a regression test, and can open an issue.

### Exemptions

_(none yet)_
