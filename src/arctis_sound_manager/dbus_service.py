# Copyright (C) 2022 Giacomo Furlan (elegos) — original work
# Copyright (C) 2026 loteran — modifications
# SPDX-License-Identifier: GPL-3.0-or-later

import asyncio
import itertools
import json
import logging
import re
import threading
from pathlib import Path
from types import SimpleNamespace

from dbus_next.aio.message_bus import MessageBus
from dbus_next.constants import MessageType, RequestNameReply
from dbus_next.message import Message
from dbus_next.service import ServiceInterface, method, signal

from arctis_sound_manager.bluetooth_host import BluetoothHostLink
from arctis_sound_manager.charging_case import status_category
from arctis_sound_manager.config import parsed_status
from arctis_sound_manager.constants import (DBUS_BUS_NAME,
                                            DBUS_CONFIG_INTERFACE_NAME,
                                            DBUS_CONFIG_OBJECT_PATH,
                                            DBUS_SETTINGS_INTERFACE_NAME,
                                            DBUS_SETTINGS_OBJECT_PATH,
                                            DBUS_STATUS_INTERFACE_NAME,
                                            DBUS_STATUS_OBJECT_PATH)
from arctis_sound_manager.core import CoreEngine
from arctis_sound_manager.pactl import TypedPulseSinkInfo
from arctis_sound_manager.settings import validate_config_setting_value
from arctis_sound_manager import device_state
from arctis_sound_manager.watch.counters import note_user_action

_MINUTES_LABEL_RE = re.compile(r"^(\d+)_minutes?$")


def _pm_shutdown_minutes(config, raw_value) -> int | None:
    """Translate a ``pm_shutdown`` slider/button-group raw value to minutes.

    Every device profile that declares ``pm_shutdown`` uses its own raw
    domain (Nova Pro Wireless: 0-6 on a slider; Arctis 7+: seconds*60 on a
    button group; other families differ again — see the device YAMLs), but
    they all label each value through ``values_mapping`` with either
    ``"never"`` or ``"<N>_minute(s)"``. Reading that label instead of the raw
    value is what makes this work across every profile without a per-device
    table here.

    Returns ``None`` when the value or its label cannot be interpreted —
    the caller must leave ``headset_idle_off_minutes`` untouched rather than
    guess.
    """
    mapping = getattr(config, "values_mapping", None) or {}
    label = mapping.get(raw_value)
    if label is None:
        return None
    if label == "never":
        return 0
    m = _MINUTES_LABEL_RE.match(str(label))
    return int(m.group(1)) if m else None


class ArctisManagerDbusConfigService(ServiceInterface):
    def __init__(self, core: CoreEngine):
        super().__init__(DBUS_CONFIG_INTERFACE_NAME)
        self.core_engine = core

    @method('ReloadConfigs')
    async def reload_configs(self) -> 'b': # type: ignore
        note_user_action('dbus:ReloadConfigs')
        await asyncio.get_running_loop().run_in_executor(
            None, self.core_engine.reload_device_configurations
        )
        return True

    @method('ApplyChannelOutputs')
    async def apply_channel_outputs(self) -> 'b':  # type: ignore
        """Re-link each channel to the device saved for it, right now.

        The GUI cannot do this itself: the enforcement passes resolve the
        headset through ``device_state``, which is populated per process by
        whichever one is talking to the USB device. Called from the GUI they
        see no device, resolve an empty target and link nothing — the switch
        silently does nothing until the daemon's next watchdog tick.

        Routing belongs to the daemon, so the GUI writes the choice and asks
        here. Nothing is recreated: only the links below the equalisers move,
        which is what makes a device switch immediate instead of a rebuild.
        """
        note_user_action('dbus:ApplyChannelOutputs')
        def _apply() -> None:
            from arctis_sound_manager.pw_utils import pw_dump_or_none
            from arctis_sound_manager.sonar_to_pipewire import (
                ensure_physical_output_links, ensure_spatial_eq_links)
            # One read for the whole pass, like the watchdog's: the hops do
            # not depend on each other. Without it every step reads the graph
            # again, and a switch took up to 4 s.
            graph = pw_dump_or_none()
            ensure_spatial_eq_links(data=graph)
            ensure_physical_output_links(data=graph)
            # Simple mode has no EQ hop: the loopbacks themselves move (#483).
            self.core_engine._link_loopbacks(
                self.core_engine.retarget_simple_loopbacks(graph))

        await asyncio.get_running_loop().run_in_executor(None, _apply)
        return True

    @method('RecreateLoopbacks')
    async def recreate_loopbacks(self) -> 'b':  # type: ignore
        """Recreate the Arctis dynamic loopbacks (Game/Chat/Media).

        Re-reads the current EQ mode from disk so Sonar ↔ simple mode
        switches are picked up.  No-op when no device is connected.
        Returns True on success (errors are logged and swallowed so the
        daemon is never crashed by a D-Bus call).
        """
        note_user_action('dbus:RecreateLoopbacks')
        await asyncio.get_running_loop().run_in_executor(
            None, self.core_engine.recreate_loopbacks
        )
        return True

    @method('RecreateLoopbacksGameMedia')
    async def recreate_loopbacks_game_media(self) -> 'b':  # type: ignore
        """Recreate only Game and Media loopbacks, leaving Chat intact.

        Chat (always 2ch) auto-reconnects after filter-chain restart without
        being recreated, so Arctis_Chat stays alive in Discord's device list.
        """
        note_user_action('dbus:RecreateLoopbacksGameMedia')
        await asyncio.get_running_loop().run_in_executor(
            None, self.core_engine.recreate_loopbacks_game_media
        )
        return True

    @method('RecreateLoopbackSingle')
    async def recreate_loopback_single(self, channel: 's') -> 'b':  # type: ignore
        """Recreate the loopback for a single channel (game or media) only.

        Used by the EQ apply-worker when only one channel's preset was edited,
        so the sibling channel's audio is not disrupted.
        """
        note_user_action('dbus:RecreateLoopbackSingle')
        await asyncio.get_running_loop().run_in_executor(
            None, self.core_engine.recreate_loopback_single, channel
        )
        return True

    @method('ResetFilterChainSafeMode')
    async def reset_filter_chain_safe_mode(self) -> 'b':  # type: ignore
        """Clear filter-chain safe mode and re-enable the EQ (issue #88).

        Triggered by the GUI 'Re-enable EQ' banner. Runs off the event loop
        since it restores configs and restarts the filter-chain service.
        """
        note_user_action('dbus:ResetFilterChainSafeMode')
        return await asyncio.get_running_loop().run_in_executor(
            None, self.core_engine.reset_filter_chain_safe_mode
        )

    @method('ApplySpatialAudio')
    async def apply_spatial_audio(self) -> 'b':  # type: ignore
        """Regenerate the HeSuVi chains from the saved Spatial Audio JSON and
        restart the filter-chain if anything changed (issue #169).

        The GUI process can't write these confs (no device registered there —
        generate_hesuvi_conf no-ops), so a moved Immersion/Distance slider only
        lands in JSON. The GUI calls this after debouncing so the daemon (which
        owns the device) rebuilds the on-disk conf(s) and applies them. Runs off
        the event loop since it may restart the filter-chain service.
        """
        note_user_action('dbus:ApplySpatialAudio')
        await asyncio.get_running_loop().run_in_executor(
            None, self.core_engine.apply_spatial_audio
        )
        return True

    @method('RegenerateHesuvi')
    async def regenerate_hesuvi(self) -> 'b':  # type: ignore
        """Rewrite the HeSuVi conf(s) from saved state, without restarting
        the filter-chain (issue #237).

        Used by an Apply-All (profile switch, or a Volume Boost change) that
        is about to restart the filter-chain itself right after — regenerating
        via ApplySpatialAudio there would restart it a second, racing time.
        """
        note_user_action('dbus:RegenerateHesuvi')
        return await asyncio.get_running_loop().run_in_executor(
            None, self.core_engine.regenerate_hesuvi
        )

def chat_mix_summary(pulse=None, channels: list[str] | None = None) -> dict:
    """``{"channels", "chat", "included"}``: the included channels' mix level
    (their average, as the ChatMix bar shows it) and Chat's; ``{}`` if unknown."""
    from arctis_sound_manager.pactl import mix_stream_levels, summarize_mix
    if channels is None:
        try:
            from arctis_sound_manager.settings import GeneralSettings
            channels = GeneralSettings.read_from_file().chatmix_channels_or_default()
        except Exception:  # noqa: BLE001
            channels = ['game']
    try:
        if pulse is None:
            import pulsectl
            from arctis_sound_manager import shared_pulse
            with shared_pulse.connection() as p:
                levels = mix_stream_levels(p)
        else:
            levels = mix_stream_levels(pulse)
    except Exception:  # noqa: BLE001 — Pulse away: nothing to report
        return {}
    return summarize_mix(levels, channels)


class ArctisManagerDbusStatusService(ServiceInterface):
    def __init__(self, core: CoreEngine):
        super().__init__(DBUS_STATUS_INTERFACE_NAME)
        self.core_engine = core
        self.bluetooth_host = BluetoothHostLink()

    @method('GetStatus')
    def get_status(self) -> 's': # type: ignore
        return self.status_json()

    @signal('StatusChanged')
    def status_changed(self, payload: str) -> 's': # type: ignore
        """Carries the new GetStatus payload, so a listener (the Plasma
        widget) does not have to call back. Emitted by
        DbusManager._watch_status, only when that payload changed."""
        return payload

    @method('GetChatMix')
    def get_chat_mix(self) -> 's': # type: ignore
        """The ChatMix balance, for the tray tooltip and the Plasma widget:
        ``{"channels": 0-100, "chat": 0-100, "included": [...]}`` or ``{}``
        when the mix streams are not there. Read off the streams, ducking
        divided out, so it is the user's mix whoever set it (dial or bar)."""
        return json.dumps(chat_mix_summary())

    @method('GetHealth')
    def get_health(self) -> 's': # type: ignore
        # Only the GUI calls this, and only while its page is visible: the
        # moment the settings notes are actually seen (HealthChanged is not).
        try:
            self.core_engine.note_settings_findings_seen()
        except Exception:  # noqa: BLE001
            pass
        return self.health_json()

    @method('GetWatchSummary')
    def get_watch_summary(self) -> 's': # type: ignore
        """Behaviour watch: {"enabled", "findings" (read from the findings
        files of every role), "spot" (this daemon's own counters, last 15
        minutes)}. Read-only; used by `asm-cli watch status`, the Settings
        page and the bug report."""
        from arctis_sound_manager.watch.report import daemon_summary
        return daemon_summary()

    @method('RepairAudio')
    async def repair_audio(self) -> 's': # type: ignore
        """Restart filter-chain then WirePlumber now (never PipeWire),
        bypassing the automatic repair's cooldown and hourly limit."""
        note_user_action('dbus:RepairAudio')
        try:
            health = self.core_engine.get_audio_health()
            result = await asyncio.get_running_loop().run_in_executor(None, health.repair_now)
        except Exception as e:  # noqa: BLE001
            result = {"ok": False, "steps": [], "error": repr(e)}
        return json.dumps(result)

    @signal('HealthChanged')
    def health_changed(self, payload: str) -> 's': # type: ignore
        """Carries the new GetHealth payload. Emitted by
        DbusManager._watch_health, only when it changed."""
        return payload

    def health_json(self) -> str:
        return self.core_engine.audio_health_json()

    def status_json(self) -> str:
        """GetStatus's payload. Separate from the D-Bus method because
        dbus_next's @method wrapper drops the return value when called from
        Python, and the watcher needs it."""
        status, config = self.core_engine.device_status, self.core_engine.device_config
        if not config:
            return json.dumps({})

        # A profile with no `status` block at all (no status.request is known
        # for the family, so battery and connection state are simply not
        # available — gamebuds.yaml was exactly this until issue #202 got it
        # a real status block) used to return here, empty — jumping over the
        # sentinel below, which exists for exactly this case and says so.
        # Every GUI surface then read "No device detected" while the headset
        # was connected, its settings applied and its audio played (#202).
        # Fall through instead: with the device initialised, the sentinel
        # answers "online", which is the whole truth we have about it.
        if not config.status and not self.core_engine._device_ready:
            return json.dumps({})
        if not config.status:
            return json.dumps(
                {'headset': {'headset_power_status': {'value': 'online',
                                                      'type': 'label'}}})

        # No status packet has been parsed yet. The sentinel below exists for
        # devices that have no way to report a power state at all — an
        # always-connected wired headset like the Nova 3 — where "nothing
        # parsed" really does mean "connected, nothing to say".
        #
        # It used to be sent for *every* device, which is how #198 became
        # unreadable. On a Nova Pro Wireless whose command channel answered
        # nothing, this claimed "online" while the OLED on the same device
        # showed "Offline" (it reads core.device_status directly and saw the
        # empty dict it really is), with no battery on either. Two surfaces,
        # opposite answers, same state — and this was the one inventing a
        # reading. The reporter's entire GetStatus payload was this literal,
        # character for character.
        #
        # A device that reports its power state and has told us nothing is a
        # device we know nothing about, and saying so is what lets a broken
        # command channel be seen instead of papered over.
        if not status and self.core_engine._device_ready:
            online_var = getattr(config.online_status, 'status_variable', None)
            if online_var:
                return json.dumps({})
            return json.dumps({'headset': {'headset_power_status': {
                'value': 'online', 'type': 'label'}}})

        if not status:
            return json.dumps({})

        result = {}
        raw_status = parsed_status(self.core_engine.device_status, self.core_engine.device_config)
        for category, status_list in config.status.representation.items():
            result[category] = {}
            for status in status_list:
                if status in raw_status:
                    result[category][status] = {
                        'value': raw_status[status],
                        'type': 'label' if isinstance(raw_status[status], str) else config.status_parse[status].type.value
                    }
            if not result[category]:
                del result[category]

        # Which device holds the Bluetooth link. Left out while unknown, so a
        # machine without BlueZ shows nothing rather than a guess.
        bluetooth = result.get('bluetooth', {})
        host = getattr(self, 'bluetooth_host', None)
        if (host is not None and host.linked is not None
                and bluetooth.get('bluetooth_connection', {}).get('value') == 'connected'):
            bluetooth['bluetooth_device'] = {
                'value': 'this_computer' if host.linked else 'other_device',
                'type': 'label'}

        # If the online_status variable parsed to None (unknown byte offset in
        # YAML), substitute "online" so the GUI shows Connected while the
        # device is functioning normally.
        online_var = getattr(config.online_status, 'status_variable', None)
        online_val = getattr(config.online_status, 'online_value', 'online')
        if online_var and self.core_engine._device_ready:
            for cat_dict in result.values():
                entry = cat_dict.get(online_var)
                if entry and entry.get('value') is None:
                    entry['value'] = online_val
                    entry['type'] = 'label'

        # Devices with no online_status block (e.g. always-connected wired
        # headsets like the Nova 3) produce an empty result dict because their
        # representation is also empty. When the daemon has successfully
        # initialised the device (_device_ready=True), inject a minimal
        # "online" sentinel so the GUI shows Connected rather than
        # "No device detected".
        #
        # `not online_var` is the part that was missing, and it cost a whole
        # investigation (#198). On a headset that *does* report its power state,
        # an empty result does not mean "connected, nothing to say" — it means
        # nothing was read from the device at all, which is exactly what
        # happens when the command channel times out. Claiming "online" there
        # produced a window saying Connected next to an OLED saying Offline
        # (which reads core.device_status directly and saw the empty dict), and
        # no battery anywhere. Two surfaces, opposite answers, same state.
        #
        # So the sentinel now only covers what its comment always described:
        # devices that have no way to report a power state. Everything else
        # reports the truth, which is that we know nothing yet.
        if not result and self.core_engine._device_ready and not online_var:
            result = {'headset': {'headset_power_status': {'value': 'online', 'type': 'label'}}}

        # Only while the case is plugged in — absent, not "unknown", otherwise.
        case_monitor = getattr(self.core_engine, 'charging_case', None)
        case_state = case_monitor.state_for(config) if case_monitor else {}
        if case_state:
            result['charging_case'] = status_category(case_state)

        return json.dumps(result)


def build_sink_options(sinks, list_name: str) -> list[dict[str, str]]:
    """Build the {id, name} options for the device pickers.

    `node.nick` and `node.description` are both optional PipeWire properties.
    A sink missing them used to fall through the `if id and name` guard and
    disappear from the list without a word — which is how an ordinary output
    ends up "not in the list" (Bluetooth speakers in #134, desktop speakers in
    #146). Both now fall back to `node.name`, which always exists, then to
    pulsectl's own description for the label.

    The id stays whatever the resolvers already understand: home_page,
    sonar_page, pactl and systray all match `node.nick` OR `node.name`, so an
    id stored as a node.name round-trips. Sinks that already declare their
    metadata keep the exact same id as before — saved settings are unaffected.

    For `external_audio_devices` only physical sinks are listed, ALSA and
    Bluetooth alike. The headset itself is included: pointing the Output
    channel at it is a deliberate, supported setup (#139). ASM still never
    auto-selects it — that stays gated by is_external_output_sink()'s default.

    A nick several sinks share is no id at all: every output of one USB card
    is "USB Audio" (WirePlumber's alsa.lua), so only the first one was listed
    and the setting resolved to it whichever the user meant (#339). Those
    sinks get their node.name instead.
    """
    from arctis_sound_manager.pw_utils import is_external_output_sink

    listed = []
    for sink in sinks:
        node_name = sink.proplist.get('node.name', '')
        if list_name == 'external_audio_devices' and not is_external_output_sink(
            SimpleNamespace(name=node_name, proplist=sink.proplist),
            allow_headset=True,
        ):
            continue
        listed.append((sink, node_name))

    # Nicks one card's outputs share, suffixed or not, are no identity:
    # those sinks are stored by node.name and labelled in full (pw_utils).
    from arctis_sound_manager.pw_utils import sink_identity, sink_label, unstable_nicks
    unstable = unstable_nicks(sinks)

    result: list[dict[str, str]] = []
    for sink, node_name in listed:
        identifier = sink_identity(sink, unstable) or node_name
        name = sink_label(sink, unstable) or node_name

        if identifier and name and not any(r['id'] == identifier for r in result):
            result.append({'id': identifier, 'name': name})
    return result


class ArctisManagerDbusSettingsService(ServiceInterface):
    _GENERIC_REAPPLY_SETTINGS = ('generic_device_mode', 'generic_output_device',
                                 'generic_input_device')

    def __init__(self, core: CoreEngine):
        super().__init__(DBUS_SETTINGS_INTERFACE_NAME)
        self.core_engine = core
        self.logger = logging.getLogger('ArctisManagerDbusSettingsService')

    @method('GetSettings')
    def get_settings(self) -> 's': # type: ignore
        gs = self.core_engine.general_settings
        settings = {
            'general': gs.to_dict(),
            'can_restore_device_setting': True,
            # True when kernel_detach hit EACCES on the current device — the
            # GUI uses this to surface UdevRulesDialog(mode="reload").
            'permission_error': bool(getattr(self.core_engine, 'permission_error', False)),
            'device': {},
            'dac': {k: getattr(gs, k) for k in (
                'oled_brightness', 'oled_screen_timeout', 'oled_scroll_speed', 'oled_eq_scroll_speed', 'oled_custom_display',
                'oled_show_time', 'oled_time_24h', 'oled_show_battery', 'oled_show_profile',
                'oled_show_eq', 'oled_show_mic_status', 'oled_show_sonar_mode', 'oled_show_eq_chat',
                'oled_show_media', 'oled_show_spare_battery', 'oled_show_anc', 'oled_off_when_away',
                'oled_show_weather_city', 'oled_display_order',
                'oled_font_time', 'oled_font_battery', 'oled_font_mic', 'oled_font_profile',
                'oled_font_eq', 'oled_font_eq_chat', 'oled_font_media', 'oled_font_sonar_mode',
                'oled_font_spare_battery', 'oled_font_anc', 'oled_font_weather_temp',
                'weather_enabled', 'weather_location', 'weather_units', 'weather_city_display',
            )},
            'settings_config': {
                config.name: config.to_dict()
                for config in gs.settings_config
            },
            'dac_settings_config': {
                config.name: config.to_dict()
                for config in gs.dac_settings_config
            },
        }

        generic = self.core_engine.generic_devices() if hasattr(self.core_engine, 'generic_devices') else None
        if generic is not None:
            settings['generic_device'] = generic
        if self.core_engine.device_config:
            # Node names, including in generic mode where there are no HID
            # settings. Chat can be a different PCM from Game on one card.
            settings['physical_out'] = device_state.get_physical_out_game()
            settings['physical_out_chat'] = device_state.get_physical_out_chat()
            settings['physical_in'] = device_state.get_physical_in()
        if self.core_engine.device_config and self.core_engine.device_settings:
            settings.update({'device': self.core_engine.device_settings.settings})
            settings['settings_config'].update({
                config.name: config.to_dict()
                for config in list(itertools.chain.from_iterable(
                    self.core_engine.device_config.settings.values()
                ))
            })
            settings['station_settings_config'] = {
                config.name: config.to_dict()
                for config in self.core_engine.device_config.settings.get('station', [])
            }
            # Expose device identification for the GUI (headset page, telemetry)
            settings['device_name'] = device_state.get_device_name()
            settings['vendor_id']   = f"0x{self.core_engine.device_config.vendor_id:04x}"
            settings['product_id']  = (
                f"0x{self.core_engine.usb_device.idProduct:04x}"
                if self.core_engine.usb_device else ""
            )
            # The DAC page is the OLED's settings. A base with a status section
            # but no screen profile (Arctis Pro Wireless: spare battery only,
            # #305) would get a page of controls that drive nothing. Same for a
            # screen whose pixel layout is not confirmed yet: the daemon leaves
            # it alone.
            settings['has_dac'] = (
                self.core_engine.device_config.status is not None
                and 'gamedac' in self.core_engine.device_config.status.representation
                and self.core_engine.device_config.oled is not None
                and self.core_engine.device_config.oled.verified
            )
            # Whether the custom 10-band EQ has anything to write to. Headsets
            # without an on-device EQ must not be offered those sliders — the
            # command simply doesn't exist for them (#146).
            # Ask the engine rather than testing one field: families whose EQ
            # takes a parametric payload declare `format` and no `command`, and
            # checking only the latter hid the control from the very headsets
            # the parametric support was written for (reported in #146).
            settings['has_hardware_eq'] = self.core_engine.has_hardware_eq()
            config = self.core_engine.device_config
            settings['hardware_eq_range_db'] = (
                config.hardware_eq_range_db if config is not None else 10)

        return json.dumps(settings)
    
    @method('SendEqCommand')
    def send_eq_command(self, bands_json: 's') -> 'b': # type: ignore
        note_user_action('dbus:SendEqCommand')
        try:
            bands = json.loads(bands_json)
            if not isinstance(bands, list) or len(bands) != 10:
                return False
            # Validate BEFORE persisting (CHA-13). The old order wrote the
            # array to eq_bands.json and only then handed it to the engine, so
            # an out-of-domain curve was replayed by _apply_stored_eq() at
            # every daemon start — the file outlived the call that produced it.
            from arctis_sound_manager.core import sanitise_eq_bands
            config = self.core_engine.device_config
            bands = sanitise_eq_bands(
                bands, self.logger,
                config.hardware_eq_range_db if config is not None else 10)
            if bands is None:
                return False
            eq_file = Path.home() / '.config' / 'arctis_manager' / 'eq_bands.json'
            eq_file.parent.mkdir(parents=True, exist_ok=True)
            eq_file.write_text(json.dumps(bands))
            self.core_engine.send_eq_command(bands)
            return True
        except Exception as e:
            self.logger.error(f'SendEqCommand error: {e}')
            return False

    @method('ReadHardwareEq')
    async def read_hardware_eq(self) -> 's': # type: ignore
        """Read the parametric EQ curve back from the headset (issue #146).

        Runs on the daemon's own event loop — the same one that already owns
        the USB listen endpoint — via CoreEngine.read_hardware_eq(), which
        awaits the reply instead of racing the daemon's continuous status
        polling for it. asm-cli calls this rather than opening its own USB
        handle, since the daemon holds the interface claimed exclusively.
        """
        note_user_action('dbus:ReadHardwareEq')
        try:
            result = await self.core_engine.read_hardware_eq()
        except Exception as e:
            self.logger.error(f'ReadHardwareEq error: {e}')
            result = {'ok': False, 'error': f'internal_error: {e!r}'}
        return json.dumps(result)

    @method('ProbeDevice')
    async def probe_device(self) -> 's': # type: ignore
        """Send the profile's read-only probe queries, return the raw replies.

        Same reason as ReadHardwareEq for going through the daemon: it holds
        the interface and is the only reader of the listen endpoint.
        """
        note_user_action('dbus:ProbeDevice')
        try:
            result = await self.core_engine.probe_device()
        except Exception as e:
            self.logger.error(f'ProbeDevice error: {e}')
            result = {'ok': False, 'error': f'internal_error: {e!r}'}
        return json.dumps(result)

    @method('GetEqBands')
    def get_eq_bands(self) -> 's': # type: ignore
        eq_file = Path.home() / '.config' / 'arctis_manager' / 'eq_bands.json'
        if eq_file.exists():
            return eq_file.read_text()
        return json.dumps([20] * 10)

    def _save_device_setting(self, setting: str, value: str | None) -> None:
        # The GUI can change the theme while the daemon is running. Write
        # just the changed field on top of the latest settings from disk.
        from arctis_sound_manager.settings import GeneralSettings
        saved = GeneralSettings.read_from_file()
        setattr(saved, setting, value)
        saved.write_to_file()
        setattr(self.core_engine.general_settings, setting, value)

    @method('RestoreDeviceSetting')
    async def restore_device_setting(self, setting: 's', request: 's') -> 'b':  # type: ignore
        """Undo a failed device switch unless a newer selection has replaced it."""
        if setting not in ("external_output_device", "micro_input_source"):
            return False
        try:
            data = json.loads(request)
            expected, previous = data["expected"], data["previous"]
            auto_target = data.get("auto_target")
        except (ValueError, KeyError, TypeError):
            return False
        if not isinstance(expected, str) or not expected:
            return False
        if previous is not None and not isinstance(previous, str):
            return False
        if auto_target is not None and (
            setting != "external_output_device" or previous or not isinstance(auto_target, str)
        ):
            return False
        # SetSetting runs on this same bus loop. No await between the
        # comparison and the write, including for a concurrent GUI edit.
        gs = self.core_engine.general_settings
        if getattr(gs, setting) != expected:
            return False
        self._save_device_setting(setting, previous)
        if auto_target:
            from arctis_sound_manager.sonar_to_pipewire import restore_automatic_output
            await asyncio.get_running_loop().run_in_executor(
                None, restore_automatic_output, auto_target)
        return True

    @method('SetSetting')
    def set_setting(self, setting: 's', value: 's') -> 'b': # type: ignore
        note_user_action('dbus:SetSetting')
        try:
            value = json.loads(value)
        except json.JSONDecodeError as e:
            self.logger.error(f'SetSetting: error while parsing JSON value ({value}): {e}')

            return False

        # Special case: weather settings (no ConfigSetting entry — managed via
        # SetWeatherSettings, but also written individually by the GUI on some paths)
        _WEATHER_TYPES: dict[str, type] = {
            'weather_enabled': bool,
            'weather_location': str,
            'weather_lat': float,
            'weather_lon': float,
            'weather_units': str,
            'weather_city_display': str,
        }
        if setting in _WEATHER_TYPES:
            expected = _WEATHER_TYPES[setting]
            if not isinstance(value, expected):
                self.logger.error(
                    'SetSetting %s: type mismatch (got %s, expected %s)',
                    setting, type(value).__name__, expected.__name__,
                )
                return False
            setattr(self.core_engine.general_settings, setting, value)
            self.core_engine.general_settings.write_to_file()
            return True

        # Special case: font size settings (int, no ConfigSetting entry)
        _FONT_SIZE_KEYS = {
            'oled_font_time', 'oled_font_battery', 'oled_font_mic', 'oled_font_profile',
            'oled_font_eq', 'oled_font_eq_chat', 'oled_font_media',
            'oled_font_sonar_mode', 'oled_font_weather_temp',
            'oled_font_spare_battery', 'oled_font_anc',
        }
        if setting in _FONT_SIZE_KEYS:
            if not isinstance(value, int) or not (7 <= value <= 30):
                return False
            setattr(self.core_engine.general_settings, setting, value)
            self.core_engine.general_settings.write_to_file()
            return True

        # Special case: list settings not covered by ConfigSetting
        if setting == 'oled_display_order':
            gs = self.core_engine.general_settings
            if not isinstance(value, list):
                return False
            gs.oled_display_order = value
            gs.write_to_file()
            return True

        # Special case: weather keys written by the weather service — no ConfigSetting entry
        _WEATHER_KEYS = {
            'weather_enabled', 'weather_location', 'weather_lat', 'weather_lon',
            'weather_units', 'weather_city_display',
        }
        if setting in _WEATHER_KEYS:
            setattr(self.core_engine.general_settings, setting, value)
            self.core_engine.general_settings.write_to_file()
            return True

        # Special case: HRIR profile selection (no ConfigSetting — GUI uses its own QComboBox)
        if setting == 'hrir_id':
            from arctis_sound_manager.hrir_catalog import is_valid_hrir_id
            gs = self.core_engine.general_settings
            if value is not None and (not isinstance(value, str) or not is_valid_hrir_id(value)):
                # CHA-12: hrir_id used to reach package_hrir_path() with only
                # an isinstance(str) check, so "../../../../tmp/x/sine" (or
                # any other id not in the bundled catalogue) escaped
                # hrir_assets/, made an arbitrary file "the HRIR", and left
                # the convolver unable to load — silencing Spatial Audio for
                # Game and Media. Only ids the catalogue actually knows are
                # accepted; the caller falls back to the bundled default.
                self.logger.error('SetSetting hrir_id: unknown id %r', value)
                return False
            gs.hrir_id = value
            gs.write_to_file()
            from arctis_sound_manager.sonar_to_pipewire import apply_hrir_choice
            apply_hrir_choice(value)
            return True

        # Special case: Aux channel toggle (no ConfigSetting entry — GUI uses
        # its own dedicated button, not the generic settings_config widget
        # system). Without this special case, `aux_enabled` still matches
        # `setting in general_settings_keys` below (it's a GeneralSettings
        # field) but has no ConfigSetting, so the generic path's
        # `if not config:` branch always fired, logged "Unknown general
        # setting configuration: aux_enabled" and returned False before ever
        # writing the value or reconfiguring the virtual sinks. And without
        # the reconfigure below, the mixer showed the channel while no
        # Arctis_Aux sink existed — the "A" button then had nowhere to move a
        # stream to and silently did nothing until the next daemon start
        # (#209).
        if setting in ('output_balance_enabled', 'output_volume_left', 'output_volume_right'):
            gs = self.core_engine.general_settings
            if setting == 'output_balance_enabled':
                if not isinstance(value, bool):
                    self.logger.error('SetSetting %s: expected bool, got %r', setting, value)
                    return False
            elif isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 100:
                self.logger.error('SetSetting %s: expected 0-100, got %r', setting, value)
                return False
            from arctis_sound_manager import output_balance
            from arctis_sound_manager.settings import GeneralSettings
            before = output_balance.levels(gs)
            setattr(gs, setting, value)
            # Read-modify-write: the GUI writes this file too (the theme), and
            # writing the daemon's start-up copy back would undo its changes.
            on_disk = GeneralSettings.read_from_file()
            setattr(on_disk, setting, value)
            on_disk.write_to_file()
            threading.Thread(target=self.core_engine.apply_output_balance, args=(before,),
                             name='asm-output-balance', daemon=True).start()
            return True

        if setting == 'aux_enabled':
            gs = self.core_engine.general_settings
            if not isinstance(value, bool):
                self.logger.error('SetSetting aux_enabled: expected bool, got %r', value)
                return False
            gs.aux_enabled = value
            gs.write_to_file()
            self.logger.info(
                "aux_enabled set to %r — reconfiguring virtual sinks", value)
            threading.Thread(
                target=self.core_engine.configure_virtual_sinks,
                name='asm-aux-channel-toggle',
                daemon=True,
            ).start()
            return True

        # Special case: Streamer mode (no ConfigSetting entry, same reasoning
        # as aux_enabled above). The toggle has to create or remove the
        # stream-mix conf and restart the filter-chain, which blocks, so it
        # runs off the D-Bus loop.
        if setting == 'streamer_mode':
            gs = self.core_engine.general_settings
            if not isinstance(value, bool):
                self.logger.error('SetSetting streamer_mode: expected bool, got %r', value)
                return False
            gs.streamer_mode = value
            gs.write_to_file()
            self.logger.info("streamer_mode set to %r — applying", value)
            threading.Thread(
                target=self.core_engine.apply_streamer_mode,
                name='asm-streamer-mode-toggle',
                daemon=True,
            ).start()
            return True

        # Special case: ChatMix channels (#249/#269, no ConfigSetting entry —
        # the GUI toggles this from a per-card checkbox, not the generic
        # settings_config widget system). Only affects the next
        # manage_mix_change() tick — no virtual sinks to rebuild, unlike
        # aux_enabled above.
        if setting == 'chatmix_channels':
            gs = self.core_engine.general_settings
            valid_members = {'game', 'media', 'aux'}
            if not isinstance(value, list) or not all(
                isinstance(v, str) and v in valid_members for v in value
            ):
                self.logger.error(
                    'SetSetting chatmix_channels: expected a list of '
                    "'game'/'media'/'aux', got %r", value,
                )
                return False
            # Never persist an empty selection: the bar/dial must always
            # drive something (#269). Mirrors
            # GeneralSettings.chatmix_channels_or_default()'s fallback.
            gs.chatmix_channels = value or ['game']
            gs.write_to_file()
            return True

        # Automatic ducking: read by the ducking thread on its next check, so
        # writing the setting is all there is to do.
        if setting == 'ducking_enabled':
            if not isinstance(value, bool):
                self.logger.error('SetSetting ducking_enabled: expected bool, got %r', value)
                return False
            gs = self.core_engine.general_settings
            gs.ducking_enabled = value
            gs.write_to_file()
            return True
        if setting == 'ducking_amount_db':
            from arctis_sound_manager.ducking import AMOUNT_RANGE
            if isinstance(value, bool) or not isinstance(value, (int, float)) \
                    or not AMOUNT_RANGE[0] <= value <= AMOUNT_RANGE[1]:
                self.logger.error('SetSetting ducking_amount_db: expected %d-%d, got %r',
                                  *AMOUNT_RANGE, value)
                return False
            gs = self.core_engine.general_settings
            gs.ducking_amount_db = int(value)
            gs.write_to_file()
            return True

        general_settings_keys = self.core_engine.general_settings.to_dict().keys()
        if setting in general_settings_keys:
            gs = self.core_engine.general_settings
            config = next(
                (c for c in [*gs.settings_config, *gs.dac_settings_config] if c.name == setting),
                None,
            )
            if not config:
                self.logger.error(f'Unknown general setting configuration: {setting}')
                return False
            
            if not validate_config_setting_value(config, value):
                # CHA-2 / CHA-8: this used to be
                # `not isinstance(value, type(config.default_value))`, which
                # (a) was skipped entirely for every SELECT setting, whose
                # default_value is None, and (b) let a bool through an
                # int-typed check (isinstance(True, int) is True), so
                # SetSetting pipewire_quantum "true" reached
                # apply_force_quantum(1) and forced PipeWire's global
                # quantum system-wide. Validation now comes from the
                # setting's declared SettingType/domain instead.
                self.logger.error(
                    'SetSetting %s: value %r rejected for a %s setting',
                    setting, value, config.type,
                )
                return False

            if setting in ("external_output_device", "micro_input_source"):
                self._save_device_setting(setting, value)
                return True
            setattr(self.core_engine.general_settings, setting, value)
            self.core_engine.general_settings.write_to_file()

            if setting == 'pipewire_quantum':
                from arctis_sound_manager.pw_utils import apply_force_quantum
                apply_force_quantum(int(value))

            if setting in ('redirect_audio_on_disconnect', 'redirect_audio_on_disconnect_device'):
                # Chosen while the headset is away: follow it now, not at the
                # next disconnect. A default-sink change and a stream move —
                # quick, and done here rather than on a thread that could
                # still be touching PulseAudio after the call returned.
                try:
                    # Note the node.name the new pick resolves to while its
                    # sink is here: its nick may not match it later.
                    if setting == 'redirect_audio_on_disconnect_device':
                        self.core_engine.remember_disconnect_node()
                    self.core_engine.follow_disconnect_target()
                except Exception:
                    self.logger.warning("Could not follow the new disconnect device", exc_info=True)

            if setting == 'usb_transport':
                # Re-acquire the headset with the other transport: hand the
                # interfaces back (libusb) or close the nodes (hidraw), then
                # take it again. Same background-thread reasoning as below.
                self.logger.info("usb_transport set to %r — re-acquiring the headset", value)
                threading.Thread(
                    target=self.core_engine.configure_virtual_sinks,
                    name='asm-usb-transport-switch',
                    daemon=True,
                ).start()

            if setting == 'preferred_device':
                # Apply the new preference right away instead of waiting for the
                # next daemon start (issue #199, part 3). configure_virtual_sinks()
                # does blocking USB/PipeWire work and serialises on
                # CoreEngine._detect_lock, so it runs off a background thread
                # rather than on the D-Bus event loop — the same reasoning that
                # already has ReloadConfigs go through run_in_executor.
                self.logger.info(
                    "preferred_device set to %r — reconfiguring virtual sinks", value)
                threading.Thread(
                    target=self.core_engine.configure_virtual_sinks,
                    name='asm-preferred-device-switch',
                    daemon=True,
                ).start()

            if setting in self._GENERIC_REAPPLY_SETTINGS:
                # No-headset (generic) mode builds its channels from these
                # settings only inside configure_virtual_sinks(); without a
                # re-run the pick sat unapplied until the next daemon start.
                # The mode switch itself must re-run too (on or off).
                generic_on = getattr(self.core_engine.general_settings,
                                     'generic_device_mode', False)
                if setting == 'generic_device_mode' or generic_on:
                    self.logger.info(
                        "%s set to %r — reconfiguring virtual sinks", setting, value)
                    threading.Thread(
                        target=self.core_engine.configure_virtual_sinks,
                        name='asm-generic-settings-switch',
                        daemon=True,
                    ).start()

            _oled = self.core_engine.oled_manager
            if _oled is not None:
                if setting == 'oled_brightness':
                    _oled.set_brightness(int(value))
                elif setting == 'oled_custom_display':
                    _oled.set_custom_display(bool(value))
                elif setting.startswith('oled_'):
                    # Any other OLED element/layout/font/scroll setting: redraw
                    # live so the change shows immediately, instead of only
                    # after toggling Custom Display off and on again (#172).
                    _oled.refresh()

            return True
        
        if self.core_engine.device_config and self.core_engine.device_settings:
            device_settings_keys = self.core_engine.device_settings.settings.keys()
            if setting in device_settings_keys:
                config = next((config for section in self.core_engine.device_config.settings.keys() for config in self.core_engine.device_config.settings[section] if config.name == setting), None)
                if not config:
                    self.logger.error(f'Unknown device setting configuration: {setting}')
                    return False
                
                if not isinstance(value, type(config.default_value)):
                    self.logger.error(f'Value type mismatch: {type(config.default_value)} != {type(value)}')
                    return False

                self.core_engine.device_settings.settings[setting] = value
                self.core_engine.device_settings.write_to_file()

                if setting == 'pm_shutdown':
                    # #180: the hardware auto-off timer can only fire once ASM
                    # stops feeding the device (idle_detect.py) — link this
                    # slider to that too, so one control sets both instead of
                    # requiring the settings file to be edited by hand.
                    # "Never" (0 minutes) disables ASM's own cutdown as well;
                    # no device profile's raw value domain matches minutes
                    # directly (see _pm_shutdown_minutes), so the label in
                    # values_mapping is what actually carries the meaning.
                    minutes = _pm_shutdown_minutes(config, value)
                    if minutes is None:
                        self.logger.warning(
                            "SetSetting pm_shutdown: could not read a minutes "
                            "value from %r for device %r — leaving "
                            "headset_idle_off_minutes untouched",
                            value, getattr(self.core_engine.device_config, 'name', '?'),
                        )
                    else:
                        gs = self.core_engine.general_settings
                        gs.headset_idle_off_minutes = minutes
                        gs.write_to_file()

                return True

        return False

    @method('ShowSplash')
    def show_splash(self) -> 'b': # type: ignore
        note_user_action('dbus:ShowSplash')
        if self.core_engine.oled_manager is not None:
            self.core_engine.oled_manager._show_splash()
            return True
        return False

    @method('SetWeatherSettings')
    def set_weather_settings(self, enabled: 'b', location: 's', units: 's') -> 's': # type: ignore
        """Geocode *location* (if changed), persist all weather settings, return JSON result.

        Returns JSON: {"ok": true, "city": "Paris", "lat": 48.85, "lon": 2.35}
                  or  {"ok": false, "error": "City not found"}
        """
        note_user_action('dbus:SetWeatherSettings')
        from arctis_sound_manager.weather_service import WeatherService
        gs = self.core_engine.general_settings

        result: dict = {"ok": True, "city": gs.weather_city_display}

        # Geocode only when location string actually changed
        if location and location != gs.weather_location:
            svc = WeatherService()
            geo = svc.geocode(location)
            if geo is None:
                return json.dumps({"ok": False, "error": "City not found"})
            gs.weather_lat = geo.lat
            gs.weather_lon = geo.lon
            gs.weather_city_display = geo.display_name
            result["city"] = geo.display_name
            result["lat"] = geo.lat
            result["lon"] = geo.lon
            if self.core_engine.oled_manager:
                self.core_engine.oled_manager.invalidate_weather_cache()

        gs.weather_enabled = enabled
        gs.weather_location = location
        gs.weather_units = units
        gs.write_to_file()

        if self.core_engine.oled_manager:
            self.core_engine.oled_manager.invalidate_weather_cache()
            # Redraw live so a weather change (toggle, city, units) shows now
            # rather than only after flipping Custom Display off and on (#172).
            self.core_engine.oled_manager.refresh()

        return json.dumps(result)

    @method('GetListOptions')
    def get_list_options(self, list_name: 's') -> 's': # type: ignore
        result = []
        if list_name in ('pulse_audio_devices', 'external_audio_devices'):
            result = build_sink_options(
                self.core_engine.pa_audio_manager.sink_list_wrapper(), list_name)
        elif list_name == 'hrir_files':
            from arctis_sound_manager.hrir_catalog import list_hrir_options
            result = list_hrir_options()
        elif list_name == 'pulse_audio_sources':
            result = self._get_pulse_audio_sources_options()
        elif list_name == 'connected_arctis_devices':
            # Issue #199: only devices actually detected right now, never the
            # full profile catalogue — a headset nobody owns must not appear.
            result = self.core_engine.list_connected_devices()

        return json.dumps(result)

    def _get_pulse_audio_sources_options(self) -> list[dict[str, str]]:
        """Options for the Sonar Micro EQ input source setting (issue #131).

        Two synthetic entries come first — "auto" (Arctis mic, matches the
        issue #127 enforcement) and "manual" (stop enforcing, let qpwgraph
        routing stick) — followed by every real, non-monitor, non-ASM input
        source. The id is always the source's ``node.name`` (not its nick):
        that's what :func:`pw_utils.ensure_capture_link` matches against.
        """
        try:
            from arctis_sound_manager.i18n import I18n
            auto_label = I18n.translate('settings_values', 'micro_source_auto')
            manual_label = I18n.translate('settings_values', 'micro_source_manual')
        except Exception:
            auto_label = 'Arctis microphone (default)'
            manual_label = "Manual routing (don't force)"

        # "Auto" is the current device's own microphone; say which, or that
        # there is none — it read "Arctis microphone" with no Arctis attached.
        try:
            generic = self.core_engine.generic_devices()
            if isinstance(generic, dict):
                auto_label = (I18n.translate('settings_values', 'micro_source_auto_generic')
                              .format(device=generic.get('input') or '—'))
            elif self.core_engine.device_config is None:
                auto_label = I18n.translate('settings_values', 'micro_source_auto_absent')
        except Exception:
            pass

        result: list[dict[str, str]] = [
            {'id': '__auto__', 'name': auto_label},
            {'id': '__manual__', 'name': manual_label},
        ]

        try:
            sources = self.core_engine.pa_audio_manager.pulse.source_list()
        except Exception:
            sources = []

        from arctis_sound_manager.pactl import micro_source_options
        for node_name, name in micro_source_options(sources):
            result.append({'id': node_name, 'name': name})

        return result

class BusNameTakenError(RuntimeError):
    """Another process owns ASM's well-known D-Bus name.

    Not a crash: the daemon exits with this message instead of writing a crash
    report (#387). The single-instance lock already stops a second asm-daemon,
    so whoever holds the name here is something else on the same session bus
    — the upstream Linux-Arctis-Manager uses the same name.
    """


async def describe_name_owner(bus, name: str) -> str:
    """'pid N (cmdline)' of the connection owning *name*, or '' if unknown."""
    async def _call(member: str, arg: str):
        reply = await bus.call(Message(
            destination='org.freedesktop.DBus', path='/org/freedesktop/DBus',
            interface='org.freedesktop.DBus', member=member,
            signature='s', body=[arg]))
        if reply is None or reply.message_type != MessageType.METHOD_RETURN:
            return None
        return reply.body[0]

    try:
        owner = await _call('GetNameOwner', name)
        if not owner:
            return ''
        pid = await _call('GetConnectionUnixProcessID', owner)
        if not pid:
            return f'connection {owner}'
        try:
            raw = Path(f'/proc/{pid}/cmdline').read_bytes()
            cmd = raw.replace(b'\0', b' ').decode(errors='replace').strip()
        except OSError:
            cmd = ''
        return f'pid {pid} ({cmd})' if cmd else f'pid {pid}'
    except Exception:  # noqa: BLE001 — a description, never a second failure
        return ''


class DbusManager:
    _instance: 'DbusManager|None' = None

    @staticmethod
    def getInstance() -> 'DbusManager':
        if DbusManager._instance is None:
            DbusManager._instance = DbusManager()

        return DbusManager._instance

    def __init__(self):
        self.log = logging.getLogger('DbusManager')
    
    def setup_sinks(self):
        pass
    
    async def start(self, core_engine: CoreEngine):
        self.log.info("Initializing service...")

        self.core_engine = core_engine

        # ── Bus connection ────────────────────────────────────────────────
        # The session bus may not be reachable yet at boot (running before
        # the user session is fully up) or at all (TTY-only / container).
        # Retry with a short backoff so transient races resolve themselves;
        # raise a clear error if it never comes up so systemd can decide
        # whether to restart us.
        bus = None
        last_err: Exception | None = None
        for attempt in range(1, 6):
            try:
                bus = await asyncio.wait_for(MessageBus().connect(), timeout=5.0)
                break
            except asyncio.TimeoutError:
                last_err = TimeoutError("MessageBus.connect() timed out after 5s")
            except Exception as e:
                last_err = e
            self.log.warning(
                f"D-Bus connect attempt {attempt}/5 failed: {last_err!r} — retrying in {attempt}s..."
            )
            await asyncio.sleep(attempt)
        if bus is None:
            raise RuntimeError(
                f"Could not connect to the D-Bus session bus after 5 attempts: {last_err!r}. "
                "Is DBUS_SESSION_BUS_ADDRESS set? On a TTY-only host the daemon "
                "needs `dbus-run-session` or a real graphical session."
            )

        for tpl in [
            (ArctisManagerDbusConfigService, DBUS_CONFIG_OBJECT_PATH),
            (ArctisManagerDbusSettingsService, DBUS_SETTINGS_OBJECT_PATH),
            (ArctisManagerDbusStatusService, DBUS_STATUS_OBJECT_PATH)
        ]:
            interface = tpl[0](self.core_engine)
            bus.export(tpl[1], interface)
            if isinstance(interface, ArctisManagerDbusStatusService):
                status_interface = interface

        # ── Bus name acquisition ──────────────────────────────────────────
        # An old daemon left running (e.g. via systemd + manual launch) will
        # still own the well-known name. Detect EXISTS / IN_QUEUE explicitly
        # instead of silently registering as a queued listener that never
        # answers any GUI request.
        try:
            reply = await bus.request_name(DBUS_BUS_NAME)
        except Exception as e:
            raise RuntimeError(
                f"Could not request D-Bus name {DBUS_BUS_NAME!r}: {e!r}"
            ) from e

        if reply not in (RequestNameReply.PRIMARY_OWNER, RequestNameReply.ALREADY_OWNER):
            from arctis_sound_manager.init_system import detect_init
            stop_cmd = (
                "dinitctl stop arctis-manager"
                if detect_init() == "dinit"
                else "systemctl --user stop arctis-manager.service"
            )
            owner = await describe_name_owner(bus, DBUS_BUS_NAME)
            raise BusNameTakenError(
                f"D-Bus name {DBUS_BUS_NAME!r} is already taken (reply={reply.name}"
                f"{', held by ' + owner if owner else ''}). "
                "Another asm-daemon, or the upstream Linux-Arctis-Manager, is "
                f"running on this session — stop it (`{stop_cmd}`, or quit the "
                "other program) and retry."
            )
        self.log.info(f"D-Bus name {DBUS_BUS_NAME!r} acquired ({reply.name}).")

        self._status_watch = asyncio.create_task(self._watch_status(status_interface))
        self._health_watch = asyncio.create_task(self._watch_health(status_interface))
        self._bluetooth_watch = asyncio.create_task(self._watch_bluetooth_host(status_interface))

    # The status is refreshed by threads deep in core.py, from several code
    # paths. Diffing the payload here, once a second, catches every one of
    # them without touching any: the comparison is a string check on data
    # already in memory, no USB or PipeWire involved.
    STATUS_WATCH_INTERVAL = 1.0

    async def _watch_status(self, status_interface: 'ArctisManagerDbusStatusService') -> None:
        last: str | None = None
        while not getattr(self, '_stopping', False):
            try:
                current = status_interface.status_json()
                if current != last:
                    if last is not None:
                        status_interface.status_changed(current)
                    last = current
            except Exception as e:
                self.log.debug(f"StatusChanged watcher: {e!r}")
            await asyncio.sleep(self.STATUS_WATCH_INTERVAL)

    BLUETOOTH_WATCH_INTERVAL = 2.0

    async def _watch_bluetooth_host(self, status_interface: 'ArctisManagerDbusStatusService') -> None:
        """Ask BlueZ who is connected, only while the headset reports a link."""
        host = status_interface.bluetooth_host
        while not getattr(self, '_stopping', False):
            try:
                core = status_interface.core_engine
                raw = (core.device_status or {}).get('bluetooth_connection')
                state = parsed_status({'bluetooth_connection': raw},
                                      core.device_config).get('bluetooth_connection')
                if state == 'connected':
                    await host.refresh()
                else:
                    host.clear()
            except Exception as e:
                self.log.debug(f"Bluetooth watcher: {e!r}")
            await asyncio.sleep(self.BLUETOOTH_WATCH_INTERVAL)

    async def _watch_health(self, status_interface: 'ArctisManagerDbusStatusService') -> None:
        last: str | None = None
        while not getattr(self, '_stopping', False):
            try:
                current = status_interface.health_json()
                if current != last:
                    if last is not None:
                        status_interface.health_changed(current)
                    last = current
            except Exception as e:
                self.log.debug(f"HealthChanged watcher: {e!r}")
            await asyncio.sleep(2.0)

    async def wait_for_stop(self) -> None:
        while not getattr(self, '_stopping', False):
            await asyncio.sleep(1)
        
        self.core_engine.stop()
        self.core_engine.teardown()

    def stop(self):
        self.log.info("Stopping D-Bus service...")
        self._stopping = True
