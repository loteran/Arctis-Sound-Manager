# Copyright (C) 2022 Giacomo Furlan (elegos) — original work
# Copyright (C) 2026 loteran — modifications
# SPDX-License-Identifier: GPL-3.0-or-later

"""Loopback/sink plumbing helpers of the engine: hushing outputs while the
loopbacks are rebuilt, per-channel volume restore, loopback linking and
recreation, output balance, spatial audio, streamer mode and the HeSuVi
regeneration. Split out of core.py; the methods are unchanged. The methods
that call patched module-level names (make_specs) stay in core.py.
"""

import json
import logging
import os
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from arctis_sound_manager import device_state
from arctis_sound_manager.settings import GeneralSettings


def _hush_state_file() -> Path:
    """Devices ASM muted and has not unmuted yet (crash recovery)."""
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "arctis_manager" / "hush.json"


def _legacy_mute_marker() -> Path:
    """Written once the one-time repair of a 1.7.14 leftover mute has run."""
    return _hush_state_file().with_name("legacy-mute-healed")


class LoopbacksMixin:
    # How long the output devices stay muted after a chain rebuild. Long
    # enough to cover the second rebuild that follows a device re-enumeration
    # (~1.5 s later) and the link pass after it; short enough not to read as
    # "no sound".
    _REBUILD_HUSH_S = 3.0

    def _hush_tools(self, need_systemd_run: bool = False):
        """Absolute pactl (and systemd-run) paths, or None when the hush must
        be skipped: never mute what we cannot unmute. Logged once."""
        pactl = shutil.which("pactl")
        sysrun = shutil.which("systemd-run") if need_systemd_run else True
        if pactl and sysrun:
            return pactl, (sysrun if need_systemd_run else None)
        if not getattr(self, "_hush_tools_warned", False):
            self._hush_tools_warned = True
            self.logger.warning("pactl%s not found — output hush while rebuilding disabled",
                                "/systemd-run" if need_systemd_run else "")
        return None

    def _write_hush_state(self, devices) -> None:
        try:
            path = _hush_state_file()
            if not devices:
                path.unlink(missing_ok=True)
                return
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(sorted(devices)))
        except Exception as exc:  # noqa: BLE001
            self.logger.debug("hush state file update failed: %r", exc)

    def _recover_hushed_outputs(self) -> None:
        """At startup: unmute what a killed/crashed/stopped previous run left
        muted. The state file is the only proof ASM (and not the user) muted
        a device, so it is the only thing recovered.

        A device is dropped from the state file only once it reads back as
        unmuted. At daemon start PipeWire/the USB device may still be
        re-enumerating, so the unmute can fail; deleting the file regardless
        left the headset muted for good. Devices that did not take are adopted
        into ``_hushed`` instead: the rebuild hush that follows then sees them
        as already ours (not "muted by someone else") and its timer retries
        the unmute."""
        path = _hush_state_file()
        try:
            devices = json.loads(path.read_text())
        except FileNotFoundError:
            return
        except Exception:  # noqa: BLE001
            devices = []
        tools = self._hush_tools()
        if tools is None:
            return  # keep the file: a later start with pactl can still repair
        if not hasattr(self, "_hushed"):
            self._hushed, self._hush_timer = set(), None
        pending: set[str] = set()
        done: list[str] = []
        for dev in devices if isinstance(devices, list) else []:
            if not isinstance(dev, str) or not dev:
                continue
            try:
                # posix_spawn path (issue #123): absolute exe, close_fds=False.
                subprocess.run([tools[0], "set-sink-mute", dev, "0"],
                               capture_output=True, timeout=2, close_fds=False)
                state = subprocess.run([tools[0], "get-sink-mute", dev],
                                       capture_output=True, text=True, timeout=2,
                                       close_fds=False).stdout
                if "yes" in state or "no" not in state:
                    raise RuntimeError("still muted or sink absent")
                done.append(dev)
            except Exception:  # noqa: BLE001
                pending.add(dev)
                self.logger.warning("could not unmute %s left muted by a previous run; will retry", dev)
        if done:
            self.logger.info("recovered outputs left muted by a previous run: %s", ", ".join(done))
        if pending:
            self._hushed |= pending
            self._write_hush_state(self._hushed)
            loop = getattr(self, "_main_event_loop", None)
            if loop is not None:
                if getattr(self, "_hush_timer", None) is not None:
                    self._hush_timer.cancel()
                self._hush_timer = loop.call_later(self._REBUILD_HUSH_S, self._unhush_outputs)
            return
        self._write_hush_state(self._hushed)  # empty set removes the file

    def _hush_outputs_while_rebuilding(self, devices: set[str]) -> None:
        """Mute the output devices for the length of a chain rebuild.

        Tearing the loopbacks and filter chains down and building them again
        is not silent: for a few seconds every link is renegotiated and what
        reaches the device is bursts of crackle — on a Bluetooth headset, five
        seconds of it, on every daemon start and every device event. Nothing
        useful plays in that window, so the devices are muted for it and
        unmuted once it has settled. Only devices that were not already
        muted are touched, and only those are unmuted afterwards. A rebuild
        landing inside the window just extends it.
        """
        try:
            from arctis_sound_manager.sonar_to_pipewire import _load_channel_outputs
            devices = set(devices) | {v for v in _load_channel_outputs().values()
                                      if isinstance(v, str) and v}
        except Exception:  # noqa: BLE001
            pass
        devices.discard("")
        if not devices:
            return
        # Engines built without __init__ (tests, tooling) have no state yet.
        if not hasattr(self, "_hushed"):
            self._hushed, self._hush_timer = set(), None
        tools = self._hush_tools()
        if tools is None:
            return
        pactl = tools[0]
        newly: set[str] = set()
        # One-time repair (until the marker exists): 1.7.14 could leave an
        # output muted for good with no record of it — stopped by a package
        # upgrade inside a rebuild hush, its unmute died with the unit and its
        # second stop() pass deleted hush.json. WirePlumber then restores that
        # mute on every start, and the "muted by someone else" rule below kept
        # it forever. The 1.7.14 process is what runs during the upgrade, so
        # no later fix can stop it happening: the first rebuild of a newer
        # version adopts any muted output as ours, once.
        heal_legacy = not _legacy_mute_marker().exists()
        legacy_checked = False
        for dev in devices:
            if dev in self._hushed:
                continue
            try:
                muted = subprocess.run([pactl, "get-sink-mute", dev],
                                       capture_output=True, text=True, timeout=2,
                                       close_fds=False).stdout
                legacy_checked |= "yes" in muted or "no" in muted
                if "yes" in muted:
                    if heal_legacy:
                        self.logger.info("%s found muted at the first rebuild since 1.7.14: "
                                         "unmuting it once after the rebuild "
                                         "(mute left over by a 1.7.14 stop)", dev)
                        self._write_hush_state(self._hushed | newly | {dev})
                        newly.add(dev)
                    continue
                # Persist before muting: a kill in between must stay repairable.
                self._write_hush_state(self._hushed | newly | {dev})
                subprocess.run([pactl, "set-sink-mute", dev, "1"],
                               capture_output=True, timeout=2, close_fds=False)
                newly.add(dev)
            except Exception:  # noqa: BLE001 — a device we cannot mute plays the crackle
                continue
        if heal_legacy and legacy_checked:
            try:
                marker = _legacy_mute_marker()
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.touch()
            except Exception as exc:  # noqa: BLE001
                self.logger.debug("legacy mute marker not written: %r", exc)
        self._hushed |= newly
        # Only rewrite the record when this call muted something. With nothing
        # new, writing would shrink it: after a shutdown hush the devices are
        # muted by us but no longer in _hushed (handed to the timer), and an
        # empty write would delete the only recovery record.
        if newly:
            self._write_hush_state(self._hushed)
        if not self._hushed:
            return
        if self._hush_timer is not None:
            self._hush_timer.cancel()
        loop = self._main_event_loop
        if loop is None:
            self._unhush_outputs()
            return
        self._hush_timer = loop.call_later(self._REBUILD_HUSH_S, self._unhush_outputs)

    def _hush_outputs_for_shutdown(self) -> None:
        """Tearing the chain down on the way out crackles just like building
        it. This process will not be around to unmute, so the unmute is handed
        to a transient systemd user timer that fires after the window.

        It must NOT be a detached child (setsid/nohup): the unit runs with
        KillMode=control-group, so systemd kills every process of the cgroup
        when the daemon stops, the "sleep; unmute" shell included, and the
        headset stayed muted forever. systemd-run asks the user manager to
        start the job, so it lives outside the unit's cgroup. Two safety nets:
        the state file stays on disk (the next start's recovery unmutes), and
        if the timer cannot be created the devices are unmuted right away
        instead of being left muted. A rebuild hush still pending at stop is
        folded in (its devices are in ``_hushed``), so that case is covered
        too."""
        if not hasattr(self, "_hushed"):
            self._hushed, self._hush_timer = set(), None
        # stop() can run twice (SIGTERM handler + normal exit): the second
        # call would see our own mute as "muted by someone else" and must not
        # touch anything.
        if getattr(self, "_shutdown_hushed", False):
            return
        self._shutdown_hushed = True
        if self._hush_timer is not None:
            self._hush_timer.cancel()
            self._hush_timer = None
        if self._hush_tools(need_systemd_run=True) is None:
            return  # cannot schedule the unmute: do not mute at all
        try:
            devices = {device_state.get_physical_out_game(),
                       device_state.get_physical_out_chat()}
        except Exception:  # noqa: BLE001
            devices = set()
        self._hush_outputs_while_rebuilding(devices)
        hushed, self._hushed = self._hushed, set()
        if self._hush_timer is not None:
            self._hush_timer.cancel()
            self._hush_timer = None
        if not hushed:
            return
        tools = self._hush_tools(need_systemd_run=True)
        if tools is None:
            return
        pactl, sysrun = tools
        sh = shutil.which("sh") or "/bin/sh"
        state = _hush_state_file()
        cmds = "; ".join(f"{shlex.quote(pactl)} set-sink-mute {shlex.quote(dev)} 0"
                         for dev in sorted(hushed))
        # Drop the state file only if it is still the one this run wrote: a
        # daemon started meanwhile owns its own (newer) state.
        mine = shlex.quote(json.dumps(sorted(hushed)))
        sq = shlex.quote(str(state))
        script = f'{cmds}; [ "$(cat {sq} 2>/dev/null)" = {mine} ] && rm -f {sq}; true'
        try:
            # Absolute exe + close_fds=False keeps this on the posix_spawn
            # path (issue #123). systemd-run returns as soon as the timer is
            # queued, so waiting for it is cheap.
            res = subprocess.run(
                [sysrun, "--user", "--quiet", "--collect",
                 # Default AccuracySec=1min lets systemd coalesce the timer
                 # far past the 3 s window (seen: 7-20 s muted).
                 "--timer-property=AccuracySec=100ms",
                 f"--on-active={self._REBUILD_HUSH_S:g}", sh, "-c", script],
                capture_output=True, timeout=2, close_fds=False)
            if getattr(res, "returncode", 0) != 0:
                raise RuntimeError(f"systemd-run exited {res.returncode}")
        except Exception:  # noqa: BLE001
            self.logger.warning("could not schedule the unmute of %s; unmuting now",
                                ", ".join(sorted(hushed)))
            failed = set()
            for dev in sorted(hushed):
                try:
                    subprocess.run([pactl, "set-sink-mute", dev, "0"],
                                   capture_output=True, timeout=2, close_fds=False)
                except Exception:  # noqa: BLE001
                    failed.add(dev)
            # Anything still muted stays in the state file for the next start.
            self._write_hush_state(failed)

    def _unhush_outputs(self) -> None:
        self._hush_timer = None
        hushed, self._hushed = getattr(self, "_hushed", set()), set()
        tools = self._hush_tools() if hushed else None
        failed: set[str] = set()
        for dev in hushed:
            try:
                if tools is None:
                    raise RuntimeError("pactl missing")
                subprocess.run([tools[0], "set-sink-mute", dev, "0"],
                               capture_output=True, timeout=2, close_fds=False)
            except Exception:  # noqa: BLE001
                failed.add(dev)
                self.logger.warning("could not unmute %s after the rebuild", dev)
        # A device that would not unmute stays recorded: the next start repairs it.
        self._write_hush_state(failed)
        if hushed:
            self.logger.info("chain rebuilt — outputs unmuted: %s", ", ".join(sorted(hushed)))

    def _queue_volume_restore(self, channels) -> None:
        """Mark *channels* as needing their persisted volume re-asserted.

        The pw-loopback sink for a freshly (re)created channel is not in the
        graph immediately, so we cannot set its volume here; instead we record
        it and let the watchdog apply the saved level once the sink appears
        (issue #134). Channels with no saved volume are still queued — the
        restore pass simply no-ops them, which is cheaper than filtering here.
        """
        for channel in channels:
            self._volume_restore_pending[channel] = self._VOLUME_RESTORE_TICKS

    # Ticks the watchdog keeps retrying a channel's volume restore before giving
    # up. At the 5 s watchdog cadence this is a ~30 s window, comfortably longer
    # than the moment a pw-loopback sink takes to appear after being spawned.
    _VOLUME_RESTORE_TICKS: int = 6

    def _process_volume_restore(self) -> None:
        """Drain :attr:`_volume_restore_pending` — one watchdog tick's worth.

        Applies each queued channel's saved volume; keeps the ones whose sink is
        still absent (decrementing their retry budget) and drops the rest.
        """
        if not self._volume_restore_pending:
            return
        pending = list(self._volume_restore_pending)
        still = self._restore_channel_volumes(pending)
        for channel in pending:
            if channel in still:
                self._volume_restore_pending[channel] -= 1
                if self._volume_restore_pending[channel] <= 0:
                    del self._volume_restore_pending[channel]
            else:
                del self._volume_restore_pending[channel]

    @staticmethod
    def _channel_destination(channel: str, data: list | None = None) -> str:
        """The output *channel* should reach (the user's choice, else the
        headset), or '' when it cannot be resolved."""
        try:
            from arctis_sound_manager.sonar_to_pipewire import channel_destination
            return channel_destination(channel, data)
        except Exception:  # noqa: BLE001 — the caller falls back to the headset
            return ""

    def retarget_simple_loopbacks(self, data: list | None = None) -> list:
        """Aim the simple-mode loopbacks at each channel's current output.

        In Sonar mode the loopbacks feed the EQs and the hops below them follow
        the user's choice. In simple mode the loopback is the last hop, so its
        remembered target is what has to follow: a new choice in the GUI, a
        chosen device unplugged (back to the headset) or plugged in again
        (#483). Without the fallback the watchdog would read a missing device
        as a dead filter-chain. Only the stored target changes here; the
        caller links. Returns the specs that changed.
        """
        changed = []
        for channel, spec in self.loopback_manager.specs().items():
            if not spec.target or spec.target.startswith("effect_input."):
                continue  # Sonar: routed below its EQ
            target = self._channel_destination(channel, data)
            if target and target != spec.target:
                self.logger.info("channel '%s': output %s -> %s",
                                 channel, spec.target, target)
                spec.target = target
                changed.append(spec)
        return changed

    def _link_loopbacks(self, specs, attempts: int = 6, delay: float = 0.2) -> None:
        """Establish the ASM-owned playback→EQ links for *specs* (issue #100).

        The loopbacks run with ``node.autoconnect=false``, so WirePlumber never
        links them and nothing gets routed until ASM creates the links. The
        ``pw-loopback`` nodes appear in the graph a short moment after their
        processes are spawned, so we retry briefly until each links (or give up
        and leave it to the watchdog, which owns these links durably). This just
        avoids a ~5 s silence between plugging the headset in and the first
        watchdog tick.

        Best-effort and synchronous: callers reach this off the asyncio event
        loop (daemon start, or the D-Bus reload/recreate handlers dispatched via
        run_in_executor), so the short sleeps here never stall the loop.
        """
        from arctis_sound_manager.pw_utils import ensure_loopback_link
        pending = {s.playback_name: s.target for s in specs if getattr(s, "target", None)}
        for _ in range(max(1, attempts)):
            if not pending:
                break
            for pb_name, target in list(pending.items()):
                try:
                    if ensure_loopback_link(pb_name, target):
                        pending.pop(pb_name, None)
                except Exception:
                    pass
            if pending:
                time.sleep(delay)
        if pending:
            self.logger.info(
                "_link_loopbacks: %d loopback(s) not linkable yet, leaving to "
                "watchdog: %s", len(pending), list(pending),
            )

    def _claim_default_source(self) -> None:
        """Make the Sonar Micro EQ the system's default input — if it carries a mic.

        This used to fire unconditionally at every device init, and that is how
        a machine ends up with a microphone that records nothing: the micro EQ
        chain is only a microphone once ASM has linked one into it, and there
        are two ordinary cases where it hasn't.

        - ``micro_input_source`` is ``"__manual__"``: the user routes the chain
          themselves, so ASM has no business deciding what the default input is
          either — taking it over contradicts the very setting that told us to
          keep our hands off.
        - The configured source is not in the graph (unplugged, or a name that
          no longer resolves): the chain is fed by nothing, and pointing the
          default input at it makes every app pick a silent mic.

        In both cases the default input is left exactly where the user (or
        WirePlumber) put it, and a later device init retries — by then the
        chain usually has its source and the takeover is correct.
        """
        from arctis_sound_manager.sonar_to_pipewire import resolve_micro_input_source

        try:
            source = resolve_micro_input_source()
        except Exception as exc:
            self.logger.warning("Could not resolve the micro EQ input source: %r", exc)
            return

        if not source:
            self.logger.info(
                "Leaving the default input alone: nothing is feeding %s "
                "(manual routing, or no microphone attached)",
                self._MICRO_CAPTURE_OUT,
            )
            return
        if not self.pa_audio_manager.has_source(source):
            self.logger.info(
                "Leaving the default input alone: '%s' feeds %s but is not in "
                "the graph", source, self._MICRO_CAPTURE_OUT,
            )
            return

        self.pa_audio_manager.set_default_source(self._MICRO_CAPTURE_OUT)

    _MICRO_CAPTURE_OUT = "effect_output.sonar-micro-eq"

    def recreate_loopbacks(self) -> None:
        """Public entry point called by the D-Bus ``RecreateLoopbacks`` method.

        Re-reads the EQ mode from disk so mode switches (Sonar ↔ simple) are
        picked up, then recreates all loopbacks.  Wrapped in try/except so a
        failure never crashes the daemon.

        Debounced: if filter-chain.service keeps crashing and restarting (which
        destroys then recreates the Sonar EQ nodes every few seconds), this
        method would otherwise be called on every loopback exit, causing a
        recreation storm.  Calls within _RECREATE_DEBOUNCE_S of the previous
        call are dropped and logged at DEBUG level.
        """
        now = time.monotonic()
        elapsed = now - self._last_recreate_loopbacks
        if elapsed < self._RECREATE_DEBOUNCE_S:
            self.logger.debug(
                "recreate_loopbacks: debounced (%.1f s since last call, min %.1f s)",
                elapsed, self._RECREATE_DEBOUNCE_S,
            )
            return
        self._last_recreate_loopbacks = now
        self.logger.info("recreate_loopbacks: requested via D-Bus")
        try:
            self.setup_loopbacks()
        except Exception as exc:
            self.logger.error("recreate_loopbacks: unexpected error: %r", exc)

    _RECREATE_DEBOUNCE_S = 5.0

    @staticmethod
    def _snapshot_sink_streams(sink_names: list[str]) -> dict[str, list[int]]:
        """Return the sink-input indexes currently playing on each named sink.

        A recreated loopback gets a brand new node id.  Streams that were
        moved onto it (target.object=<old id>) are orphaned and fall back to
        the default sink or go silent (#304), so we remember who was there.
        """
        found: dict[str, list[int]] = {}
        try:
            import pulsectl
            with pulsectl.Pulse("asm-sink-snapshot") as pulse:
                by_index = {s.index: s.name for s in pulse.sink_list()}
                for si in pulse.sink_input_list():
                    name = by_index.get(si.sink)
                    if name in sink_names:
                        found.setdefault(name, []).append(si.index)
        except Exception as exc:
            logging.getLogger(__name__).debug("snapshot_sink_streams failed: %r", exc)
        return found

    def _restore_sink_streams(self, snapshot: dict[str, list[int]], timeout_s: float = 4.0) -> None:
        """Move the snapshotted streams back onto their recreated sink (#304)."""
        if not snapshot:
            return
        try:
            import pulsectl
            with pulsectl.Pulse("asm-sink-restore") as pulse:
                for sink_name, indexes in snapshot.items():
                    deadline = time.monotonic() + timeout_s
                    target = None
                    while time.monotonic() < deadline:
                        target = next((s for s in pulse.sink_list() if s.name == sink_name), None)
                        if target is not None:
                            break
                        time.sleep(0.2)
                    if target is None:
                        self.logger.warning(
                            "restore_sink_streams: sink %r did not reappear", sink_name)
                        continue
                    live = {si.index: si for si in pulse.sink_input_list()}
                    for idx in indexes:
                        si = live.get(idx)
                        if si is None or si.sink == target.index:
                            continue
                        try:
                            pulse.sink_input_move(idx, target.index)
                            self.logger.info(
                                "restore_sink_streams: stream %d moved back to %r",
                                idx, sink_name)
                        except Exception as exc:
                            self.logger.warning(
                                "restore_sink_streams: move of %d failed: %r", idx, exc)
        except Exception as exc:
            self.logger.warning("restore_sink_streams failed: %r", exc)

    def apply_output_balance(self, current: tuple[float, float] | None = None) -> bool:
        """Put the saved left/right levels on the headset's output sink(s).

        With the option off this evens the sides out, so turning it off
        actually restores the balance. *current* is the balance the sinks were
        set to before a setting changed (see output_balance.apply). Returns
        True when a volume changed.
        """
        from arctis_sound_manager import output_balance
        if not device_state.is_device_set():
            return False
        sinks = {name for name in (device_state.get_physical_out_game(),
                                   device_state.get_physical_out_chat()) if name}
        if not sinks:
            return False
        try:
            import pulsectl
            # Runs from the D-Bus thread and the watchdog's executor: the shared
            # connection is held under a lock, and reused rather than reopened
            # on every watchdog tick (#469).
            from arctis_sound_manager import shared_pulse
            with shared_pulse.connection() as pulse:
                return output_balance.apply(pulse, sinks,
                                            output_balance.levels(self.general_settings),
                                            current)
        except Exception as exc:  # noqa: BLE001 — a sink mid-recreation, retried next tick
            self.logger.debug("apply_output_balance failed: %r", exc)
            return False

    def _repair_sonar_configs(self) -> None:
        """Write the Sonar-only confs a switch to Sonar needs, here in the daemon.

        check_and_fix_stale_configs() writes the Spatial Audio chains (HeSuVi,
        and Media's own …-hesuvi-media since #169) only in Sonar mode and only
        in a process that has the device registered. The daemon ran it at
        connect time alone, so a daemon that connected in Custom mode never
        wrote them, and the GUI that flips the mode cannot: Media's EQ was then
        linked into a surround node that did not exist, and Media went silent
        in Sonar until the next replug. The GUI calls recreate_loopbacks_game_
        media right after the switch, so this is the first place the daemon
        learns of it.
        """
        try:
            from arctis_sound_manager.sonar_to_pipewire import check_and_fix_stale_configs
            fixed, needs_pw_restart = check_and_fix_stale_configs()
            if not fixed:
                return
            from arctis_sound_manager import service_control as sc
            # The filter-chain restart is forced either way: the GUI restarted
            # it a moment ago, before these confs existed, and the debounce
            # would count that as enough.
            if needs_pw_restart:
                self.logger.info("Sonar mode: stale PipeWire configs migrated — restarting PipeWire")
                sc.restart("pipewire", "wireplumber", "pipewire-pulse", timeout=20)
                sc.restart("filter-chain", timeout=20, force=True)
            else:
                self.logger.info("Sonar mode: Sonar configs written — restarting filter-chain")
                sc.restart("filter-chain", timeout=15, force=True)
            # The caller links the Game/Media loopbacks into their EQ nodes
            # right after this; the restart has just taken those nodes down.
            self._wait_for_nodes(("effect_input.sonar-game-eq", "effect_input.sonar-media-eq"))
        except Exception as exc:  # noqa: BLE001 — never block the loopback rebuild
            self.logger.warning("Sonar config repair failed: %r", exc)

    def _wait_for_nodes(self, names: tuple[str, ...], timeout_s: float = 8.0) -> bool:
        """Poll until every node in *names* is in the graph, or *timeout_s*."""
        from arctis_sound_manager.pw_utils import pw_node_exists
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if all(pw_node_exists(name) for name in names):
                return True
            time.sleep(0.15)
        self.logger.warning("Nodes still missing after %.0f s: %s", timeout_s, ", ".join(names))
        return False

    def apply_spatial_audio(self) -> None:
        """Regenerate the HeSuVi chains from saved Spatial Audio JSON and, if a
        conf changed, restart the filter-chain so PipeWire applies it (#169).

        The GUI can't do this itself: its process has no device registered, so
        ``generate_hesuvi_conf()`` no-ops there — moving an Immersion/Distance
        slider only rewrites sonar_spatial_audio*.json. This daemon-side call
        (device attached) rebuilds the on-disk conf(s) and, only when something
        actually changed, restarts the ``filter-chain`` service to reload them.
        Runs off the D-Bus event loop (blocking restart). No-op when no device
        is attached or when the confs already match the JSON.
        """
        if not device_state.is_device_set():
            return
        if not self._spatial_apply_lock.acquire(blocking=False):
            # An apply is already restarting the filter-chain; it will pick up
            # the latest conf (regenerated from the newest JSON). Drop this one.
            self.logger.debug("apply_spatial_audio: already in flight — skipping")
            return
        try:
            from arctis_sound_manager.sonar_to_pipewire import apply_spatial_audio_change
            # Regenerates the HeSuVi confs and, only if one changed, restarts the
            # filter-chain (quiesced/#100-safe) and re-owns the links. All the
            # filter-chain knowledge (quiesce, crash-loop → safe mode) lives in
            # that helper, alongside apply_hrir_choice's identical restart path.
            if apply_spatial_audio_change():
                self.logger.info("Spatial Audio changed — filter-chain restarted to apply (#169)")
            else:
                # A plain on/off toggle changes no conf, only where each EQ's
                # output is linked. The GUI moves that link itself, but its
                # process has no device registered: "off" resolves to the
                # stereo downmix only once the physical output is known, so
                # there it linked nothing and the switch took effect only when
                # the watchdog came round, up to ~10 s later. Here it is known.
                from arctis_sound_manager.sonar_to_pipewire import ensure_spatial_eq_links
                ensure_spatial_eq_links()
        except Exception as exc:
            self.logger.warning("apply_spatial_audio failed: %r", exc)
        finally:
            self._spatial_apply_lock.release()

    def apply_streamer_mode(self) -> None:
        """Make the live graph match the ``streamer_mode`` setting.

        ON: write ``sonar-stream-mix.conf`` and restart the filter-chain once
        so PipeWire loads it, then link the five sources in and push the saved
        volumes/mutes. OFF: remove the conf and restart once so the node goes
        away. When the conf already matches the setting (a repeated call, or
        the start-up pass beat us to it) nothing is restarted. Runs off the
        D-Bus loop (blocking restart); never restarts pipewire itself.
        """
        if not self._streamer_apply_lock.acquire(blocking=False):
            self.logger.debug("apply_streamer_mode: already in flight — skipping")
            return
        try:
            from arctis_sound_manager.sonar_to_pipewire import (
                _restart_filter_chain, sync_stream_mix_conf)
            enabled = bool(GeneralSettings.read_from_file().streamer_mode)
            changed = sync_stream_mix_conf(enabled)
            if changed:
                self.logger.info(
                    "Streamer mode %s — restarting filter-chain to %s the stream mix",
                    "on" if enabled else "off", "load" if enabled else "unload")
                _restart_filter_chain()
            if enabled:
                self._link_stream_mix_when_up()
        except Exception as exc:
            self.logger.warning("apply_streamer_mode failed: %r", exc)
        finally:
            self._streamer_apply_lock.release()

    def _link_stream_mix_when_up(self, timeout_s: float = 15.0) -> bool:
        """Wait for the stream-mix node, then link its sources and set its gains.

        The node comes back from a filter-chain restart with the conf's initial
        gains and nothing linked into it; the watchdog would heal both on its
        next tick, this just makes the toggle responsive.
        """
        from arctis_sound_manager.pw_utils import pw_node_exists
        from arctis_sound_manager.sonar_to_pipewire import (
            ensure_micro_capture_link, ensure_physical_output_links, ensure_spatial_eq_links,
            ensure_stream_mix_links, spatial_channels)
        from arctis_sound_manager.stream_mix import (
            STREAM_MIX_INPUT_NODE, apply_stream_mix)

        deadline = time.monotonic() + timeout_s
        while not pw_node_exists(STREAM_MIX_INPUT_NODE):
            if time.monotonic() >= deadline:
                self.logger.warning(
                    "apply_streamer_mode: %s did not appear within %.0fs",
                    STREAM_MIX_INPUT_NODE, timeout_s)
                return False
            time.sleep(0.5)
        # The restart also recreated every other chain: re-own their links too,
        # as apply_spatial_audio_change does (the watchdog covers stragglers).
        ensure_spatial_eq_links(spatial_channels())
        ensure_physical_output_links()
        ensure_micro_capture_link()
        ensure_stream_mix_links()
        return apply_stream_mix()

    def regenerate_hesuvi(self) -> bool:
        """Rewrite the HeSuVi conf(s) from their saved state, without restarting.

        Issue #237: an Apply-All (profile switch, or the Boost slider — which
        also goes through _ApplyAllWorker) already restarts filter-chain itself
        right after writing the EQ confs. Calling apply_spatial_audio() here
        too would restart it a second time, racing that first restart. This
        just rewrites the on-disk HeSuVi conf(s) (picking up the new Volume
        Boost) so the caller's own restart reloads them fresh — reusing
        regenerate_hesuvi_if_changed(), the same regen-without-restart half
        apply_spatial_audio_change() already builds on.

        No-op when no device is attached. Returns whether anything changed
        (informational only — the caller restarts unconditionally either way).
        """
        if not device_state.is_device_set():
            return False
        try:
            from arctis_sound_manager.sonar_to_pipewire import regenerate_hesuvi_if_changed
            return regenerate_hesuvi_if_changed()
        except Exception as exc:
            self.logger.warning("regenerate_hesuvi failed: %r", exc)
            return False
