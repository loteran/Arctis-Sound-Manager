# Copyright (C) 2022 Giacomo Furlan (elegos) — original work
# Copyright (C) 2026 loteran — modifications
# SPDX-License-Identifier: GPL-3.0-or-later

import json
import logging
import shutil
import subprocess
import threading
import functools
import time

import pulsectl

from arctis_sound_manager.audio_actions import AudioActionTimeout, get_queue

from arctis_sound_manager.constants import (PULSE_AUX_NODE_NAME,
                                            PULSE_CHAT_NODE_NAME,
                                            PULSE_GAME_NODE_NAME,
                                            PULSE_MEDIA_NODE_NAME,
                                            STEELSERIES_VENDOR_ID)

ONLY_PHYSICAL = 1
ONLY_VIRTUAL = 2
ALL_SINKS = 3

# The ChatMix crossfade is applied to each channel's loopback *output* stream
# (Arctis_<Ch>_sink_out), not to the channel sink itself. The sink's volume is
# the user's own level for that channel; mixing on top of it used to overwrite
# it on every turn of the dial. And since one of those sinks is the desktop's
# default output (Arctis_Media), every turn also made Plasma pop its volume
# OSD — the desktop watches the default sink, never an internal stream. The
# streams' levels are remembered by WirePlumber's stream restore, so the mix
# survives a loopback restart on its own.
MIX_STREAM_NAMES = {
    'game': f'{PULSE_GAME_NODE_NAME}_sink_out',
    'chat': f'{PULSE_CHAT_NODE_NAME}_sink_out',
    'media': f'{PULSE_MEDIA_NODE_NAME}_sink_out',
    'aux': f'{PULSE_AUX_NODE_NAME}_sink_out',
}


def _queued(default=None, timeout: float = 10.0):
    """Run a PulseAudioManager method on the shared audio-action queue.

    ``pulsectl`` is not thread-safe and the manager is called from the USB
    thread, timers and executors (#349, #445), so every method touching
    ``self.pulse`` goes through the one worker thread. Re-entrant calls from
    inside a queued job run inline. When PipeWire is wedged the call times out:
    log it and hand back *default* so the daemon carries on.
    """
    def wrap(fn):
        @functools.wraps(fn)
        def inner(self, *args, **kwargs):
            try:
                return get_queue().run(fn, self, *args, timeout=timeout, **kwargs)
            except AudioActionTimeout as exc:
                logging.getLogger('PulseAudioManager').warning(
                    'Audio server unresponsive, %s skipped: %s', fn.__name__, exc)
                return default
        return inner
    return wrap


def _mix_streams(pulse) -> dict[str, list]:
    streams: dict[str, list] = {ch: [] for ch in MIX_STREAM_NAMES}
    by_name = {name: ch for ch, name in MIX_STREAM_NAMES.items()}
    for si in pulse.sink_input_list():
        channel = by_name.get(si.proplist.get('node.name', ''))
        if channel is not None:
            streams[channel].append(si)
    return streams


def mix_to_volume(pct: int) -> float:
    """Stream volume for a ChatMix level, the way Sonar turns its balance into
    a gain (ChatMixService.SetChatmix, ToScaled): level x in [0, 1] on the
    attenuated side plays at x / (2 - x) of full amplitude — half way is
    -9.5 dB. Sonar sets that as a linear gain; a Pulse volume is cubic, so
    it is written as the cube root."""
    x = max(0, min(100, pct)) / 100
    return (x / (2 - x)) ** (1 / 3)


def volume_to_mix(volume: float) -> int:
    """Inverse of mix_to_volume: the ChatMix level a stream volume stands for."""
    gain = max(0.0, min(1.0, volume)) ** 3
    return round(200 * gain / (1 + gain))


def summarize_mix(levels: dict, channels: list[str]) -> dict:
    """``{"channels", "chat", "included"}`` from mix_stream_levels(): the
    included channels' average (as the ChatMix bar shows it) and Chat's;
    ``{}`` when either side is missing."""
    values = [levels[ch] for ch in channels if levels.get(ch) is not None]
    if not values or levels.get('chat') is None:
        return {}
    return {"channels": round(sum(values) / len(values)), "chat": levels['chat'],
            "included": [ch for ch in channels if levels.get(ch) is not None]}


def mix_stream_levels(pulse) -> dict[str, int | None]:
    """Current ChatMix level (0-100) of each channel, None where the channel's
    loopback isn't running."""
    from arctis_sound_manager.ducking import factor_for
    return {
        # The ducking dip rides on these streams too: divide it out, so the
        # dial, the bar and the OSD see the user's mix, not the dip.
        ch: (volume_to_mix(sis[0].volume.value_flat / factor_for(ch)) if sis else None)
        for ch, sis in _mix_streams(pulse).items()
    }


def apply_mix_to_streams(pulse, channels_pct: int, chat_pct: int, channels: list[str]) -> None:
    """Set the crossfade: *channels* (the dial's non-chat side) to
    *channels_pct*, Chat to *chat_pct*, and every channel left off the dial
    back to 100 so unticking one never leaves it stuck attenuated.

    Only streams not already at their level are written: a no-op write still
    fires a server volume event.
    """
    from arctis_sound_manager.ducking import factor_for
    levels = {'chat': chat_pct}
    for ch in ('game', 'media', 'aux'):
        levels[ch] = channels_pct if ch in channels else 100
    for ch, sis in _mix_streams(pulse).items():
        pct = max(0, min(100, levels[ch]))
        factor = factor_for(ch)       # automatic ducking's dip, 1.0 when none
        for si in sis:
            try:
                if volume_to_mix(si.volume.value_flat / factor) != pct:
                    pulse.volume_set_all_chans(si, mix_to_volume(pct) * factor)
            except Exception as exc:  # noqa: BLE001 — the stream went away mid-write
                logging.getLogger('PulseAudioManager').debug(
                    "mix write to %s failed: %r", MIX_STREAM_NAMES[ch], exc)


def _pid_matches(product_id_attr: str, product_id: 'int | list[int] | None') -> bool:
    """Compare a proplist PID value (any hex format) against an int or list of ints.

    PipeWire/PulseAudio may expose `device.product.id` as "0x22a1", "22a1",
    "0X22A1", etc. depending on version and backend. Parsing as int makes the
    match robust to any of these variations.
    """
    if product_id is None:
        return True
    if not product_id_attr:
        return False
    try:
        attr_int = int(product_id_attr, 16)
    except ValueError:
        return False
    lst = product_id if isinstance(product_id, list) else [product_id]
    return attr_int in lst

class TypedPulseSinkInfo(pulsectl.PulseSinkInfo):
    name: str


class PulseAudioManager:
    _instance: 'PulseAudioManager|None' = None

    @staticmethod
    def get_instance() -> 'PulseAudioManager':
        if PulseAudioManager._instance is None:
            PulseAudioManager._instance = PulseAudioManager()

        return PulseAudioManager._instance

    # PipeWire/PulseAudio sometimes isn't ready when the daemon starts
    # (boot race, user session not yet up). Retry with exponential-ish
    # backoff before giving up on the constructor.
    _CONNECT_MAX_ATTEMPTS = 12
    _CONNECT_INITIAL_DELAY_S = 0.5
    _CONNECT_MAX_DELAY_S = 4.0

    def __init__(self):
        self.logger = logging.getLogger('PulseAudioManager')
        self.pulse = self._connect_with_retry()

    def _connect_with_retry(self) -> 'pulsectl.Pulse':
        delay = self._CONNECT_INITIAL_DELAY_S
        last_err: Exception | None = None
        for attempt in range(1, self._CONNECT_MAX_ATTEMPTS + 1):
            try:
                client = pulsectl.Pulse('arctis-sound-manager')
                if attempt > 1:
                    self.logger.info(f'Connected to PulseAudio/PipeWire on attempt {attempt}.')
                return client
            except Exception as e:
                last_err = e
                self.logger.warning(
                    f'PulseAudio connect attempt {attempt}/{self._CONNECT_MAX_ATTEMPTS} '
                    f'failed: {e!r}; retrying in {delay:.1f}s.'
                )
                time.sleep(delay)
                delay = min(delay * 1.5, self._CONNECT_MAX_DELAY_S)
        raise RuntimeError(
            f'Could not connect to PulseAudio/PipeWire after '
            f'{self._CONNECT_MAX_ATTEMPTS} attempts: {last_err!r}. '
            'Is pipewire-pulse / pulseaudio running for this user?'
        )

    @_queued(None)
    def _reconnect(self):
        try:
            self.pulse.disconnect()
        except Exception:
            pass
        self.pulse = self._connect_with_retry()

    @_queued([], timeout=60)
    def sink_list_wrapper(self) -> list[TypedPulseSinkInfo]:
        max_attempts = 15

        sinks: list[TypedPulseSinkInfo] = []
        for attempt in range(max_attempts):
            try:
                sinks = self.pulse.sink_list()
                break
            except Exception as e:
                if attempt >= 2:
                    self.logger.error(f'Error while getting sink list (attempt {attempt + 1}): {e}')
                else:
                    self.logger.debug(f'Sink list not ready yet (attempt {attempt + 1}), retrying...')
                self._reconnect()
                time.sleep(1)

        sinks: list[TypedPulseSinkInfo] = sinks if type(sinks) is list else [sinks] # pyright: ignore[reportAssignmentType]

        return sinks
    
    def get_arctis_sinks_classified(
        self,
        vendor_id: int = STEELSERIES_VENDOR_ID,
        product_id: int | list[int] | None = None,
    ) -> tuple['TypedPulseSinkInfo | None', 'TypedPulseSinkInfo | None']:
        """Return (game_sink, chat_sink) for devices with two ALSA PCMs.

        Distinguishes by node.name suffix (pro-output-1 / pro-output-0) and
        channel count (2ch stereo = game, 1ch mono = chat).  For single-output
        devices both elements point to the same sink.
        """
        def vendor_matches(s) -> bool:
            try:
                return int(s.proplist.get('device.vendor.id', ''), 16) == vendor_id
            except ValueError:
                return False

        sinks = [
            s for s in self.sink_list_wrapper()
            if vendor_matches(s) and _pid_matches(s.proplist.get('device.product.id', ''), product_id)
        ]

        if not sinks:
            return None, None

        # Prefer explicit node.name suffix, fall back to channel count
        game = next(
            (s for s in sinks if s.proplist.get('node.name', '').endswith('pro-output-1')),
            None,
        ) or next((s for s in sinks if getattr(s, 'channel_count', 0) == 2), None)

        chat = next(
            (s for s in sinks if s.proplist.get('node.name', '').endswith('pro-output-0')),
            None,
        ) or next((s for s in sinks if getattr(s, 'channel_count', 0) == 1), None)

        # Fallbacks for single-output devices or when properties are absent
        if game is None and len(sinks) >= 2:
            game = sinks[1]
        if chat is None and sinks:
            chat = sinks[0]
        if game is None:
            game = chat
        if chat is None:
            chat = game

        return game, chat

    def get_arctis_sinks(self, mode: int = ALL_SINKS, vendor_id: int = STEELSERIES_VENDOR_ID, product_id: int|list[int]|None = None) -> list[TypedPulseSinkInfo]:
        sinks = self.sink_list_wrapper()

        def vendor_matches(s) -> bool:
            try:
                return int(s.proplist.get('device.vendor.id', ''), 16) == vendor_id
            except ValueError:
                return False

        physical = [s for s in sinks if vendor_matches(s) and _pid_matches(s.proplist.get('device.product.id', ''), product_id)]
        virtual = [s for s in sinks if s.proplist.get('node.name', '') in (PULSE_GAME_NODE_NAME, PULSE_CHAT_NODE_NAME)]

        if mode == ONLY_PHYSICAL:
            sinks = physical
        elif mode == ONLY_VIRTUAL:
            sinks = virtual
        else:
            sinks = physical + virtual

        return sinks

    # Fragments that identify sinks owned by ASM. Streams stuck on any of
    # these when the headset powers off will be silently dead — we migrate
    # them to the new default sink so the user never has to touch "Channels".
    _ASM_SINK_FRAGMENTS = (
        'Arctis_Game', 'Arctis_Chat', 'Arctis_Media',
        'effect_input.sonar-game-eq',
        'effect_input.sonar-chat-eq',
        'effect_input.sonar-media-eq',
        'effect_input.sonar-output-eq',
        'effect_input.virtual-surround-7.1-hesuvi',
    )

    # Redirects used to be serialised by a class lock (#445); every pulse call
    # now goes through the audio-action queue, which serialises them all.
    _REDIRECT_MAX_ATTEMPTS = 5
    _REDIRECT_RETRY_DELAY_S = 0.4
    # Set by CoreEngine.stop(). The retries wait for a sink ASM is still
    # bringing up; on the way out the target is a device that either exists
    # now or is going away with the session (#478), and each redirect of the
    # shutdown sequence used to spend 2 s finding that out.
    shutting_down = False

    @staticmethod
    def _routing_overrides() -> dict:
        """The user's saved app→sink pins; empty dict if unreadable."""
        try:
            from arctis_sound_manager.pw_utils import _load_overrides
            return _load_overrides() or {}
        except Exception:
            return {}

    @staticmethod
    def _stream_is_where_the_user_put_it(si, current_name: str, overrides: dict) -> bool:
        """True if *si* sits on the sink its app is pinned to.

        Keys are matched exactly as the GUI and the media router write them —
        through ``app_override_key`` (application.name + binary, issue #108) —
        with a fallback to the bare application.name for pins saved before that
        composite key existed.
        """
        if not overrides:
            return False
        try:
            from arctis_sound_manager.pw_utils import app_override_key
            app = si.proplist.get('application.name', '') or ''
            binary = si.proplist.get('application.process.binary', '') or ''
            pinned = overrides.get(app_override_key(app, binary)) or overrides.get(app)
        except Exception:
            return False
        if not pinned:
            return False
        # Pins are stored as a sink *name fragment* (e.g. "Arctis_Media"), which
        # is how every other consumer of this file matches them.
        return pinned in current_name

    @staticmethod
    def _find_redirect_sink(sinks, target: str):
        """The sink *target* names: resolved like every saved output.

        Exact node.name, then nick, then the same card and connector under
        another profile (pw_utils.resolve_device_name) — an HDMI card switched
        to hdmi-surround71 renames its sink. A nick several sinks share still
        picks the first of them, as before.
        """
        from arctis_sound_manager.pw_utils import resolve_device_name

        def node_name(s):
            return s.proplist.get('node.name', '') or getattr(s, 'name', '') or ''

        resolved = resolve_device_name(
            target, [(node_name(s), s.proplist.get('node.nick', '')) for s in sinks])
        if resolved:
            found = next((s for s in sinks if node_name(s) == resolved), None)
            if found is not None:
                return found
        return next(
            (s for s in sinks
             if s.proplist.get('node.nick', '') == target
             or s.proplist.get('node.name', '') == target),
            None,
        )

    @_queued(timeout=60.0)
    def redirect_audio(self, output_sink_node_name: str) -> None:
        self.logger.info(f'Redirecting audio to {output_sink_node_name}...')

        sinks: list[TypedPulseSinkInfo] = []
        sink = None
        max_attempts = 1 if self.shutting_down else self._REDIRECT_MAX_ATTEMPTS
        for attempt in range(1, max_attempts + 1):
            sinks = self.sink_list_wrapper()
            sink = self._find_redirect_sink(sinks, output_sink_node_name)
            if sink is not None:
                break
            if attempt < max_attempts:
                self.logger.debug(
                    f'Sink {output_sink_node_name} not yet visible (attempt {attempt}/'
                    f'{max_attempts}), retrying in {self._REDIRECT_RETRY_DELAY_S}s...'
                )
                time.sleep(self._REDIRECT_RETRY_DELAY_S)

        if sink is None:
            if self.shutting_down:
                self.logger.info(
                    f'Sink {output_sink_node_name} not present while stopping — redirect skipped')
                return
            self.logger.warning(
                f'Sink {output_sink_node_name} not found after {max_attempts} '
                f'attempt(s) — loopbacks may not have registered yet or failed to start'
            )
            return

        try:
            self.pulse.default_set(sink)
        except Exception as e:
            self.logger.warning(f'pulse.default_set failed: {e!r}')

        # On PipeWire, also persist via pw-metadata so the change survives
        # daemon restarts and isn't overridden by WirePlumber shortly after.
        target_name = sink.proplist.get('node.name', '') or sink.name
        pw_metadata = shutil.which('pw-metadata')
        if target_name and pw_metadata:
            payload = json.dumps({'name': target_name})
            for key in ('default.configured.audio.sink', 'default.audio.sink'):
                try:
                    # Absolute path + close_fds=False keep this on the posix_spawn
                    # path so the daemon never fork()s while libusb I/O is in
                    # flight in a sibling thread (issue #123).
                    subprocess.run(
                        [pw_metadata, '0', key, payload],
                        check=False, timeout=3, close_fds=False,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
                except Exception as e:
                    self.logger.debug(f'pw-metadata {key} failed: {e!r}')

        # Migrate every stream currently parked on an ASM-owned sink to the
        # new target. Without this, apps that opened a stream while the headset
        # was alive stay glued to a dead loopback (issue #50).
        try:
            overrides = self._routing_overrides()
            sink_by_index = {s.index: s for s in sinks}
            for si in self.pulse.sink_input_list():
                current = sink_by_index.get(si.sink)
                if current is None or current.index == sink.index:
                    continue
                current_name = current.proplist.get('node.name', '') or current.name or ''
                if self._stream_is_where_the_user_put_it(si, current_name, overrides):
                    # The user pinned this app to the sink it is already on, and
                    # that sink is alive (it is in the enumeration above). Moving
                    # it would undo an explicit choice — and the media router
                    # would then read our own move as a manual one and persist
                    # the wrong sink as the app's override. The migration below
                    # exists to rescue streams stuck on a *dead* loopback
                    # (issue #50), which is not this case.
                    continue
                if any(frag in current_name for frag in self._ASM_SINK_FRAGMENTS):
                    try:
                        self.pulse.sink_input_move(si.index, sink.index)
                    except Exception as e:
                        app = si.proplist.get('application.name', '?')
                        self.logger.warning(
                            f'Failed to move stream {si.index} ({app}) '
                            f'from {current_name} to {output_sink_node_name}: {e!r}'
                        )
        except Exception as e:
            self.logger.warning(f'Could not enumerate streams for migration: {e!r}')
    
    @_queued(None)
    def get_default_device(self) -> TypedPulseSinkInfo|None:
        try:
            server_info = self.pulse.server_info()
        except Exception:
            return None
        default_sink_name: str|None = getattr(server_info, 'default_sink_name', None)

        if default_sink_name is None:
            return None
        
        sink = next((s for s in self.sink_list_wrapper() if s.proplist.get('node.name', '') == default_sink_name), None)

        return sink

    @_queued(None, timeout=30)
    def get_physical_source(self, vendor_id: int = STEELSERIES_VENDOR_ID, product_id: int | list[int] | None = None) -> 'pulsectl.PulseSourceInfo | None':
        """Return the first physical ALSA source (microphone) matching the given device IDs."""
        retry_attempts = 15
        sources: list = []
        while retry_attempts > 0:
            try:
                sources = self.pulse.source_list()
                break
            except Exception as e:
                self.logger.error(f'Error getting source list: {e}')
                retry_attempts -= 1
                self._reconnect()
                time.sleep(1)

        def vendor_matches(s) -> bool:
            try:
                return int(s.proplist.get('device.vendor.id', ''), 16) == vendor_id
            except ValueError:
                return False

        physical = [s for s in sources
                    if vendor_matches(s)
                    and _pid_matches(s.proplist.get('device.product.id', ''), product_id)
                    and s.proplist.get('device.class', '') != 'monitor']
        return physical[0] if physical else None

    @_queued(False)
    def has_source(self, node_name: str) -> bool:
        """Whether a source with ``node.name`` *node_name* is in the graph.

        Used before claiming a source as the system default: pointing the
        default input at a node that isn't there leaves the machine with a
        microphone nobody can hear.
        """
        try:
            return any(s.proplist.get('node.name', '') == node_name
                       for s in self.pulse.source_list())
        except Exception as e:
            self.logger.warning("has_source(%s) failed: %r", node_name, e)
            return False

    @_queued(None)
    def set_default_source(self, name: str) -> None:
        """Set the default PipeWire/PulseAudio source by node name."""
        try:
            self.pulse.source_default_set(name)
            self.logger.info("Default source set to %s", name)
        except Exception as e:
            self.logger.warning("Failed to set default source to %s: %r", name, e)

    @_queued(False)
    def set_sink_volume_by_node(self, node_name: str, pct: int) -> bool:
        """Set the volume of the sink whose ``node.name`` is *node_name*.

        Used by the daemon to re-assert a user-saved virtual-sink level after a
        loopback is (re)created (issue #134). Unlike :meth:`set_mix`, this looks
        the sink up by node name across the full sink list — the Media sink
        (``Arctis_Media``) is not part of ``ONLY_VIRTUAL`` — so it can restore
        any of the three virtual sinks.

        Returns ``True`` if the sink was found and the volume applied, ``False``
        if the sink is not present yet (so the caller can retry on a later tick).
        """
        pct = max(0, min(100, int(pct)))
        try:
            sink = next(
                (s for s in self.sink_list_wrapper()
                 if s.proplist.get('node.name', '') == node_name),
                None,
            )
        except Exception as exc:
            self.logger.warning("set_sink_volume_by_node(%s): list failed: %r", node_name, exc)
            return False
        if sink is None:
            return False
        try:
            self.pulse.volume_set_all_chans(sink, pct / 100)
        except Exception as exc:
            self.logger.warning("set_sink_volume_by_node(%s): set failed: %r", node_name, exc)
            return False
        return True

    def _chatmix_channels(self) -> list[str]:
        """Channels configured to ride the non-chat side (#249/#269).

        Read fresh from disk on every call, never cached: the user can toggle
        this while the daemon is running, and a stale answer here means the
        dial silently stops (or never starts) driving a channel the user just
        (un)checked. Mirrors sonar_to_pipewire._aux_enabled()'s rationale.
        Falls back to Game alone rather than an empty list — see
        GeneralSettings.chatmix_channels_or_default().
        """
        try:
            from arctis_sound_manager.settings import GeneralSettings
            return GeneralSettings.read_from_file().chatmix_channels_or_default()
        except Exception:  # noqa: BLE001
            return ['game']

    @_queued(None)
    def set_mix(self, media_mix: int, chat_mix: int):
        if media_mix > 100:
            media_mix = 100
        if chat_mix > 100:
            chat_mix = 100

        apply_mix_to_streams(self.pulse, media_mix, chat_mix, self._chatmix_channels())


def micro_source_options(sources) -> list[tuple[str, str]]:
    """(node.name, label) of every real input that can feed the Sonar Micro EQ.

    Shared by the daemon's settings list and the Channels page Mic card (#315),
    so both offer exactly the same microphones.
    """
    result: list[tuple[str, str]] = []
    seen: set[str] = set()
    for s in sources:
        node_name = s.proplist.get('node.name', '')
        if not node_name:
            continue
        # Skip monitors (loopback/recording taps of a sink, not a real
        # input device) and ASM's own effect nodes (the Micro EQ capture
        # itself, or any other Sonar filter-chain node) — none of these
        # make sense as a "feed the Micro EQ from this" choice.
        if node_name.endswith('.monitor'):
            continue
        if s.proplist.get('media.class', '') == 'Audio/Source/Virtual':
            continue
        if s.proplist.get('device.class', '') == 'monitor':
            continue
        if node_name.startswith('effect_') or 'sonar-' in node_name:
            continue

        # `node.description` is optional, and Bluetooth headsets routinely
        # ship without it: a bluez source then labelled itself with its raw
        # node.name ("bluez_input.30:96:10:49:54:E2"), which reads as a MAC
        # address rather than a device — users report the headset as simply
        # "not in the list" because nothing in the entry names it. pulsectl
        # resolves the friendly name ("HUAWEI FreeBuds 6") even when the
        # PipeWire property is absent, so fall back to it before giving up
        # on node.name. Same ladder build_sink_options() already uses for
        # the output pickers (#134 / #146) — the input list simply never
        # got it.
        name = (s.proplist.get('node.description', '')
                or getattr(s, 'description', '')
                or node_name)

        if node_name not in seen:
            seen.add(node_name)
            result.append((node_name, name))

    return result
