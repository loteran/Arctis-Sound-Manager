# Copyright (C) 2022 Giacomo Furlan (elegos) — original work
# Copyright (C) 2026 loteran — modifications
# SPDX-License-Identifier: GPL-3.0-or-later

"""Audio redirection on headset connect/disconnect: moving the default sink to
the media channel on connect, falling back to another output on disconnect
(with an offline delay so a flap does not bounce the default), and waking
from the idle cut. Split out of core.py; the methods are unchanged.
"""

import threading
import time
from arctis_sound_manager.audio_actions import AudioActionTimeout, get_queue
from arctis_sound_manager.constants import PULSE_CHAT_NODE_NAME, PULSE_GAME_NODE_NAME, PULSE_MEDIA_NODE_NAME, STEELSERIES_VENDOR_ID
from arctis_sound_manager.redirect_target import (ARCTIS_OWNED_SINK_NAMES,
                                                  fallback_output_sink,
                                                  resolve_for_settings)


# How long the headset must stay offline before "redirect on disconnect"
# moves the default sink away from it (#349).
_OFFLINE_REDIRECT_DELAY_S = 5.0


class RedirectMixin:
    # redirect_audio_on_connect_channel's int value -> the sink it targets.
    # Media is index 0 / the default: the default output is what everything
    # ASM does not route by name follows (a browser, a music player, system
    # sounds, any app the router has never heard of), so filing it as Game —
    # which is what this did for as long as PULSE_MEDIA_NODE_NAME held
    # ``Arctis_Game`` — has the ChatMix dial balancing a podcast against
    # Discord. Game and Chat (issue #273) are for a user who has already
    # picked the Arctis' own ALSA node as their system default output
    # instead of one of ASM's channels — for them "Media" is not a neutral
    # default, it is a second sink they never asked for.
    _REDIRECT_CHANNELS = (PULSE_MEDIA_NODE_NAME, PULSE_GAME_NODE_NAME, PULSE_CHAT_NODE_NAME)

    def redirect_to_media_sink(self):
        """Make the configured channel the system default when the headset comes up.

        Only when the headset is actually on: the channels point at it, so
        adopting the default while it is off would move audio to a device that
        is not there. That is why redirect_audio_on_disconnect exists to hand
        the default back when it goes away.
        """
        if not self.general_settings.redirect_audio_on_connect or not self.is_device_online():
            return

        channel_index = getattr(self.general_settings, 'redirect_audio_on_connect_channel', 0) or 0
        try:
            target = self._REDIRECT_CHANNELS[channel_index]
        except (IndexError, TypeError):
            target = PULSE_MEDIA_NODE_NAME

        self.pa_audio_manager.redirect_audio(target)

    # Exact sink names that mean "audio is going through the Arctis headset".
    # If the current default is one of them we fall back to the
    # user-configured disconnect device. Defined in redirect_target, shared
    # with the tray and the router.
    _ARCTIS_OWNED_SINK_NAMES = ARCTIS_OWNED_SINK_NAMES

    def _schedule_offline_redirect(self) -> None:
        """Redirect away from the headset once it has stayed offline a while.

        Straight after a re-init the status can read "offline" for a moment
        before the first real frame lands, with the headset sitting right
        there. Redirecting on that moved the default sink to the user's
        disconnect device for nothing, and on one system that default-sink
        change was what hung PipeWire for 40 minutes (#349). A headset that
        is really off is still off a few seconds later.
        """
        if self._offline_redirect_timer is not None:
            return

        def fire():
            self._offline_redirect_timer = None
            if self._stopping:
                return
            # Re-check and redirect as ONE job on the audio-action queue
            # (#445): on a battery swap the headset can come back between the
            # check and the redirect, and the power-on redirect to the
            # channels would then be undone by this one landing after it.
            # Queued jobs run one at a time, so the check sees the state the
            # earlier job left behind.
            def recheck_and_redirect():
                if self.is_device_online():
                    return
                # The first offline redirect after the daemon started (or
                # after PipeWire restarted under it) is not a disconnect: the
                # headset was already off, and the default is wherever
                # WirePlumber or a previous quit left it — not necessarily
                # anything the user chose. See redirect_audio_on_disconnect.
                at_start = getattr(self, '_offline_redirect_at_start', False) is True
                self._offline_redirect_at_start = False
                self.redirect_audio_on_disconnect(at_start=at_start)

            try:
                get_queue().run(recheck_and_redirect, timeout=90.0)
            except AudioActionTimeout:
                self.logger.warning(
                    "offline redirect skipped: the audio server did not answer in time")

        timer = threading.Timer(_OFFLINE_REDIRECT_DELAY_S, fire)
        timer.daemon = True
        self._offline_redirect_timer = timer
        timer.start()

    def _cancel_offline_redirect(self) -> None:
        timer, self._offline_redirect_timer = self._offline_redirect_timer, None
        if timer is not None:
            timer.cancel()

    def _disconnect_target(self) -> str | None:
        """The sink (node.name) the headset-off sound goes to, or None.

        Resolved like every saved output, with the node.name it last resolved
        to as a second chance, then the Output channel's device, then the best
        other output (redirect_target.resolve_redirect_target). A saved device
        that matches nothing — "HDMI 0" once the TV's node came up named after
        the TV — used to make the redirect a silent no-op.
        """
        settings = self.general_settings
        device = getattr(settings, 'redirect_audio_on_disconnect_device', None)
        device = device if isinstance(device, str) else ''
        try:
            sinks = list(self.pa_audio_manager.sink_list_wrapper() or [])
        except Exception as exc:
            self.logger.warning("could not list sinks for the disconnect redirect: %r", exc)
            sinks = []
        target = resolve_for_settings(settings, sinks)

        if target.source == 'device' and device:
            self._remember_disconnect_node(device, target.sink)
        if device and not target.is_users_choice:
            if not target.sink:
                # Nothing at all to send it to: hand the saved name to
                # redirect_audio, whose retries wait for a sink still
                # appearing (and which logs if none does).
                return device
            # Say it once per device value, not on every disconnect.
            if getattr(self, '_unresolved_disconnect_device', None) != device:
                self._unresolved_disconnect_device = device
                self.logger.warning(
                    "redirect on disconnect: the device '%s' matches no output right "
                    "now (unplugged, or renamed since it was picked) — sending the "
                    "sound to %s (%s) instead. The setting is kept.",
                    device, target.sink,
                    "the Output channel's device" if target.source == 'output'
                    else "best other output")
            return target.sink
        if not device:
            if not target.sink:
                self.logger.warning(
                    "redirect on disconnect is enabled but no device is "
                    "configured, and no other output is available — audio "
                    "stays where it is. Pick a device in Settings."
                )
                return None
            self.logger.info(
                "redirect on disconnect is enabled with no device configured "
                "— falling back to '%s'. Pick one in Settings to choose.",
                target.sink,
            )
        else:
            self._unresolved_disconnect_device = None
        return target.sink

    def _remember_disconnect_node(self, device: str, node_name: str | None) -> None:
        """Keep the node.name *device* resolved to, for when its nick goes stale.

        Read-modify-write of the file, as the GUI writes it too; skipped when
        the file already names another device (the user just changed it).
        """
        if not device or not node_name:
            return
        settings = self.general_settings
        if (getattr(settings, 'redirect_audio_on_disconnect_node', None) == node_name
                and getattr(settings, 'redirect_audio_on_disconnect_node_for', None) == device):
            return
        try:
            setattr(settings, 'redirect_audio_on_disconnect_node', node_name)
            setattr(settings, 'redirect_audio_on_disconnect_node_for', device)
            from arctis_sound_manager.settings import GeneralSettings
            on_disk = GeneralSettings.read_from_file()
            if on_disk.redirect_audio_on_disconnect_device != device:
                return
            on_disk.redirect_audio_on_disconnect_node = node_name
            on_disk.redirect_audio_on_disconnect_node_for = device
            on_disk.write_to_file()
        except Exception as exc:  # noqa: BLE001 — a memo, never worth failing a redirect
            self.logger.debug("could not remember the disconnect device's node: %r", exc)

    def remember_disconnect_node(self, sinks=None) -> None:
        """Remember the node.name the saved disconnect device resolves to now.

        Called at daemon start and when the device is picked, so the memo
        exists before the nick it was picked by can go stale.
        """
        settings = getattr(self, 'general_settings', None)
        device = getattr(settings, 'redirect_audio_on_disconnect_device', None)
        if not isinstance(device, str) or not device:
            return
        try:
            if sinks is None:
                sinks = self.pa_audio_manager.sink_list_wrapper()
            from arctis_sound_manager.pw_utils import resolve_device_name, sink_candidates
            node = resolve_device_name(device, sink_candidates(list(sinks or [])))
        except Exception as exc:  # noqa: BLE001
            self.logger.debug("remember_disconnect_node skipped: %r", exc)
            return
        if node:
            self._remember_disconnect_node(device, node)

    def redirect_audio_on_disconnect(self, at_start: bool = False):
        """Send the sound to the disconnect device once the headset is gone.

        Only from the headset's own sinks: an output the user picked by hand
        while the headset was off is left alone. Except *at_start* — the first
        redirect after the daemon (or PipeWire) started with the headset
        already off: the default then is whatever WirePlumber fell back to or
        a quit restored, which is how a S/PDIF jack with nothing plugged in
        became "the" output while the TV the user chose stayed silent.
        """
        if not self.general_settings.redirect_audio_on_disconnect:
            return
        redirect_device = self._disconnect_target()
        if not redirect_device:
            return

        current_default_device = self.pa_audio_manager.get_default_device()
        if current_default_device is None:
            self.pa_audio_manager.redirect_audio(redirect_device)
            self._disconnect_redirected_to = redirect_device
            return

        current_name = current_default_device.name or ''
        is_steelseries_alsa = (
            current_name.startswith('alsa_output')
            and int(current_default_device.proplist.get('device.vendor.id', '0') or '0', 16) == STEELSERIES_VENDOR_ID
        )
        is_arctis_owned = current_name in self._ARCTIS_OWNED_SINK_NAMES

        if is_steelseries_alsa or is_arctis_owned or at_start:
            if at_start and not (is_steelseries_alsa or is_arctis_owned):
                self.logger.info(
                    "headset already off at start: moving the default from %s to the "
                    "disconnect device %s", current_name, redirect_device)
            self.pa_audio_manager.redirect_audio(redirect_device)
            self._disconnect_redirected_to = redirect_device

    def follow_disconnect_target(self) -> None:
        """The disconnect device was changed, or the redirect switched on,
        while the headset is away: move the sound there now.

        It used to wait for the next disconnect. Picking another device with
        the earbuds in their case therefore did nothing, the sound stayed on
        the first pick (an unconnected jack, in the case that showed it), and
        nothing on screen said why. The sound moves only from where ASM itself
        put it, or off the headset's own channels — never from an output the
        user chose by hand since. Not in the no-headset mode, whose channels
        are the output.
        """
        settings = getattr(self, 'general_settings', None)
        if getattr(settings, 'redirect_audio_on_disconnect', False) is not True:
            return
        if getattr(self.device_config, 'generic', False) or self.is_device_online():
            return
        previous = getattr(self, '_disconnect_redirected_to', None)
        current = self.pa_audio_manager.get_default_device()
        if previous and current is not None and previous in (
                current.name, current.proplist.get('node.nick', '')):
            target = self._disconnect_target()
            if target and target != previous:
                self.logger.info("Disconnect device changed while the headset is away — "
                                 "moving the sound to %s", target)
                self.pa_audio_manager.redirect_audio(target)
                self._disconnect_redirected_to = target
            return
        self.redirect_audio_on_disconnect()

    def _fallback_disconnect_sink(self) -> str | None:
        """Best sink to fall back to when no redirect device resolves
        (redirect_target.fallback_output_sink)."""
        try:
            sinks = self.pa_audio_manager.sink_list_wrapper()
        except Exception as exc:
            self.logger.warning("could not list sinks for the disconnect fallback: %r", exc)
            return None
        return fallback_output_sink(sinks)

    def reconcile_audio_routing_for_power_state(self) -> None:
        """Re-assert audio routing to match the headset's current power state.

        On resume from sleep, PipeWire/WirePlumber re-links each stream to its
        remembered ``target.node`` once the graph settles. Media apps whose last
        target was ``Arctis_Media`` snap back onto it even while the headset is
        powered off, so audio stops reaching the external speakers/TV until the
        user toggles the headset (which fires ``redirect_audio_on_disconnect``).
        This performs that same reconciliation programmatically (issue #128).

        Both ``redirect_to_media_sink`` and ``redirect_audio_on_disconnect`` have
        their own setting guards, so this is a no-op when the user disabled the
        connect/disconnect redirection.
        """
        with self._device_lock:
            have_device = self.usb_device is not None and self.device_config is not None
        if not have_device:
            return
        if self.is_device_online():
            self.redirect_to_media_sink()
        else:
            self.redirect_audio_on_disconnect()

    def _wake_from_idle_cut(self) -> None:
        """The headset came back on: undo an idle cut now (#445).

        Until then only the watchdog restored a cut, and only once a stream
        played on a channel — so the power-on redirect ran against a graph
        whose last hop was still released, and when that hung PipeWire every
        later tick failed its pw-dump and the restore never came. A headset
        switched on is activity in its own right.
        """
        tracker = getattr(self, '_idle_tracker', None)
        if tracker is None or not tracker.wake(time.monotonic()):
            return
        if self._idle_off_minutes() <= 0:
            return  # observation only: nothing was released
        try:
            from arctis_sound_manager.sonar_to_pipewire import (
                ensure_physical_output_links, ensure_spatial_eq_links,
                spatial_channels)
            ensure_spatial_eq_links(spatial_channels())
            ensure_physical_output_links()
            self.logger.info("idle_detect: RESTORE — headset came back on, "
                             "relinked the physical output (#180, #445)")
        except Exception as exc:  # noqa: BLE001 — the watchdog repairs it next tick
            self.logger.warning("idle_detect: restore on power-on failed: %r", exc)
