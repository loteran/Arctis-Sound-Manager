# Copyright (C) 2022 Giacomo Furlan (elegos) — original work
# Copyright (C) 2026 loteran — modifications
# SPDX-License-Identifier: GPL-3.0-or-later

"""Background status loops: the PipeWire xrun watcher and the device status
poll with its error accounting. Split out of core.py; the methods are
unchanged.
"""

import asyncio
import usb


class StatusMixin:
    # Xrun self-diagnostics (#183) ──────────────────────────────────────────
    #
    # The surround chain missing its deadline is audible as crackling, and
    # nothing in the UI explains it — users are left to guess, or to blame the
    # headset. The counters are cheap to read; the hard part is deciding when
    # to speak, because xruns also spike for reasons that have nothing to do
    # with ASM (a compile finishing, a game loading a level, the machine coming
    # out of suspend). A notification that fires on those teaches people to
    # dismiss it, and then it is worth less than nothing.
    #
    # So: only speak when the problem is *sustained* — several consecutive
    # samples, each with real activity — and only once per session. A single
    # burst, however large, stays silent.
    _XRUN_SAMPLE_PERIOD_S = 60.0

    _XRUN_MIN_PER_SAMPLE = 3      # a sample below this is noise, not a pattern

    _XRUN_CONSECUTIVE = 3         # ~3 minutes of steady xruns before speaking

    _XRUN_NODE_FRAGMENTS = ("virtual-surround-7.1-hesuvi", "sonar-")

    async def _xrun_watch_loop(self, period: float | None = None):
        period = period or self._XRUN_SAMPLE_PERIOD_S
        previous: dict[str, int] = {}
        streak = 0
        notified = False
        try:
            while not self._stopping:
                await asyncio.sleep(period)
                if notified:
                    continue
                # Nothing to suggest if the user already chose a larger buffer,
                # and nothing to blame the chain for if Spatial Audio is off.
                if getattr(self.general_settings, 'pipewire_quantum', 0):
                    continue
                try:
                    from arctis_sound_manager.pw_utils import get_xrun_counts
                    # Need-driven: a node that is not running cannot miss a
                    # deadline, so at rest (nothing playing) do not spawn
                    # pw-top at all. The graph mirror tells us for free.
                    busy = await asyncio.get_running_loop().run_in_executor(
                        None, self._chain_is_running)
                    if not busy:
                        previous = {}
                        streak = 0
                        continue
                    # An app is playing: ASM is not idle, so this pw-top is
                    # explained, not a spawn-at-rest (behaviour watch, rule S1).
                    try:
                        from arctis_sound_manager.watch.counters import note_event
                        note_event("app-stream-running")
                    except Exception:  # noqa: BLE001
                        pass
                    current = await asyncio.get_running_loop().run_in_executor(
                        None, get_xrun_counts, self._XRUN_NODE_FRAGMENTS)
                except Exception as exc:
                    self.logger.debug("xrun sample failed: %r", exc)
                    continue
                if not current:
                    # pw-top missing or nothing of ours in the graph: no
                    # information, which is not the same as no xruns.
                    continue

                # Counters are monotonic per node, and a node that was recreated
                # (filter-chain restart) restarts at 0 — a negative delta is a
                # new node, not negative xruns.
                delta = sum(max(0, n - previous.get(name, n)) for name, n in current.items())
                previous = current

                streak = streak + 1 if delta >= self._XRUN_MIN_PER_SAMPLE else 0
                if streak < self._XRUN_CONSECUTIVE:
                    continue

                self.logger.warning(
                    "Audio glitches: %d xruns/min sustained over %d samples on the "
                    "surround chain — suggesting stability mode (#183)",
                    delta, self._XRUN_CONSECUTIVE,
                )
                self._notify_xruns()
                notified = True
        except asyncio.CancelledError:
            raise

    # Our own graph nodes and helper streams: they stay "running" with nothing
    # playing (ASM's loopbacks keep the chain processing), so they say nothing
    # about whether audio flows.
    _OWN_STREAM_PREFIXES = ("effect_", "Arctis_", "ds5_")

    def _chain_is_running(self) -> bool:
        """True when a real application's playback stream is running.

        A chain node's own state is no clue: ASM's loopbacks keep every EQ and
        HeSuVi node "running" even in silence, so testing them spawned pw-top
        every minute at rest on a real session. What can xrun is audio from an
        app, so look for an application stream (it carries application.* props;
        ASM's nodes and helpers do not). An app that keeps a silent stream open
        (Discord) still counts: telling silence from sound would need levels.

        Read from the long-lived graph mirror, so it costs no process. When the
        mirror cannot say, answer False: no information means no sample.
        """
        try:
            from arctis_sound_manager import pw_graph_mirror
            graph = pw_graph_mirror.get_snapshot()
        except Exception:
            return False
        for obj in graph or ():
            if not isinstance(obj, dict) or obj.get("type") != "PipeWire:Interface:Node":
                continue
            info = obj.get("info") or {}
            if info.get("state") != "running":
                continue
            props = info.get("props") or {}
            if not str(props.get("media.class", "")).startswith("Stream/Output/Audio"):
                continue
            name = str(props.get("node.name", ""))
            if name.startswith(self._OWN_STREAM_PREFIXES):
                continue
            if props.get("application.name") or props.get("application.process.binary"):
                return True
        return False
        for obj in graph or ():
            if not isinstance(obj, dict) or obj.get("type") != "PipeWire:Interface:Node":
                continue
            info = obj.get("info") or {}
            if info.get("state") != "running":
                continue
            props = info.get("props") or {}
            name = str(props.get("node.name", ""))
            if any(frag in name for frag in self._XRUN_NODE_FRAGMENTS):
                return True
        return False

    def _notify_xruns(self) -> None:
        """Tell the user once, and say what to do about it."""
        import subprocess
        try:
            subprocess.run(
                ["notify-send", "-a", "Arctis Sound Manager",
                 "Audio glitches detected",
                 "The Spatial Audio processing is struggling to keep up, which "
                 "sounds like crackling. Settings → Audio stability (buffer "
                 "size) can fix it, at the cost of slightly more latency."],
                check=False, timeout=5,
            )
        except Exception as exc:
            # notify-send is optional — a headless or minimal session simply
            # gets the log line instead.
            self.logger.debug("notify-send unavailable: %r", exc)

    # Status-poll error reporting (#198) ──────────────────────────────────────
    #
    # These errors used to be dropped on the floor: errno 16/19/110 were all
    # skipped, and this loop runs every two seconds forever. A device whose
    # command channel never answers therefore produced *no log line at all*,
    # indefinitely — the status stayed empty, the battery never appeared, and
    # nothing anywhere said why. That is how #198 reached three rounds of
    # questions before anyone could see what was happening.
    #
    # They stay quiet-by-default for a good reason, though: EBUSY and ENODEV
    # are ordinary during a hotplug or a suspend/resume, and a warning every
    # two seconds is its own kind of useless. So: say it once when a streak
    # starts, once a minute while it lasts, and once when it clears — enough to
    # find in a journal, never enough to bury one.
    _STATUS_POLL_LOG_EVERY = 30          # polls, i.e. ~60s at period=2.0

    def _note_status_poll_error(self, exc: usb.core.USBError) -> None:
        errno_val = getattr(exc, 'errno', None)
        streak = getattr(self, '_status_poll_fail_streak', 0) + 1
        self._status_poll_fail_streak = streak

        if streak == 1 or streak % self._STATUS_POLL_LOG_EVERY == 0:
            hint = ""
            if errno_val == 110:
                # The one worth explaining: nothing is wrong with the cable or
                # the permissions, the device simply never answers.
                hint = (" — the device is not answering status requests, so no "
                        "battery or mode will be shown")
            elif errno_val == 16:
                # "Something" used to be unnamed. A bug report can now say
                # which driver is holding it — see INT-1 in
                # docs/HARDWARE-QUESTIONS.md for why that distinction will
                # start to matter once hid-steelseries exists (Linux 7.3+).
                driver = "unknown"
                usb_device = getattr(self, 'usb_device', None)
                device_config = getattr(self, 'device_config', None)
                if usb_device is not None and device_config is not None:
                    # The interface actually addressed, which is not always the
                    # one the profile names (#213) - naming the wrong one here
                    # sends the next bug report after the wrong driver.
                    driver = self._interface_kernel_driver(
                        usb_device, self._command_interface_number())
                hint = f" — something else is holding the interface (driver={driver})"
            self.logger.warning(
                "Status poll USB error (x%d): %r%s", streak, exc, hint)

    def _note_status_poll_ok(self) -> None:
        if getattr(self, '_status_poll_fail_streak', 0):
            self.logger.info(
                "Status poll recovered after %d failed attempts",
                self._status_poll_fail_streak)
            self._status_poll_fail_streak = 0
