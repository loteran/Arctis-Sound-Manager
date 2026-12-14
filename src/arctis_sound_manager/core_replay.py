# Copyright (C) 2022 Giacomo Furlan (elegos) — original work
# Copyright (C) 2026 loteran — modifications
# SPDX-License-Identifier: GPL-3.0-or-later

"""Device init sequence and settings replay: sending the profile's init frames
(with their sleep pauses), replaying the stored settings after a power cycle
or radio reconnect, and the status probes that gate it. Split out of core.py;
the methods are unchanged.
"""

import asyncio
import threading
import time
import usb


# A headset that has been switched off and back on comes up on its firmware
# defaults: sidetone, mic volume, the volume limiter and the on-device EQ all
# live in the headset, not in the dongle, and nothing in the radio link carries
# them back. ASM used to push its settings exactly twice — when the USB device
# appeared and when the machine woke from sleep — so on every family whose
# dongle stays plugged in, a power cycle silently reverted every control the
# user had set (#221, Nova 3 Wireless). SteelSeries GG does not have the bug
# because it re-pushes on the connection event; this is that re-push.
#
# The settle delay exists because the connection event fires when the link is
# up, not when the headset is ready to be configured; the minimum interval is
# flap protection, for a headset sitting at the edge of its range.


_SETTINGS_REPLAY_SETTLE_S = 1.5
_SETTINGS_REPLAY_MIN_INTERVAL_S = 5.0


# GG's own pattern after a *radio* reconnect (the wireless headset coming
# back into range / powering on — not the USB transmitter, which never
# moved): retry a status read up to this many times, sleeping
# device_config.radio_reconnect_probe_delay_ms between attempts, instead of
# trusting a single flat settle time. Every family that does this uses the
# same attempt budget; only the per-attempt delay differs.
_RADIO_RECONNECT_PROBE_ATTEMPTS = 10


def init_entry_pause_seconds(entry) -> float | None:
    """The pause a `device_init` entry asks for, or None if it is a frame.

    `['sleep', <milliseconds>]` is not sent to the device: the init sequence
    waits that long before the next entry. The Nova Pro Omni needs it after
    its two mode switches (0x8d sonar-present, 0x49 software ChatMix): the DAC
    accepts the transfer but abandons the switch if another command lands
    within a few milliseconds, which is what left the ChatMix knob inert after
    every boot until the daemon was restarted by hand. Verified on hardware —
    the identical frames spaced by a second engage the mixer every time.
    """
    if (isinstance(entry, (list, tuple)) and len(entry) == 2
            and entry[0] == 'sleep' and isinstance(entry[1], int) and not isinstance(entry[1], bool)):
        return entry[1] / 1000
    return None


class ReplayMixin:
    def _send_device_init_sequence(self, context: str = "init_device",
                                   keep_device_values: set[str] | frozenset[str] = frozenset(),
                                   ) -> tuple[int, int]:
        """Push the profile's `device_init` frames to the headset.

        Split out of :meth:`init_device` so the power-on replay sends exactly
        what init sends. The list is the profile author's own answer to "what
        does this device need to be told", mode switches included (the Nova 3
        Wireless' `[0x49, 0x01]` that turns software ChatMix on, for one), so
        the two paths must not drift apart.

        Returns (failed, attempted): counts of command frames that were still
        failing after their retry, and of frames actually sent (pure settle
        pauses excluded from both) — the caller uses this to tell "one
        incompatible opcode" from "the device stopped answering entirely".

        A frame made only of settings in *keep_device_values* is not sent: the
        device's own value for them is about to be read back (#376).
        """
        if not (self.device_config and self.device_config.device_init):
            return 0, 0
        endpoint = self.get_command_endpoint_address()
        total = len(self.device_config.device_init)
        attempted = 0
        failed = 0
        # SteelSeries' own GG engine paces every command it sends to a device
        # by at least this much (its `time-between-commands`, pushed to the
        # firmware over a HIDCONFIG report at connect time) — a command
        # landing sooner than that after the previous one is silently
        # dropped on some families. #238/#245 found one instance of this on
        # the Nova Pro Omni (the Sonar/ChatMix mode switch); this is the
        # general mechanism behind it, not specific to those two opcodes.
        pace = (self.device_config.time_between_commands_ms or 0) / 1000

        def frame_settings(frame) -> list[str]:
            return [token.split('.')[1] for token in frame
                    if isinstance(token, str) and token.startswith('settings.')]

        def left_to_device(frame) -> bool:
            names = frame_settings(frame) if isinstance(frame, list) else []
            if not names:
                return False
            if all(n in keep_device_values for n in names):
                return True
            # A saved value outside what the profile declares (the Omni's ANC
            # level stored as 0, read from the base while the headset was off)
            # would make the headset fall back to its own default — HIGH for
            # ANC (#400). Leave the device's value alone instead.
            return any(not self._setting_accepts(
                n, self.device_settings.get(n, self._setting_default(n)))
                for n in names) if getattr(self, 'device_settings', None) is not None else False

        for index, bytes in enumerate(self.device_config.device_init, start=1):
            pause = init_entry_pause_seconds(bytes)
            if pause is not None:
                # A settle time the profile author asked for, not a frame.
                time.sleep(pause)
                continue
            if left_to_device(bytes):
                continue

            # One retry on a failed write — most failures here are transient
            # (kernel driver re-attached itself between detach and write,
            # device still warming up after enumeration). Persistent
            # failures continue with the remaining commands so partial
            # state at least powers something rather than nothing.
            #
            # send_command() reports a USB error by returning False after
            # logging it; it does not raise. The retry used to be written as
            # an `except USBError` around that call, which could never fire,
            # so every failed init frame was silently sent exactly once.
            attempted += 1
            for attempt in (1, 2):
                failure: str | None = None
                try:
                    if self.send_command(self.translate_init_bytes(bytes), endpoint) is False:
                        failure = "USB write failed"
                except usb.core.USBError as e:
                    failure = repr(e)
                if failure is None:
                    break
                if attempt == 1:
                    self.logger.warning(
                        f"{context} cmd {index}/{total} failed ({failure}); retrying once."
                    )
                    continue
                failed += 1
                self.logger.error(
                    f"{context} cmd {index}/{total} still failing after retry: {failure}. "
                    "Device may be left in a partially-configured state."
                )
            if pace:
                time.sleep(pace)
        self._last_settings_push = time.monotonic()
        # The saved values this pass wrote, in one line: with the readback
        # line above it, a setting that resets on replug shows who reset it
        # (#376).
        sent = {
            name: self.device_settings.get(name, self._setting_default(name))
            for frame in self.device_config.device_init
            if isinstance(frame, list) and not left_to_device(frame)
            for name in frame_settings(frame)
        } if getattr(self, 'device_settings', None) is not None else {}
        if sent:
            self.logger.info("%s sent the saved settings: %s", context,
                             ', '.join(f"{n}={v}" for n, v in sent.items()))
        return failed, attempted

    def _schedule_settings_replay(self) -> None:
        """Arrange for the settings to go back out now the headset is on.

        Off the listen thread: this runs from the status observer, which is
        driven by :meth:`listen_endpoint_loop`, and the replay both sleeps and
        writes. Debounced on ``_last_settings_push`` so a headset flapping at
        the edge of its range doesn't turn every reconnect into a burst of USB
        writes, and so the connection frame that arrives right after
        :meth:`init_device` doesn't re-send what was just sent.
        """
        if self.device_config is None or self.usb_device is None:
            return
        now = time.monotonic()
        if now - self._last_settings_push < _SETTINGS_REPLAY_MIN_INTERVAL_S:
            self.logger.debug(
                "Headset back online — settings were pushed %.1fs ago, not replaying",
                now - self._last_settings_push)
            return
        timer = self._settings_replay_timer
        if timer is not None and timer.is_alive():
            return

        def _run() -> None:
            try:
                self.replay_device_settings()
            except Exception as e:  # never kill the timer thread
                self.logger.warning("Settings replay after power-on failed: %r", e)

        timer = threading.Timer(_SETTINGS_REPLAY_SETTLE_S, _run)
        timer.daemon = True
        self._settings_replay_timer = timer
        timer.start()

    async def _probe_status_once(self, timeout: float) -> bool:
        """One status request/reply round trip, true only if it succeeded.

        Independent of _probe_device_awake() (resume_from_sleep's own probe,
        #238): that one is tuned for a single post-suspend check with a
        generous timeout, this one is meant to be called several times in a
        tight retry loop with a short per-attempt timeout, so they are kept
        separate rather than sharing one implementation with two different
        timeout needs.
        """
        status = self.device_config.status if self.device_config else None
        if status is None or status.request > 0xFF:
            # Same limitation as _probe_device_awake(): the raw-response
            # matcher can't key on a report-id-prefixed request value, so
            # this family can't be probed at all — treat as answered rather
            # than retrying uselessly for the full attempt budget.
            return True
        try:
            self.request_device_status()
        except usb.core.USBError:
            return False
        response = await self._await_raw_response(status.request, timeout=timeout)
        return response is not None

    def _wait_for_device_ready_after_radio_reconnect(self) -> None:
        """Mirror GG's own retry-until-answered read after a *radio*
        reconnect (get_fw_version retried up to 10x with a family-specific
        delay in its own device spec) instead of trusting a single flat
        settle time — see DeviceConfiguration.radio_reconnect_probe_delay_ms.

        Runs on _schedule_settings_replay()'s threading.Timer thread, not
        the pyudev observer thread configure_virtual_sinks() must not block
        — sleeping here for a few seconds worst case is fine.
        """
        delay_ms = self.device_config.radio_reconnect_probe_delay_ms if self.device_config else None
        if not delay_ms:
            return
        delay = delay_ms / 1000
        loop = self._main_event_loop
        if loop is None:
            return
        for attempt in range(1, _RADIO_RECONNECT_PROBE_ATTEMPTS + 1):
            time.sleep(delay)
            try:
                future = asyncio.run_coroutine_threadsafe(self._probe_status_once(delay), loop)
                answered = future.result(timeout=delay + 1.0)
            except Exception as e:
                self.logger.warning(
                    "radio-reconnect probe attempt %d/%d failed: %r",
                    attempt, _RADIO_RECONNECT_PROBE_ATTEMPTS, e)
                answered = False
            if answered:
                self.logger.info(
                    "radio-reconnect: device answered after %d/%d attempt(s)",
                    attempt, _RADIO_RECONNECT_PROBE_ATTEMPTS)
                return
        self.logger.warning(
            "radio-reconnect: device did not answer after %d attempts (%.1fs total) — "
            "replaying settings anyway",
            _RADIO_RECONNECT_PROBE_ATTEMPTS, _RADIO_RECONNECT_PROBE_ATTEMPTS * delay)

    def replay_device_settings(self) -> None:
        """Re-push what the headset forgot while it was switched off.

        Sidetone, mic volume, the volume limiter and the on-device EQ are
        stored in the headset, so they are gone the moment it powers down —
        and nothing brings them back, because the dongle never left its port
        and ASM only configured the device when USB said it appeared (#221).
        """
        if self.device_config is None or self.usb_device is None:
            return
        self._wait_for_device_ready_after_radio_reconnect()
        self.logger.info("Headset came back on — replaying its settings")
        self._send_device_init_sequence(context="settings replay")
        self._replay_settings_missing_from_init()

        # The custom curve lives in the headset too. Clearing the applied mode
        # is what makes reconcile re-send it: it sends nothing while it
        # believes the device already holds the right curve.
        self._applied_eq_mode = None
        try:
            self.reconcile_hardware_eq_mode()
        except Exception as e:  # noqa: BLE001 — the EQ is not worth losing the rest over
            self.logger.warning("Could not restore the on-device EQ after power-on: %r", e)

    def _replay_settings_missing_from_init(self) -> None:
        """Push the user's choices that `device_init` happens not to cover.

        Most profiles list every setting there, but not all: the Nova Pro Omni
        leaves out sidetone and noise reduction, the Nova 7 family Bluetooth
        power, the Nova Elite eleven of them. Those are settings the user set
        and would watch revert, so they go out too — but only when the user
        actually chose them, since for the rest whatever the headset came up
        with is as good an answer as the profile default.

        A setting the profile marks `replay: false` is left out: a choice the
        headset can also make on its own, like the Nova 5's audio source
        (its QuickSwitch button), would otherwise be reverted to the last
        value picked in ASM every time the headset powers on.
        """
        if self.device_config is None:
            return
        covered = {
            b.split('.', 1)[1]
            for seq in (self.device_config.device_init or [])
            for b in seq
            if isinstance(b, str) and b.startswith('settings.')
        }
        for section in self.device_config.settings.keys():
            for config in self.device_config.settings[section]:
                if config.name in covered:
                    continue
                if getattr(config, 'replay', True) is False:
                    continue
                if not config.update_sequence and getattr(config, 'ten_band_eq', None) is None:
                    continue
                if not self.device_settings.was_chosen_by_user(config.name):
                    continue
                value = self.device_settings.get(config.name, 0)
                try:
                    self._send_setting(config, value)
                except Exception as e:  # noqa: BLE001 — one bad setting must not stop the others
                    self.logger.warning(
                        "Could not replay %s=%s after power-on: %r", config.name, value, e)
        self._last_settings_push = time.monotonic()
