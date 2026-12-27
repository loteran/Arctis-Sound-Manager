# Copyright (C) 2022 Giacomo Furlan (elegos) — original work
# Copyright (C) 2026 loteran — modifications
# SPDX-License-Identifier: GPL-3.0-or-later

"""Loopback watchdog: the periodic task that keeps the virtual sinks, loopbacks
and physical-node links healthy while the daemon runs (link repair, idle
detection, mic rediscovery, per-hop enforcement). Split out of core.py, where
it was ~1000 lines of the engine class; the methods are unchanged and are
mixed back into CoreEngine.
"""

import asyncio
import functools
import time
from arctis_sound_manager import device_state
from arctis_sound_manager.loopback_manager import current_pipewire_socket_signature
from arctis_sound_manager.settings import GeneralSettings


class WatchdogMixin:
    async def _safe_audio_health_tick(self, ok: bool, graph: list | None = None) -> None:
        """Run the audio-health tracking; never let it break the watchdog."""
        try:
            await self._audio_health_tick(ok, graph)
        except Exception:
            self.logger.debug("_audio_health_tick(%s) failed", ok, exc_info=True)

    async def _loopback_watchdog(self) -> None:
        """Periodically check for dead or mislinked loopback processes.

        Runs as an asyncio ``Task`` alongside ``core_loop``.  Every 5 seconds,
        if a device is currently connected (``device_state.is_device_set()``),
        performs three checks in order:

        0. **Socket change detection** — compares the current PipeWire socket
           path to the one seen on the previous tick.  If it differs (e.g.
           Gamescope / Steam Game Mode session switch under Distrobox), all
           loopbacks are recreated immediately and the rest of the tick is
           skipped so they have one full cycle to bind to the new socket.
        1. **Dead-process pass** — calls :meth:`LoopbackManager.restart_dead`
           to revive any crashed ``pw-loopback`` processes.
        2. **Link-enforcement pass** — for every loopback that was *not* just
           restarted and is still running, calls
           :func:`~arctis_sound_manager.pw_utils.ensure_loopback_link` to make
           sure the playback node is linked, channel-for-channel, to its EQ
           target.  Because the loopbacks run with ``node.autoconnect=false``
           (issue #100), WirePlumber never links or moves them: ASM owns the
           links.  A loopback can therefore only be *correctly linked* or
           *not-yet-linked* — never "mislinked to a physical DAC" — so no
           competing output device (a second USB DAC, the default sink, …) can
           ever steal it, and there is no WirePlumber tug-of-war to fight.  When
           the link cannot be established the loopback is treated as an orphan:
           it is given ``_ORPHAN_GRACE_TICKS`` consecutive failing ticks (15 s at
           the default interval) before action, because a one-tick failure is a
           normal transient (e.g. the surround chain rebuilding when Spatial
           Audio toggles).  After the grace period, if the target EQ node is
           absent the filter-chain is assumed dead and
           :func:`~arctis_sound_manager.sonar_to_pipewire.ensure_filter_chain_healthy`
           is called instead of a pointless recreate; otherwise the loopback is
           recreated.

        **Anti-flapping guard** — a recreate is still a heavyweight action, so
        the watchdog tracks recent interventions per channel and applies an
        exponential-backoff cooldown when a channel is recreated too often.
        During cooldown the channel is skipped entirely (no restart, no
        recreate).  A muted-but-stable loopback is less disruptive than constant
        cuts.

        The coroutine exits cleanly when ``self._stopping`` is set (by
        :meth:`stop`) or when the task is cancelled (by the daemon shutdown
        handler).  Errors are always caught and logged — this coroutine must
        never crash the daemon.
        """
        from arctis_sound_manager.pw_utils import ensure_loopback_link, pw_dump_or_none
        from arctis_sound_manager import idle_detect

        _WATCHDOG_INTERVAL: float = 5.0
        # Number of consecutive ticks a loopback may be None-linked before we
        # treat it as a permanent orphan and recreate it.  One tick = 5 s, so
        # 3 ticks = 15 s of grace before action.  Transient None states (one
        # PipeWire graph cycle) are ignored entirely.
        # A loopback that cannot be linked to its EQ target is treated the same
        # way: with node.autoconnect=false (issue #100) an unlinked loopback is
        # the only failure mode, and a single failing tick is a normal transient
        # (e.g. the Sonar EQ → HeSuVi surround chain being rebuilt on a Spatial
        # Audio toggle), so it must NOT trigger a recreate that would itself
        # churn the graph and silence the channel.
        _ORPHAN_GRACE_TICKS: int = 3
        # Consecutive permission refusals before a channel's EQ node is
        # degraded to a pickable Audio/Sink (#203). Deliberately longer than
        # the orphan grace: grant_link_permissions() retries on its own
        # schedule, and the class change is visible to the user, so it must be
        # the answer to a settled state and not to one bad tick.
        _PERM_FALLBACK_TICKS: int = 6

        # ── Anti-flapping constants ───────────────────────────────────────────
        # Threshold: how many interventions (restart OR recreate) within the
        # observation window trigger a cooldown.
        _FLAP_THRESHOLD: int = 3
        # Rolling window for counting recent interventions (seconds).
        # Correctif 3 (issue #88): raised from 30 → 60 s so that 3 orphan
        # recreations spaced ~15-16 s apart (3 ticks × 5 s grace + overhead)
        # all fall within the window and correctly trigger the cooldown.
        # At 30 s only 2 of those recreations would fit, never reaching the
        # threshold of 3 and letting the recreate loop run indefinitely.
        _FLAP_WINDOW: float = 60.0
        # First cooldown applied when flapping is detected (seconds).
        _COOLDOWN_BASE: float = 60.0
        # Maximum cooldown; repeated flapping doubles up to this cap (seconds).
        _COOLDOWN_MAX: float = 300.0

        # ── Per-channel state ─────────────────────────────────────────────────
        # Per-channel count of consecutive ticks where the loopback could not be
        # linked to its EQ target.  Reset to 0 as soon as the link succeeds or
        # the loopback is restarted.
        _none_ticks: dict[str, int] = {}
        # Channels whose links PipeWire is refusing on permissions, and for
        # which the explanation has already been logged. Without this the line
        # would repeat every tick for as long as the condition lasts.
        _perm_denied_logged: set[str] = set()
        _perm_denied_ticks: dict[str, int] = {}
        # Timestamps of recent interventions per channel (monotonic clock).
        _flap_history: dict[str, list[float]] = {}
        # Monotonic timestamp past which the channel is in cooldown.
        _cooldown_until: dict[str, float] = {}
        # Current cooldown duration per channel (doubles on each new flap event,
        # capped at _COOLDOWN_MAX; resets toward base after the channel is healthy).
        _cooldown_dur: dict[str, float] = {}
        # Whether we have already emitted the "skipping (in cooldown)" log line
        # for the current cooldown period (avoid per-tick log spam).
        _cooldown_logged: dict[str, bool] = {}

        # ── Target-absent tracking (issue #88 Correctif 3) ───────────────────
        # Per-channel count of consecutive ticks where the loopback is orphaned
        # AND the expected target EQ node (e.g. effect_input.sonar-game-eq) is
        # absent from the PipeWire graph (= filter-chain is dead/crash-looping).
        # Recreating an orphan when the target doesn't exist is pointless; after
        # enough such ticks we call ensure_filter_chain_healthy() instead.
        _target_absent_ticks: dict[str, int] = {}
        # How many consecutive "orphan + target absent" ticks before we escalate
        # to ensure_filter_chain_healthy().  Each tick = _WATCHDOG_INTERVAL s.
        _TARGET_ABSENT_TICKS: int = 3

        # ── PipeWire socket tracking (issue #90) ─────────────────────────────
        # Last-known PipeWire socket path seen by the watchdog.  ``None`` means
        # "not yet initialised" (first tick with a device present).  Changes in
        # this value indicate a session switch (e.g. Gamescope / Steam Game Mode
        # under Distrobox) that requires all loopbacks to be recreated so they
        # reconnect to the new socket rather than hanging on the stale one.
        _pw_socket_sig: str | None = None

        # ── Device-session tracking ──────────────────────────────────────────
        # All the anti-flap bookkeeping above is keyed by channel *name*, but a
        # channel name outlives the process it describes: teardown/attach
        # replaces every pw-loopback while "game"/"chat"/"media" stay the same
        # strings. A channel that flapped just before the headset was switched
        # off would therefore stay in cooldown after it came back — skipped by
        # both restart_dead() and the link pass for up to _COOLDOWN_MAX, with
        # nothing in the logs to suggest the device underneath had changed.
        # CoreEngine bumps _device_session_id whenever it rebuilds the loopback
        # set; a change here means the previous session's history describes
        # processes that no longer exist.
        _session_seen: int | None = None

        # ── Last-hop enforcement failures ────────────────────────────────────
        # The loopback→EQ pass has a grace period and escalates to
        # recreate()/ensure_filter_chain_healthy(). The three "last hop" passes
        # (spatial EQ, physical output, micro capture) had nothing: they logged
        # and retried forever, with no counter and no ceiling, so sustained
        # trouble had no fallback at all. Count consecutive failures per hop and
        # escalate once, then reset so escalation cannot loop.
        _hop_fail_ticks: dict[str, int] = {}
        _HOP_FAIL_TICKS: int = 6  # ~30 s at the 5 s watchdog cadence
        # Node id of the Streamer mode mix last seen with its gains applied.
        _stream_mix_node_id: int | None = None

        # ── #180 idle detection (observation only — B1) ──────────────────────
        # Logs what a whole-graph idle/active detector would decide, without
        # acting on it: no link is cut yet. This is step one of restoring the
        # headset's auto-off timer without reintroducing #223/#230 — see the
        # 2026-09 pw_quirks/no-suspend saga notes. Reset alongside the other
        # per-session state below: a new device session's graph starts fresh,
        # it did not inherit idle time from whatever existed before it.
        _idle_tracker = self._idle_tracker = idle_detect.IdleTracker()
        _idle_disarmed_logged = False

        from arctis_sound_manager.bt_reconnect import BluetoothReconnector
        from arctis_sound_manager.pw_utils import pw_dump_or_none, pw_node_exists
        from arctis_sound_manager.sonar_to_pipewire import _load_channel_outputs
        _bt_reconnect = BluetoothReconnector()

        try:
            while not self._stopping:
                await asyncio.sleep(_WATCHDOG_INTERVAL)
                if self._stopping:
                    break
                if not device_state.is_device_set():
                    # No device — no loopbacks to watch.
                    continue

                now = time.monotonic()

                # A Bluetooth output that dropped out of the graph while BlueZ
                # still has it paired is asked back, so a channel routed to
                # earbuds does not sit on the headset until the user notices
                # and reconnects by hand.
                try:
                    # One dump per tick however many Bluetooth outputs are
                    # saved (it used to be one per node), and none at all when
                    # there are none.
                    _bt_snap: list = []

                    def _bt_node_exists(n: str) -> bool:
                        if not _bt_snap:
                            _bt_snap.append(pw_dump_or_none())
                        # Unreadable graph: say "present", never "gone", so a
                        # failed dump cannot trigger a reconnect attempt.
                        return True if _bt_snap[0] is None else pw_node_exists(n, _bt_snap[0])

                    _bt_reconnect.tick(_load_channel_outputs(), _bt_node_exists, now)
                except Exception:  # noqa: BLE001 — never let this stop the watchdog
                    self.logger.debug("bluetooth reconnect tick failed", exc_info=True)

                # New device session → the anti-flap history describes processes
                # that no longer exist. Drop it, so a channel that was cooling
                # down before the headset went away starts clean now that it has
                # been rebuilt. This only fires on an actual rebuild of the
                # loopback set, never per tick, so flapping *within* a session
                # still backs off exactly as before (issue #90).
                _session_now = self._device_session_id
                if _session_seen is None:
                    _session_seen = _session_now
                elif _session_now != _session_seen:
                    _session_seen = _session_now
                    if _cooldown_until or _flap_history or _none_ticks:
                        self.logger.info(
                            "_loopback_watchdog: new device session (#%d) — clearing "
                            "anti-flap state from the previous one (was cooling: %s)",
                            _session_now, sorted(_cooldown_until) or "none",
                        )
                    _none_ticks.clear()
                    _flap_history.clear()
                    _cooldown_until.clear()
                    _cooldown_dur.clear()
                    _cooldown_logged.clear()
                    _target_absent_ticks.clear()
                    _idle_tracker = self._idle_tracker = idle_detect.IdleTracker()
                    _idle_disarmed_logged = False

                # Channels currently in cooldown — passed to restart_dead so that
                # a dead process in cooldown is NOT revived this tick.
                cooled_channels: set[str] = {
                    ch for ch, until in _cooldown_until.items() if now < until
                }

                # Set by any pass that rebuilds a loopback sink this tick.
                # Rebuilding one destroys the sink the user's apps were pinned
                # to, so their routing overrides must be replayed; a single pass
                # restores every pin, hence one flag drained once per tick
                # rather than a call per channel.
                _overrides_needed = False

                def _record_intervention(channel: str) -> None:
                    """Record one intervention, purge stale history, trigger cooldown if flapping."""
                    history = _flap_history.setdefault(channel, [])
                    history.append(now)
                    # Purge entries older than the observation window.
                    cutoff = now - _FLAP_WINDOW
                    _flap_history[channel] = [t for t in history if t >= cutoff]
                    if len(_flap_history[channel]) >= _FLAP_THRESHOLD:
                        dur = _cooldown_dur.get(channel, _COOLDOWN_BASE)
                        _cooldown_until[channel] = now + dur
                        # Double the duration for the next flap event (exponential
                        # backoff), capped at _COOLDOWN_MAX.
                        _cooldown_dur[channel] = min(dur * 2.0, _COOLDOWN_MAX)
                        self.logger.warning(
                            "_loopback_watchdog: loopback '%s' flapping "
                            "(%d recreations/%ds) — backing off for %ds; "
                            "audio for this channel may be degraded but stable",
                            channel,
                            len(_flap_history[channel]),
                            int(_FLAP_WINDOW),
                            int(dur),
                        )
                        # Clear history so the window starts fresh after cooldown.
                        _flap_history[channel] = []
                        _cooldown_logged[channel] = False

                # Channels that have exited their cooldown since the last tick:
                # gradually reset their cooldown duration back toward base so a
                # channel that was flapping but became healthy doesn't stay at a
                # high backoff forever.
                for ch in list(_cooldown_until.keys()):
                    if now >= _cooldown_until[ch]:
                        # Cooldown expired — halve the duration back toward base
                        # (but keep the key so the next flap doesn't restart cold).
                        current = _cooldown_dur.get(ch, _COOLDOWN_BASE)
                        _cooldown_dur[ch] = max(current / 2.0, _COOLDOWN_BASE)

                # ── PipeWire socket change detection (issue #90) ──────────────
                # Under Gamescope / Steam Game Mode with Distrobox, the PipeWire
                # socket can change when the session switches (e.g. Desktop ↔
                # Game Mode).  pw-loopback processes that were spawned against the
                # old socket stop routing audio until they are restarted against
                # the new one.  We detect this by comparing the current socket
                # signature to the one seen on the previous tick; when it changes
                # we recreate all loopbacks immediately and skip the rest of this
                # tick so they get one full cycle to bind.
                try:
                    _new_sig = current_pipewire_socket_signature()
                    if _pw_socket_sig is None:
                        # First tick with a device present — establish the
                        # baseline without triggering a recreate (the socket
                        # hasn't *changed* yet relative to any prior state).
                        _pw_socket_sig = _new_sig
                    elif _new_sig != _pw_socket_sig:
                        _old_sig = _pw_socket_sig
                        _pw_socket_sig = _new_sig
                        self.logger.warning(
                            "_loopback_watchdog: PipeWire socket changed "
                            "(%r → %r) — recreating all loopbacks to rebind "
                            "to new socket",
                            _old_sig, _new_sig,
                        )
                        _specs = list(self.loopback_manager.specs().values())
                        self.loopback_manager.recreate_all(_specs)
                        # Recreated sinks come up at 100%; queue their saved
                        # levels for the next tick (issue #134).
                        self._queue_volume_restore(s.channel for s in _specs)
                        # Skip dead/mislink passes this tick: give the new
                        # loopbacks one watchdog cycle to bind before we inspect
                        # them (avoids immediate false-positive orphan/mislink).
                        continue
                except Exception as exc:
                    self.logger.error(
                        "_loopback_watchdog: error checking PipeWire socket "
                        "signature: %r", exc,
                    )

                try:
                    restarted = self.loopback_manager.restart_dead(
                        skip_channels=cooled_channels if cooled_channels else None
                    )
                    if restarted:
                        self.logger.warning(
                            "_loopback_watchdog: restarted dead loopback(s): %s",
                            restarted,
                        )
                        for ch in restarted:
                            _none_ticks.pop(ch, None)
                            _record_intervention(ch)
                            # A revived loopback comes back at 100%; re-assert the
                            # user's saved level once its sink reappears (#134).
                            self._volume_restore_pending[ch] = self._VOLUME_RESTORE_TICKS
                        # A revived loopback also comes back with a *new* sink,
                        # so the user's app→sink pins were dropped with the old
                        # one. This path never restored them.
                        _overrides_needed = True
                        # Every loopback dying at once is PipeWire restarting
                        # under the daemon (a package upgrade, a repair). With
                        # the headset off, WirePlumber has meanwhile put the
                        # default wherever it likes: send it back to the
                        # disconnect device, as at daemon start.
                        try:
                            if (len(restarted) == len(self.loopback_manager.specs())
                                    and self.is_device_online() is False):
                                self._offline_redirect_at_start = True
                                self._schedule_offline_redirect()
                        except Exception as exc:  # noqa: BLE001
                            self.logger.debug("offline redirect after a PipeWire restart "
                                              "skipped: %r", exc)
                    # Log once per cooldown period for any channel we are skipping.
                    for ch in cooled_channels:
                        if not _cooldown_logged.get(ch, False):
                            remaining = int(_cooldown_until[ch] - now)
                            self.logger.info(
                                "_loopback_watchdog: loopback '%s' in anti-flap "
                                "cooldown — skipping for ~%ds more",
                                ch, remaining,
                            )
                            _cooldown_logged[ch] = True
                except Exception as exc:
                    self.logger.error(
                        "_loopback_watchdog: unexpected error in restart_dead: %r", exc
                    )
                    continue

                # Opt-in channel (Aux) switched on but with no loopback: the
                # setting was changed while the headset was away, or the sink
                # was never built. Start it rather than waiting for a rebuild.
                try:
                    _created = await asyncio.get_running_loop().run_in_executor(
                        None, self.ensure_optional_loopbacks)
                    if _created:
                        _overrides_needed = True
                except AttributeError:
                    pass  # stripped-down engines in tests
                except Exception as exc:
                    self.logger.error(
                        "_loopback_watchdog: optional loopback pass failed: %r", exc)

                # Volume-restore pass: re-assert saved virtual-sink levels for any
                # channel that was just (re)created, once its sink is back in the
                # graph (issue #134). Best-effort — never break the watchdog.
                try:
                    self._process_volume_restore()
                except Exception as exc:
                    self.logger.error(
                        "_loopback_watchdog: error restoring channel volumes: %r", exc
                    )

                # Link-enforcement pass: make sure every running loopback's
                # playback node is linked to its EQ target. Because the loopbacks
                # run with node.autoconnect=false (issue #100), ASM owns these
                # links — WirePlumber never creates or moves them, so a loopback
                # can only be either correctly linked or not-yet-linked, never
                # "mislinked to a physical DAC". One pw-dump is shared across all
                # channels this tick. Skip channels that were just restarted —
                # give them one tick to appear in the graph.
                link_data = None  # guards the spatial-link pass below if pw-dump itself raises
                try:
                    link_data = await asyncio.get_running_loop().run_in_executor(
                        None, pw_dump_or_none,
                    )
                    if link_data is None:
                        # Could not read the graph — not "the graph is empty"
                        # (CHA-11). Every channel would look unlinkable, the
                        # orphan counters would run up and the watchdog would
                        # recreate loopbacks and restart the filter-chain over
                        # an audio path that is fine. Skip the tick instead:
                        # the counters keep their state and the next tick, five
                        # seconds later, decides on real information.
                        self.logger.warning(
                            "_loopback_watchdog: pw-dump unreadable this tick — "
                            "skipping, rather than treating the graph as empty",
                        )
                        await WatchdogMixin._safe_audio_health_tick(self, False)
                        continue
                    await WatchdogMixin._safe_audio_health_tick(self, True, link_data)
                    # Simple mode: follow the chosen outputs as they come and
                    # go, before checking the links against them (#483).
                    try:
                        await asyncio.get_running_loop().run_in_executor(
                            None, self.retarget_simple_loopbacks, link_data)
                    except AttributeError:
                        pass  # stripped-down engines in tests
                    for channel, spec in self.loopback_manager.specs().items():
                        if channel in cooled_channels:
                            # In anti-flap cooldown — do not intervene this tick.
                            continue
                        if channel in restarted:
                            # Just recreated — give it one tick to appear in the
                            # graph, then the next tick will link it.
                            _none_ticks.pop(channel, None)
                            continue
                        if not self.loopback_manager.is_running(channel):
                            continue
                        # ASM owns the link (node.autoconnect=false, issue #100):
                        # (re)create the channel-matched playback→EQ port links
                        # directly. Idempotent — a no-op when already linked, and
                        # it tears down any stray link. This replaces the old
                        # pw-metadata relink that fought WirePlumber's policy; with
                        # autoconnect off there is nothing to fight.
                        link_outcome: dict = {}
                        linked = await asyncio.get_running_loop().run_in_executor(
                            None,
                            ensure_loopback_link,
                            spec.playback_name,
                            spec.target,
                            link_data,
                            link_outcome,
                        )
                        if linked:
                            _none_ticks.pop(channel, None)
                            _target_absent_ticks.pop(channel, None)
                            continue

                        # PipeWire refused the link on permissions, it did not
                        # fail to find the nodes. Recreating the loopback is the
                        # wrong answer twice over: the new client comes up just
                        # as restricted, and the recreation drops the channels
                        # that *were* linked — which is how "no sound on Game"
                        # turned into sound for thirty seconds, then one ear,
                        # then silence, on a loop, every five seconds (#181).
                        # Leave the loopback alone; grant_link_permissions()
                        # retries the repair on its own schedule.
                        if link_outcome.get("denied"):
                            _none_ticks.pop(channel, None)
                            _target_absent_ticks.pop(channel, None)
                            if channel not in _perm_denied_logged:
                                _perm_denied_logged.add(channel)
                                self.logger.warning(
                                    "_loopback_watchdog: PipeWire refused %d of %d "
                                    "links for '%s' on permissions — not recreating "
                                    "it, that would only drop what still plays. "
                                    "This system starts our clients restricted (#181).",
                                    link_outcome.get("denied"),
                                    link_outcome.get("total"), channel,
                                )
                            # After the permission repair has had its chances and
                            # the link is still refused, degrade the channel's EQ
                            # node from Audio/Sink/Internal to a plain Audio/Sink
                            # (issue #203): PipeWire allows the identical
                            # cross-client link into a non-Internal node on the
                            # sessions that refuse it into an Internal one. Done
                            # per channel, only after repeated refusals, and
                            # remembered — a session that links fine (the normal
                            # case, measured) never reaches this and keeps its
                            # plumbing out of the output pickers.
                            count = _perm_denied_ticks.get(channel, 0) + 1
                            _perm_denied_ticks[channel] = count
                            if count >= _PERM_FALLBACK_TICKS:
                                _perm_denied_ticks.pop(channel, None)
                                await self._degrade_channel_media_class(channel)
                            continue
                        _perm_denied_ticks.pop(channel, None)
                        _perm_denied_logged.discard(channel)

                        # Could not link: the loopback node is not in the graph yet,
                        # or the target EQ node is absent (filter-chain still
                        # starting, or dead). Apply the orphan grace so a one-tick
                        # transient (e.g. the surround chain rebuilding on a Spatial
                        # Audio toggle) never triggers a churn-inducing recreate.
                        count = _none_ticks.get(channel, 0) + 1
                        _none_ticks[channel] = count
                        if count < _ORPHAN_GRACE_TICKS:
                            continue
                        _none_ticks.pop(channel, None)
                        self.logger.warning(
                            "_loopback_watchdog: loopback '%s' unlinkable for %d "
                            "ticks — checking target", channel, count,
                        )

                        # Correctif 3 (issue #88): if the expected target EQ node is
                        # absent from the PipeWire graph, the filter-chain is
                        # dead/crash-looping and recreating the loopback is pointless
                        # — it would just re-orphan. Count "target absent" ticks and
                        # escalate to ensure_filter_chain_healthy() so safe mode can
                        # be armed.
                        if spec.target:
                            from arctis_sound_manager.pw_utils import pw_node_exists
                            target_exists = await asyncio.get_running_loop().run_in_executor(
                                None, pw_node_exists, spec.target,
                            )
                            if not target_exists:
                                ta_count = _target_absent_ticks.get(channel, 0) + 1
                                _target_absent_ticks[channel] = ta_count
                                self.logger.warning(
                                    "_loopback_watchdog: loopback '%s' unlinkable and "
                                    "target '%s' absent from PW graph (filter-chain "
                                    "dead?) — ticks=%d, skipping recreate",
                                    channel, spec.target, ta_count,
                                )
                                if ta_count >= _TARGET_ABSENT_TICKS:
                                    _target_absent_ticks.pop(channel, None)
                                    try:
                                        from arctis_sound_manager.sonar_to_pipewire import (
                                            ensure_filter_chain_healthy,
                                            ensure_sonar_eq_configs,
                                            _restart_filter_chain,
                                        )
                                        # A target node is absent for one of two
                                        # reasons: (a) its sonar-*-eq.conf is simply
                                        # missing — never written, or moved aside —
                                        # so no amount of restarting a healthy
                                        # filter-chain will bring it back; or (b) the
                                        # filter-chain is genuinely crash-looping.
                                        # Try (a) first: regenerate any missing config
                                        # and restart so PipeWire loads it (#111/#88).
                                        # Only if there was nothing to regenerate is
                                        # this a real crash-loop → hand off to the
                                        # safe-mode handler.
                                        regenerated = await asyncio.get_running_loop().run_in_executor(
                                            None, ensure_sonar_eq_configs,
                                        )
                                        if regenerated:
                                            self.logger.warning(
                                                "_loopback_watchdog: target '%s' absent — "
                                                "regenerated missing EQ config(s), "
                                                "restarting filter-chain to load them",
                                                spec.target,
                                            )
                                            await asyncio.get_running_loop().run_in_executor(
                                                None, _restart_filter_chain,
                                            )
                                        else:
                                            self.logger.warning(
                                                "_loopback_watchdog: target '%s' absent for "
                                                "%d ticks and no config to regenerate — "
                                                "calling ensure_filter_chain_healthy()",
                                                spec.target, ta_count,
                                            )
                                            await asyncio.get_running_loop().run_in_executor(
                                                None, ensure_filter_chain_healthy,
                                            )
                                    except Exception as _ehc_exc:
                                        self.logger.error(
                                            "_loopback_watchdog: config regen / health "
                                            "check failed: %r", _ehc_exc
                                        )
                                continue  # do NOT recreate — target doesn't exist yet
                            else:
                                _target_absent_ticks.pop(channel, None)
                                self.logger.warning(
                                    "_loopback_watchdog: loopback '%s' unlinkable for "
                                    "%d ticks (target present) — recreating",
                                    channel, count,
                                )

                        self.loopback_manager.recreate(spec)
                        _record_intervention(channel)
                        # Recreating a loopback destroys and rebuilds its sink,
                        # so every stream the user had pinned to it falls back
                        # to the system default. This used to run for "chat"
                        # only — Discord being the reported case — leaving pins
                        # on Game and Media silently dropped. Any channel needs
                        # it, and one pass restores them all, so it is done once
                        # per tick no matter how many channels were rebuilt.
                        _overrides_needed = True
                except Exception as exc:
                    self.logger.error(
                        "_loopback_watchdog: unexpected error in mislink check: %r", exc
                    )

                # ── Spatial EQ output link-enforcement (Phase 3, #100/#88) ───
                # effect_output.sonar-{game,media}-eq run with
                # node.autoconnect=false — the exact same tug-of-war fix as
                # the loopback playback nodes above (issue #100): ASM must own
                # this link too, since WirePlumber will never create or move
                # it. This keeps the link in sync with the Spatial Audio
                # toggle even across an out-of-band filter-chain restart (HRIR
                # change, crash recovery, …) that recreated the node with
                # nothing linked into it yet. Reuses link_data from the pass
                # above when available; best-effort otherwise (a fresh
                # pw-dump is cheap and this call never restarts anything).
                async def _enforce_hop(hop: str, fn, *lead_args, skip_targets=None) -> None:
                    await self._enforce_link_hop(
                        hop, fn, lead_args, link_data,
                        _hop_fail_ticks, _HOP_FAIL_TICKS,
                        skip_targets=skip_targets,
                    )

                # While #180 idle detection has voluntarily cut the last hop
                # into the physical output (below), the two hops below must
                # not fight that decision: left alone they would see the
                # missing link as a fault, retry every tick, and eventually
                # escalate to ensure_filter_chain_healthy() — a restart the
                # graph does not need, over a link ASM itself removed on
                # purpose. _physical_skip_targets (only the headset's own
                # outputs — never a configured external destination, whose
                # power state is not ASM's to manage) tells each hop's
                # function to leave a matching target alone rather than
                # report it as failed, so the fail-tick counter never
                # escalates over it (B3, #180).
                # Only while a cut can actually have happened: with
                # headset_idle_off_minutes == 0 (observation only) nothing is
                # ever released, and a disarmed tracker no longer tracks
                # anything — in both cases a missing link is a real fault the
                # hops must repair. Skipping on the bare state was how a
                # tracker that disarmed while "idle" silenced the physical
                # hop repair for the rest of the session: the headset
                # power-cycled, its links dropped, and nobody put them back.
                _physical_skip_targets = (
                    {device_state.get_physical_out_game(), device_state.get_physical_out_chat()}
                    if (_idle_tracker.state == "idle"
                        and not _idle_tracker.disarmed
                        and self._idle_off_minutes() > 0) else None
                )

                from arctis_sound_manager.sonar_to_pipewire import (
                    ensure_spatial_eq_links, spatial_channels)
                # The spatial chain (effect_output.sonar-<ch>-eq → HeSuVi) only
                # exists in Sonar EQ mode (and not in filter-chain safe mode,
                # which _read_eq_mode_is_sonar accounts for). In simple mode —
                # the usual state of generic/no-headset mode — there is nothing
                # to link, and treating that as a failure escalated to
                # ensure_filter_chain_healthy() and logged "hop still unlinked"
                # every 30 s forever.
                if WatchdogMixin._spatial_chain_expected():
                    await _enforce_hop("spatial EQ", ensure_spatial_eq_links,
                                       spatial_channels(),
                                       skip_targets=_physical_skip_targets)
                else:
                    _hop_fail_ticks.pop("spatial EQ", None)

                # ── Physical output link-enforcement (headset power-cycle) ───
                # effect_output.sonar-chat-eq and effect_output.virtual-
                # surround-7.1-hesuvi both carry a node.target hint at the
                # physical Arctis output, but that hint is only honoured by
                # WirePlumber once, at node-creation time. When the headset
                # powers off and back on the physical output node is
                # destroyed and recreated under a new id, and neither of
                # these "last hop" links was being watched by anything —
                # not the loopback pass above (loopback→EQ only) nor
                # ensure_spatial_eq_links (EQ→{HeSuVi,physical} only) — so
                # sound never came back on its own. Reuses link_data from
                # the pass above when available; best-effort otherwise.
                # No-ops silently when the physical output is absent
                # (headset off) — it self-heals on the tick after the
                # headset reappears.
                from arctis_sound_manager.sonar_to_pipewire import ensure_physical_output_links
                await _enforce_hop("physical output", ensure_physical_output_links,
                                   skip_targets=_physical_skip_targets)

                # External card profile: a TV left on hdmi-stereo folds the 7.1
                # ASM sends it. Rate-limited and once per card inside; the
                # Output conf follows the renamed sink by itself.
                try:
                    from arctis_sound_manager import external_output
                    await asyncio.get_running_loop().run_in_executor(
                        None, external_output.ensure_max_channels_pass, link_data)
                except Exception as exc:  # noqa: BLE001 — never end the tick
                    self.logger.debug("external profile pass failed: %r", exc)

                # Left/right output level: re-asserted while it is on, since
                # anything outside ASM that sets the headset's volume flat
                # (and a re-created sink after a power cycle) loses it.
                if getattr(getattr(self, 'general_settings', None),
                           'output_balance_enabled', False):
                    try:
                        await asyncio.get_running_loop().run_in_executor(
                            None, self.apply_output_balance)
                    except Exception as exc:  # noqa: BLE001 — never end the tick
                        self.logger.debug("output balance pass failed: %r", exc)

                # ── Micro EQ capture link-enforcement (issue #127) ────────────
                # effect_input.sonar-micro-eq runs with node.autoconnect=false /
                # state.restore-target=false — the same "ASM owns this link"
                # fix as the loopback/EQ-output links above, applied to the
                # input side: WirePlumber never links or moves it, so a link
                # stolen by a competing microphone between two Sonar Micro EQ
                # applies (or after any out-of-band filter-chain restart) is
                # never repaired on its own. Reuses link_data from the pass
                # above when available; best-effort otherwise.
                # Before enforcing it: the mic's ALSA node is discovered at
                # connect time, and it gets exactly one look, not the 8 x 0.5 s
                # the retry loop suggests. _discover_physical_nodes() returns as
                # soon as a *sink* matches, handing back whatever the source
                # lookup produced on that same pass, so a mic that PipeWire has
                # not enumerated yet comes back None while the retry budget goes
                # unspent. The USB churn from pushing on-device EQ right after
                # connect makes that likelier. Raising `attempts` therefore does
                # nothing for the mic: the loop is already gone.
                #
                # The empty result was then cached for the whole session.
                # resolve_micro_input_source() returned "", so
                # ensure_micro_capture_link() short-circuited before ever asking
                # for a link, and the watchdog retried a link that could never
                # be attempted, for ever. Nothing re-ran the discovery, so only
                # a reconnect could fix it, racing the same window again (#206).
                #
                # Re-looking here is what closes it, and it is the right place:
                # the mic can also appear long after connect (headset powered on
                # later), which no widening of the connect-time window covers.
                await self._rediscover_physical_input_if_missing()

                from arctis_sound_manager.sonar_to_pipewire import ensure_micro_capture_link
                await _enforce_hop("micro capture", ensure_micro_capture_link)

                # ── Streamer mode mix (state drift) ──────────────────────────
                # effect_input.sonar-stream-mix is autoconnect=false too, and
                # its five inputs come from nodes that get recreated all the
                # time (a recreated loopback, a restarted micro chain), so the
                # links are re-owned every tick while the mode is on. A node
                # that is new since the last tick came back from a filter-chain
                # restart (preset switch, Sonar toggle, …) with the conf's
                # initial gains, not the user's: push them again.
                try:
                    if await asyncio.get_running_loop().run_in_executor(
                            None, WatchdogMixin._streamer_mode_on):
                        from arctis_sound_manager.pw_utils import _index_nodes_by_name
                        from arctis_sound_manager.sonar_to_pipewire import ensure_stream_mix_links
                        from arctis_sound_manager.stream_mix import (
                            STREAM_MIX_INPUT_NODE, apply_stream_mix)
                        _mix_ids = _index_nodes_by_name(link_data or []).get(
                            STREAM_MIX_INPUT_NODE, [])
                        _mix_id = _mix_ids[0] if len(_mix_ids) == 1 else None
                        if _mix_id is not None:
                            await _enforce_hop("stream mix", ensure_stream_mix_links)
                            if _mix_id != _stream_mix_node_id:
                                if await asyncio.get_running_loop().run_in_executor(
                                        None, apply_stream_mix):
                                    _stream_mix_node_id = _mix_id
                                    self.logger.info(
                                        "_loopback_watchdog: stream mix node (re)created "
                                        "— gains re-applied")
                        else:
                            _stream_mix_node_id = None
                    else:
                        _stream_mix_node_id = None
                except Exception as exc:
                    self.logger.error("_loopback_watchdog: stream mix pass failed: %r", exc)

                # ── Routing-override replay ──────────────────────────────────
                # Any loopback rebuilt above came back as a *new* sink, so every
                # stream the user had pinned to it (routing_overrides.json) fell
                # back to the system default. Replayed once here, after the link
                # passes, so the sinks are linked before streams are moved onto
                # them. Runs for every channel — it used to fire for "chat" only,
                # which silently dropped pins on Game and Media.
                if _overrides_needed:
                    try:
                        from arctis_sound_manager.pw_utils import reapply_routing_overrides
                        await asyncio.get_running_loop().run_in_executor(
                            None, reapply_routing_overrides,
                        )
                    except Exception as exc:
                        self.logger.error(
                            "_loopback_watchdog: error reapplying routing overrides: %r", exc
                        )

                # ── #180 idle detection (B1 observation + B4 action) ─────────
                # Reuses this tick's pw-dump (already fetched above for the
                # link-enforcement passes). headset_idle_off_minutes == 0
                # (default) keeps this pure observation, exactly as B1
                # shipped it: log only, nothing is cut. > 0 opts into actually
                # cutting the last hop — no GUI control yet, opt-in via the
                # settings file only while this is validated against real
                # usage (settings.GeneralSettings.headset_idle_off_minutes).
                try:
                    idle_off_minutes = self._idle_off_minutes()
                    if idle_off_minutes > 0:
                        _idle_tracker.idle_after_s = idle_off_minutes * 60

                    active = idle_detect.active_channels(link_data)
                    transition = _idle_tracker.feed(now, bool(active))
                    if transition == "cut":
                        if idle_off_minutes > 0:
                            from arctis_sound_manager.sonar_to_pipewire import (
                                release_physical_output_links)
                            cut = await asyncio.get_running_loop().run_in_executor(
                                None, release_physical_output_links, link_data)
                            self.logger.info(
                                "idle_detect: CUT — no channel active for %ds, "
                                "released %d link(s) into the physical output (#180)",
                                int(_idle_tracker.idle_after_s), cut,
                            )
                        else:
                            self.logger.info(
                                "idle_detect: would CUT now — no channel active for "
                                "%ds (#180, observation only, not acted on)",
                                int(_idle_tracker.idle_after_s),
                            )
                    elif transition == "restore":
                        if idle_off_minutes > 0:
                            from arctis_sound_manager.sonar_to_pipewire import (
                                ensure_spatial_eq_links, ensure_physical_output_links,
                                spatial_channels)
                            loop = asyncio.get_running_loop()
                            await loop.run_in_executor(
                                None, functools.partial(ensure_spatial_eq_links,
                                                         spatial_channels(), link_data))
                            await loop.run_in_executor(
                                None, functools.partial(ensure_physical_output_links,
                                                         link_data))
                            self.logger.info(
                                "idle_detect: RESTORE — %s active again, relinked the "
                                "physical output (#180)", sorted(active),
                            )
                        else:
                            self.logger.info(
                                "idle_detect: would RESTORE now — %s active again "
                                "(#180, observation only, not acted on)",
                                sorted(active),
                            )
                    elif _idle_tracker.disarmed and not _idle_disarmed_logged:
                        _idle_disarmed_logged = True
                        self.logger.warning(
                            "idle_detect: disarmed for this session — too many "
                            "transitions in the last hour (#180%s)",
                            "" if idle_off_minutes > 0 else ", observation only",
                        )
                except Exception as exc:
                    self.logger.error("idle_detect: tick failed: %r", exc)
        except asyncio.CancelledError:
            raise

    def _idle_off_minutes(self) -> int:
        """The #180 opt-in: minutes of silence before the last hop is cut, 0 = never."""
        try:
            return int(getattr(
                getattr(self, "general_settings", None),
                "headset_idle_off_minutes", 0) or 0)
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _hop_result_ok(result) -> bool:
        """Did a link-enforcement pass succeed?

        Passes report either a bool or a dict of per-hop bools. An **empty**
        dict means "nothing to enforce" — headset off, no external sink
        configured — and counts as success: treating it as a failure would have
        a powered-off headset escalate forever.
        """
        if isinstance(result, dict):
            return all(result.values())
        return bool(result)

    async def _rediscover_physical_input_if_missing(self) -> None:
        """Re-resolve the device's ALSA capture node if the cached one is empty.

        Cheap and idempotent: it does nothing at all once the name is known,
        which is the normal case from the first tick onwards. It only costs a
        lookup while the value is missing — precisely the state that otherwise
        lasted until the next reconnect.
        """
        with self._device_lock:
            have_device = self.usb_device is not None and self.device_config is not None
            vendor_id = self.device_config.vendor_id if self.device_config else None
            product_id = self.usb_device.idProduct if self.usb_device is not None else None
        if not have_device or vendor_id is None:
            return
        if device_state.get_physical_in():
            return  # already known — nothing to do

        loop = asyncio.get_running_loop()
        try:
            _, _, source = await loop.run_in_executor(
                None, lambda: self._discover_physical_nodes(
                    vendor_id, product_id, attempts=1, delay=0.0),
            )
        except Exception as exc:
            self.logger.debug("mic node re-discovery failed: %r", exc)
            return
        if not source:
            return

        device_state.set_current_device(
            physical_out_game=device_state.get_physical_out_game(),
            physical_out_chat=device_state.get_physical_out_chat(),
            physical_in=source,
            spatial_engine=device_state.get_spatial_engine(),
            device_name=device_state.get_device_name(),
        )
        self.logger.info(
            "Microphone node '%s' appeared after the initial discovery window — "
            "the capture link can be established now.", source,
        )

    async def _degrade_channel_media_class(self, channel: str) -> None:
        """Regenerate *channel*'s EQ conf as a pickable Audio/Sink (#203).

        Last resort for a session that refuses the cross-client link into an
        Internal node: the channel carries no audio at all until this happens.
        The cost is that ASM's plumbing becomes visible in output pickers for
        that channel, which is why it takes repeated refusals to get here.
        """
        loop = asyncio.get_running_loop()
        try:
            from arctis_sound_manager import service_control as sc
            from arctis_sound_manager import sonar_to_pipewire as stp
            newly = await loop.run_in_executor(
                None, stp.mark_link_permission_fallback, channel)
            if not newly:
                return  # already degraded; the conf on disk is current
            await loop.run_in_executor(None, stp.ensure_sonar_eq_configs)
            await loop.run_in_executor(
                None, lambda: sc.restart("filter-chain", timeout=20))
            self.logger.warning(
                "_loopback_watchdog: '%s' regenerated as a pickable sink after "
                "repeated permission refusals — it will appear in output "
                "pickers, which is the price of it carrying audio at all.",
                channel,
            )
        except Exception as exc:
            self.logger.error(
                "_loopback_watchdog: could not degrade '%s': %r", channel, exc)

    async def _enforce_link_hop(
        self, hop: str, fn, lead_args: tuple, data,
        fail_ticks: dict[str, int], max_fail_ticks: int,
        skip_targets: set[str] | None = None,
    ) -> None:
        """Run a last-hop link-enforcement pass, retrying once on a fresh snapshot.

        All the link passes in a watchdog tick share the single ``pw-dump``
        taken at the top of it. Ports move underneath that snapshot —
        WirePlumber churn, an ALSA reconfiguration — and ids resolved from it
        then point at nothing, which is what produces the observed
        ``pw-link … failed``, ``(4/8 channels linked)`` and
        ``no matchable ports … in=[]`` bursts. Rather than write off the whole
        tick and wait five seconds, re-dump **once** and retry; the extra
        subprocess is only ever paid when something actually failed.

        Unlike the loopback→EQ pass, these hops had no escalation whatsoever:
        they logged and retried forever. After *max_fail_ticks* consecutive
        failed ticks this calls ``ensure_filter_chain_healthy()`` once, then
        clears the counter so escalation cannot loop.

        *skip_targets* (#180), only forwarded to *fn* when given — not every
        hop's function accepts it (``ensure_micro_capture_link`` does not) —
        as a keyword argument via ``functools.partial``, since
        ``loop.run_in_executor`` only accepts positional args. A hop whose
        target was cut on purpose during an idle period is thus excluded from
        *fn*'s result rather than reported as a failure that would eventually
        escalate.
        """
        loop = asyncio.get_running_loop()
        extra_kwargs = {"skip_targets": skip_targets} if skip_targets is not None else {}
        try:
            call = functools.partial(fn, *lead_args, data, **extra_kwargs)
            result = await loop.run_in_executor(None, call)
            if self._hop_result_ok(result):
                fail_ticks.pop(hop, None)
                return

            from arctis_sound_manager.pw_utils import pw_dump_or_none
            fresh = await loop.run_in_executor(None, pw_dump_or_none)
            if fresh is None:
                # Unreadable graph: the retry proves nothing, so do not let it
                # count towards the escalation that restarts the chain (CHA-11).
                return
            call = functools.partial(fn, *lead_args, fresh, **extra_kwargs)
            result = await loop.run_in_executor(None, call)
            if self._hop_result_ok(result):
                self.logger.info(
                    "_loopback_watchdog: %s hop recovered on a fresh pw-dump "
                    "(the shared snapshot was stale)", hop,
                )
                fail_ticks.pop(hop, None)
                return

            count = fail_ticks.get(hop, 0) + 1
            fail_ticks[hop] = count
            if count < max_fail_ticks:
                return
            fail_ticks.pop(hop, None)
            self.logger.warning(
                "_loopback_watchdog: %s hop still unlinked after %d consecutive "
                "ticks — calling ensure_filter_chain_healthy()", hop, count,
            )
            from arctis_sound_manager.sonar_to_pipewire import ensure_filter_chain_healthy
            # The graph just read: with every filter-chain node in it, the
            # service is not asked about (an unlinked hop is not a crash loop).
            await loop.run_in_executor(None, ensure_filter_chain_healthy, fresh)
        except Exception as exc:
            self.logger.error(
                "_loopback_watchdog: error enforcing %s hop: %r", hop, exc
            )

    @staticmethod
    def _spatial_chain_expected() -> bool:
        """Whether the Sonar spatial chain should exist (Sonar EQ mode, not safe mode).

        Errs towards True: if the mode cannot be read, keep enforcing.
        """
        try:
            from arctis_sound_manager.core import CoreEngine
            return bool(CoreEngine._read_eq_mode_is_sonar())
        except Exception:  # noqa: BLE001
            return True

    @staticmethod
    def _streamer_mode_on() -> bool:
        """Current ``streamer_mode``, read from disk (the GUI/CLI may have flipped it)."""
        try:
            return bool(GeneralSettings.read_from_file().streamer_mode)
        except Exception:  # noqa: BLE001
            return False
