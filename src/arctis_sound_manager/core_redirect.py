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
from arctis_sound_manager.constants import PULSE_AUX_NODE_NAME, PULSE_CHAT_NODE_NAME, PULSE_GAME_NODE_NAME, PULSE_MEDIA_NODE_NAME, STEELSERIES_VENDOR_ID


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

    # Exact sink names that mean "audio is going through the Arctis headset":
    # the virtual channel sinks and the full Sonar EQ pipeline (the raw
    # SteelSeries ALSA node is caught by vendor id below). If the current
    # default is one of them we fall back to the user-configured disconnect
    # device. Exact, not substring: "Arctis_Game" is also inside
    # "…SteelSeries_Arctis_GameBuds_X…" (#269).
    _ARCTIS_OWNED_SINK_NAMES = (
        PULSE_GAME_NODE_NAME, PULSE_CHAT_NODE_NAME, PULSE_MEDIA_NODE_NAME,
        PULSE_AUX_NODE_NAME,
        'effect_input.sonar-game-eq',
        'effect_input.sonar-chat-eq',
        'effect_input.sonar-media-eq',
        'effect_input.sonar-output-eq',
        'effect_input.virtual-surround-7.1-hesuvi',
        'effect_input.virtual-surround-7.1-hesuvi-media',
    )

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
                self.redirect_audio_on_disconnect()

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

    def redirect_audio_on_disconnect(self):
        if not self.general_settings.redirect_audio_on_disconnect:
            return
        redirect_device = self.general_settings.redirect_audio_on_disconnect_device
        if not redirect_device:
            # The toggle is a separate setting from the device it redirects to,
            # and that device defaults to unset. Returning here was silent: the
            # user switched the feature on, nothing ever happened, and no log
            # line said why — which reads as "the feature is broken"
            # (discussion #48). Fall back to the best non-Arctis sink instead,
            # since "send my audio somewhere else when the headset goes" is
            # unambiguous even when the somewhere was never picked.
            redirect_device = self._fallback_disconnect_sink()
            if not redirect_device:
                self.logger.warning(
                    "redirect on disconnect is enabled but no device is "
                    "configured, and no other output is available — audio "
                    "stays where it is. Pick a device in Settings."
                )
                return
            self.logger.info(
                "redirect on disconnect is enabled with no device configured "
                "— falling back to '%s'. Pick one in Settings to choose.",
                redirect_device,
            )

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

        if is_steelseries_alsa or is_arctis_owned:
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
            target = settings.redirect_audio_on_disconnect_device or self._fallback_disconnect_sink()
            if target and target != previous:
                self.logger.info("Disconnect device changed while the headset is away — "
                                 "moving the sound to %s", target)
                self.pa_audio_manager.redirect_audio(target)
                self._disconnect_redirected_to = target
            return
        self.redirect_audio_on_disconnect()

    def _fallback_disconnect_sink(self) -> str | None:
        """Best sink to fall back to when no redirect device was configured.

        Anything that is not one of ASM's own channels and not the headset
        itself — redirecting to those would either be a no-op or send the
        audio straight back where it cannot be heard. Ordered by PulseAudio's
        own idea of priority so the answer matches what the desktop would
        have picked on its own.
        """
        try:
            sinks = self.pa_audio_manager.sink_list_wrapper()
        except Exception as exc:
            self.logger.warning("could not list sinks for the disconnect fallback: %r", exc)
            return None

        candidates = []
        for sink in sinks:
            name = getattr(sink, 'name', '') or ''
            if not name:
                continue
            if name in self._ARCTIS_OWNED_SINK_NAMES:
                continue
            props = getattr(sink, 'proplist', {}) or {}
            try:
                vendor = int(props.get('device.vendor.id', '0') or '0', 16)
            except (TypeError, ValueError):
                vendor = 0
            if name.startswith('alsa_output') and vendor == STEELSERIES_VENDOR_ID:
                continue
            candidates.append((int(props.get('device.priority', 0) or 0), name))

        if not candidates:
            return None
        return max(candidates)[1]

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
