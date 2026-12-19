# Copyright (C) 2022 Giacomo Furlan (elegos) — original work
# Copyright (C) 2026 loteran — modifications
# SPDX-License-Identifier: GPL-3.0-or-later

import inspect
import logging
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Literal

from ruamel.yaml import YAML

from arctis_sound_manager import status_parser_fn
from arctis_sound_manager.constants import DEVICES_CONFIG_FOLDER
from arctis_sound_manager.utils import JsonSerializable


class PaddingPosition(Enum):
    START = 'start'
    END = 'end'

class SettingType(Enum):
    SLIDER = 'slider'
    TOGGLE = 'toggle'
    SELECT = 'select'
    BUTTON_GROUP = 'button_group'

class CommandTransport(Enum):
    INTERRUPT = 'interrupt'       # Interrupt OUT endpoint (default)
    CTRL_OUTPUT = 'ctrl_output'   # HID SET_REPORT, output type (wValue=0x0200)
    CTRL_FEATURE = 'ctrl_feature' # HID SET_REPORT, feature type (wValue=0x0300)

class StatusParseType(Enum):
    PERCENTAGE = 'percentage'
    SIGNED_PERCENTAGE = 'signed_percentage'
    ON_OFF = 'on_off'
    INT_STR_MAPPING = 'int_str_mapping'
    INT_INT_MAPPING = 'int_int_mapping'

@dataclass
class ConfigStatusParser:
    name: str
    type: StatusParseType
    init_kwargs: dict[str, Any]

def _hex_bytes(value: int) -> list[int]:
    """0x20 → [0x20], 0x0620 → [0x06, 0x20]: the bytes a hex literal spells,
    the way a status `starts_with` is read (`06b0` matches 06 b0 …)."""
    digits = f'{value:02x}'
    if len(digits) % 2:
        digits = '0' + digits
    return list(bytes.fromhex(digits))


class SettingsReadback:
    """A query whose reply carries the device's current value for some settings.

    `request` is the command to send, `starts_with` identifies the reply, and
    `mapping` gives the offset of each setting inside it — same indexing as a
    status response_mapping. Both read like a status `starts_with`: as many
    bytes as the hex value has, so a family whose frames carry the report id
    writes `0x0620` (report id 0x06, opcode 0x20) and indexes from it.

    A setting ASM writes as a state byte and a level byte (a sidetone that
    can be off, #161) maps to `[state_offset, level_offset]`: the level when
    the state is on, 0 when it is off — the value its slider stores.

    `reply: feature` is for families that answer with a feature report
    (GG's HIDOUTPUTFEATUREIN, the Nova Elite and Omni): the request goes out
    as usual, the answer is read with GET_REPORT `report_id`, `size` bytes,
    and `starts_with` is matched against what that returns.

    `skip_if_all_zero: [first, last]` (offsets, both included) distrusts a
    reply whose bytes in that range are all zero: a headset that is not
    connected answers with an empty table, and adopting it would later be
    written back as "every button unassigned" (GameBuds' button maps).

    `silent: true` stores the adopted values without firing the settings
    observer, i.e. without writing them back to the device. For a group of
    settings that one command sends together (the GameBuds' button table),
    adopting them one by one would otherwise send a half-updated frame.
    """

    def __init__(self, request: int | list[int], starts_with: int,
                 mapping: dict[str, int | list[int]], reply: str = 'frame',
                 report_id: int | None = None, size: int | None = None,
                 skip_if_all_zero: list[int] | None = None, silent: bool = False):
        self.request = (_hex_bytes(int(request)) if isinstance(request, int)
                        else [int(b) for b in request])
        self.starts_with = int(starts_with)
        self.prefix = _hex_bytes(self.starts_with)
        self.mapping = {str(k): ([int(o) for o in v] if isinstance(v, list) else int(v))
                        for k, v in mapping.items()}
        if reply not in ('frame', 'feature'):
            raise ValueError(f"settings_readback reply must be 'frame' or 'feature', not {reply!r}")
        if reply == 'feature' and (report_id is None or size is None):
            raise ValueError("settings_readback with reply: feature needs report_id and size")
        self.feature = reply == 'feature'
        self.report_id = int(report_id) if report_id is not None else None
        self.size = int(size) if size is not None else None
        if skip_if_all_zero is not None and len(skip_if_all_zero) != 2:
            raise ValueError("settings_readback skip_if_all_zero must be [first, last]")
        self.skip_if_all_zero = ([int(o) for o in skip_if_all_zero]
                                 if skip_if_all_zero is not None else None)
        self.silent = bool(silent)

    def matches(self, response: list[int]) -> bool:
        return list(response[:len(self.prefix)]) == self.prefix

    def values_from(self, response: list[int]) -> dict[str, int]:
        values = {}
        if self.skip_if_all_zero is not None:
            first, last = self.skip_if_all_zero
            guarded = list(response[first:last + 1])
            if len(guarded) == last - first + 1 and not any(guarded):
                return values
        for name, offset in self.mapping.items():
            if isinstance(offset, list):
                state, level = offset
                if max(state, level) < len(response):
                    values[name] = response[level] if response[state] else 0
            elif offset < len(response):
                values[name] = response[offset]
        return values


class HardwareEqReadback:
    """Commands to read the on-device parametric EQ curve back (issue #146).

    `band_query` is `get_eq_preset_data`'s opcode (spec 0x32), `name_query` is
    `read_eq_preset_name`'s (spec 0xA6). Both take the same `connection_type`
    ASM's Custom EQ writes to (0x00 / wireless by default — see
    hardware_eq.CONNECTION_WIRELESS), so the readback targets exactly the
    slot the sliders wrote. Only declared for families whose spec was read
    directly and confirmed to carry these opcodes — do not add this block to
    a profile by analogy with a sibling family.
    """

    def __init__(self, band_query: int, name_query: int, connection_type: int = 0x00,
                 band_start: int = 2, gain_encoding: str | None = None):
        self.band_query = int(band_query)
        self.name_query = int(name_query)
        self.connection_type = int(connection_type)
        # Where band 1 starts in the band_query reply: 2 after a 0x32 echo and
        # its connection_type, 1 in the Nova 5's 0x20 reply, which echoes no
        # connection_type (#347).
        self.band_start = int(band_start)
        # None: the family's own hardware_eq.gain_encoding, filled in by
        # DeviceConfiguration. The Nova 5 reads its gain back in the form it
        # is written in.
        self.gain_encoding = gain_encoding


class ConfigStatusResponseMapping:
    starts_with: int | None
    #: The request this mapping answers, for families whose replies do not
    #: echo the command. The Arctis Pro Wireless answers both rf_status
    #: (0x41aa) and battery_status (0x40aa) with bare values — siberia-840
    #: spec, `incoming` has no opcode field — so the first byte cannot tell
    #: one reply from the other. A mapping with `reply_to` only reads frames
    #: answering that request, matched in the order the requests were sent
    #: (#305). `starts_with` may then be omitted, meaning any frame.
    reply_to: int | None = None

    def __init__(self, starts_with: int | None, **kwargs: int):
        self.starts_with = starts_with
        for key, value in kwargs.items():
            setattr(self, key, value)

    def get_status_values(self, raw_response: list[int]) -> dict[str, int]:
        response: dict[str, int] = {}
        for k, v in self.__dict__.items():
            if k in ('starts_with', 'reply_to'):
                continue
            if isinstance(v, bool):
                continue  # bool is an int subclass; a mapping never means this
            if isinstance(v, int):
                if v in range(len(raw_response)):
                    response[k] = raw_response[v]
            elif isinstance(v, dict):
                # A field derived from other offsets in the SAME frame, e.g.
                # {'max': [0x03, 0x04]}. Added for the Arctis GameBuds: two
                # earbuds each carry their own connect-status/battery byte,
                # and ASM's status_variable / online_status machinery is
                # single-key (see OnlineStatusConfig), so there is nowhere
                # else to fold "either earbud" into one reading. This mirrors
                # SteelSeries' own firmware exactly: GameBuds'
                # get-wireless-device-connection-status is
                # `(left == 3) or (right == 3)`, i.e. a max over the two
                # connect-status bytes with the "connected" value on top.
                # Runs once here, before status_parse ever sees the result,
                # so a derived key behaves like any other mapped field
                # downstream (on_off / percentage / representation).
                for op, offsets in v.items():
                    if op == 'if_connected':
                        value = self._if_connected(offsets, raw_response)
                        if value is not None:
                            response[k] = value
                        continue
                    values = [raw_response[o] for o in offsets if o in range(len(raw_response))]
                    if not values:
                        continue
                    if op == 'max':
                        response[k] = max(values)
                    elif op == 'min':
                        response[k] = min(values)
                    else:
                        raise ValueError(f"Unknown response_mapping combinator: {op!r}")

        return response

    @staticmethod
    def _if_connected(spec: dict[str, Any], raw: list[int]) -> int | str | None:
        """A reading kept only for the parts that are connected.

        ``{value: [offsets], status: [offsets], connected: 3, reduce: min,
        otherwise: offline}``: value[i] counts only while raw[status[i]] equals
        `connected` (GameBuds: a bud in its case still reports a stale or zero
        battery byte). With nothing connected the field is `otherwise` — a
        label, so the tile says so instead of showing 0 % — or absent when
        `otherwise` is not given.
        """
        n = len(raw)
        values = [raw[v] for v, s in zip(spec['value'], spec['status'])
                  if v < n and s < n and raw[s] == spec['connected']]
        if not values:
            return spec.get('otherwise')
        return {'min': min, 'max': max}[spec.get('reduce', 'min')](values)

class ConfigSetting(JsonSerializable):
    name: str
    type: SettingType | None
    default_value: int|str|None
    update_sequence: list[int|Literal['value']]

    _js_exclude_fields = ['name', 'update_sequence']

    def __init__(self, name: str, type: SettingType|str, default_value: int|str|None, update_sequence: list[int|Literal['value']] | None = None, **kwargs: Any):
        self.name = name
        if isinstance(type, SettingType):
            self.type = type
        else:
            try:
                self.type = SettingType(type)
            except ValueError:
                logging.getLogger(__name__).warning(
                    f"ConfigSetting '{name}': unknown type '{type}', setting will be hidden."
                )
                self.type = None  # type: ignore
        self.default_value = default_value
        self.update_sequence = update_sequence if update_sequence is not None else []

        for key, value in kwargs.items():
            setattr(self, key, value)
    
    def get_kwargs(self) -> dict[str, Any]:
        return { k: v for k, v in self.__dict__.items() if k not in ['name', 'type', 'default_value', 'update_sequence'] }

    def to_dict(self) -> dict[str, Any]:
        return { **super().to_dict(), **self.get_kwargs() }
    
    def get_update_sequence(self, value: int) -> list[int]:
        result = []
        for b in self.update_sequence:
            if isinstance(b, int):
                result.append(b)
            elif b == 'value':
                result.append(value)
            else:
                raise Exception(f"Invalid update sequence value: {b}")

        return result

    def accepts(self, value: Any) -> bool:
        """Whether *value* is one the profile declares for this setting.

        Only the bounds the profile states are checked (a slider's min/max,
        a button group's or select's values_mapping); a setting that states
        none accepts anything. A base station can report a byte for a setting
        that isn't a level at all, e.g. while the headset is off (#400), and
        that value must neither be adopted nor pushed back to the headset.
        """
        if not isinstance(value, int) or isinstance(value, bool):
            return True
        kw = self.__dict__
        lo, hi = kw.get('min'), kw.get('max')
        if isinstance(lo, int) and value < lo:
            return False
        if isinstance(hi, int) and value > hi:
            return False
        mapping = kw.get('values_mapping')
        if isinstance(mapping, dict) and mapping and all(isinstance(k, int) for k in mapping):
            return value in mapping
        return True

    def __getattribute__(self, name: str) -> Any:
        return super().__getattribute__(name)

@dataclass
class ConfigPadding:
    length: int
    position: PaddingPosition
    filler: int

    def __post_init__(self):
        self.position = PaddingPosition(self.position)

@dataclass
class OledConfig:
    """Per-device OLED transport parameters parsed from the ``oled:`` YAML section.

    Devices that do not have an OLED screen leave this field ``None`` on
    ``DeviceConfiguration``.  When the section is present but individual
    keys are missing, the defaults match the original Nova Pro Wireless
    hard-coded values so older YAMLs keep identical behaviour.
    """
    interface: int = 4         # HID interface number for OLED packets
    report_id: int = 0x06      # First byte of every HID report
    wvalue: int = 0x0300       # SET_REPORT wValue (0x0300 feature / 0x0200 output)
    width: int = 128           # Screen width in pixels
    height: int = 64           # Screen height in pixels
    # Sizes of the draw_bitmap and brightness/return-to-UI reports, counted
    # as the spec's HID chunks are: report id byte included. With report id
    # 0x00 (unnumbered reports) that byte never goes on the wire.
    frame_report_size: int = 1024
    control_report_size: int = 64
    min_brightness: int = 0    # lowest level the panel accepts (0 = can go dark)
    # First panel row the draw_bitmap writes to. The Nova Pro Wired draws a
    # 128x52 bitmap at y=12: the 12 rows above are the DAC's own status strip,
    # which GG never paints over (#321).
    y_offset: int = 0
    # Give the screen back (reload_display, 0x95) when ASM stops, so the DAC is
    # not left in custom-draw mode with nobody feeding it (#321).
    reload_on_exit: bool = False
    transpose: bool = False    # controller addresses the panel rotated 90°
    # 'nova' (0x93 strips) or 'siberia_840' (0xD0/0xD2 whole frames, Arctis
    # Pro Wireless); `packing` is the latter's pixel layout, see
    # oled_protocol.SiberiaOledProtocol.
    protocol: str = 'nova'
    packing: str = 'column_msb'
    # False until the layout has been seen right on real hardware: the screen
    # is then left to the device, since a wrong guess draws noise (#305).
    verified: bool = True
    # Re-send return-to-UI and the brightness on every refresh. The Nova Pro
    # needs it: its firmware puts the panel to sleep after ~60 s otherwise
    # (#31). The Nova Elite family must not get it: GG sends reload_display
    # only at shutdown and brightness only when it changes, and every resend
    # puts the station's knob back on volume, out of ChatMix (#433).
    keepalive: bool = True


@dataclass
class ConfigStatus:
    request: int
    response_mapping: list[ConfigStatusResponseMapping]
    representation: dict[str, list[str]]
    #: Further read commands the status poll must send alongside `request`.
    #:
    #: A device whose status does not fit in one reply needs one query per
    #: reply, and only the profile knows which. The Arctis 7 keeps its
    #: ChatMix dial behind its own `game_chat_status` read (spec: out
    #: [0x06, 0x24], back [0x06, 0x24, game, chat]) — asking for the battery
    #: never tells you where the dial is. Asked once at init and never again,
    #: the mix ASM showed was frozen at whatever the dial read when the daemon
    #: started (#220).
    #:
    #: Only for commands the device answers on demand. A value that arrives as
    #: an unsolicited push (mic mute on most families) needs nothing here.
    extra_requests: list[int] = field(default_factory=list)
    #: Seconds between two status requests. 2 s suits a family that reports
    #: nothing on its own. A family whose dongle pushes power, charging and
    #: battery by itself can poll far less: on the Nova 5 each 0xb0 poll had a
    #: few-percent chance of an audible crackle (#348).
    poll_interval_s: float = 2.0  # 0: never polled after connect (#364)

    def __post_init__(self):
        raw_mappings: list[dict[str, int]] = self.response_mapping # pyright: ignore[reportAssignmentType]

        self.response_mapping = [ConfigStatusResponseMapping(
            starts_with=mapping.get('starts_with', None if 'reply_to' in mapping else 0),
            **{k: v for k, v in mapping.items() if k != 'starts_with'},
        ) for mapping in raw_mappings]

    @property
    def untagged_requests(self) -> set[int]:
        """Requests whose replies carry no opcode — see ConfigStatusResponseMapping.reply_to."""
        return {m.reply_to for m in self.response_mapping if m.reply_to is not None}

@dataclass
class ChargingCaseConfig:
    product_ids: list[int]
    hid_usage_page: int | None
    command_interface_index: int


@dataclass
class OnlineStatusConfig:
    status_variable: str
    online_value: Any

class DeviceConfiguration:
    name: str
    vendor_id: int
    product_ids: list[int]
    generic: bool  # no USB device behind this profile at all (#189)
    command_interface_index: list[int]
    command_transport: CommandTransport
    # HID report id carried by control-transfer commands (ctrl_output / ctrl_feature).
    # None ⇒ unnumbered reports: SET_REPORT wValue low byte stays 0 (legacy behaviour
    # for the Nova 7 family etc.). Set it (e.g. 0x06) for devices whose commands are
    # prefixed with a real report id and whose firmware validates the wValue strictly
    # — the Nova Pro Wired GameDAC rejects a mismatched wValue. (issue #76)
    command_report_id: int | None
    listen_interface_indexes: list[int]
    dial_interface_index: int
    dial_interface_candidates: list[int]
    command_padding: ConfigPadding
    device_init: list[list[int|str]] | None
    # Commands to send before releasing the USB interface (teardown/daemon
    # stop). SteelSeries' own GG engine sends disable-chatmix/disable-sonar
    # here for the "Sonar integrated device" family, on shutdown, so the
    # base station falls back to plain hardware volume instead of being left
    # in software-ChatMix mode with no host driving it. None/empty ⇒ nothing
    # to send (most families never enable anything that needs undoing).
    shutdown_commands: list[list[int|str]] | None
    status: ConfigStatus | None
    status_parse: dict[str, ConfigStatusParser]
    online_status: OnlineStatusConfig | None
    settings: dict[str, list[ConfigSetting]]
    oled: OledConfig | None  # None for screenless devices
    spatial_engine: str
    alsa_headroom: int | None  # None unless the device YAML declares a quirk (issue #105)
    # Leading bytes of the on-device 10-band EQ command, e.g. [0x06, 0x33].
    # None ⇒ this headset has no EQ ASM knows how to drive, and the custom EQ
    # must not be offered: the command used to be hardcoded to the Nova Pro
    # Wireless' report id and opcode and was sent to every device, where it was
    # silently ignored (#146).
    hardware_eq_command: list[int] | None
    # Name of an encoder in hardware_eq.ENCODERS for devices whose EQ takes a
    # parametric payload over several frames instead of plain gain bytes,
    # the opcodes that encoder needs, and the firmware value meaning 0 dB.
    hardware_eq_format: str | None
    hardware_eq_options: dict[str, int | bool | str]
    hardware_eq_zero: int
    # Command selecting which stored preset the headset actually applies, for
    # families where writing the curve does not activate it, and the id of
    # their Custom slot. None ⇒ writing the curve is enough.
    hardware_eq_preset_select: list[int] | None
    hardware_eq_custom_preset_id: int
    hardware_eq_flat_preset_id: int
    # Opcodes to read the stored curve back from the headset, for diagnosing
    # "the sliders don't seem to do anything" reports (#146): None unless the
    # profile declares `hardware_eq.readback`, which only happens for
    # families whose spec was checked directly for these opcodes.
    hardware_eq_readback: HardwareEqReadback | None
    # Size of the HIDFEATURE chunk the curve goes out in (0 = command frames)
    # and the opcode reading it back as a feature report (Nova Elite).
    hardware_eq_feature_report_size: int
    hardware_eq_feature_readback: int | None
    # Read-only queries `asm-cli tools probe` sends to dump the raw replies,
    # so a reply layout taken from the spec can be checked on a user's
    # hardware in one pass: [{name, frame, reply: interrupt|feature, size,
    # report_id, fields}].
    probe_queries: list[dict]
    # Opt-in escalation for issue #238: force a USB reset on system resume
    # instead of relying on the generic post-resume status probe. Only the
    # Nova Pro Omni declares this — see resume_from_sleep() in core.py.
    reset_on_resume: bool
    # Minimum delay, in milliseconds, _send_device_init_sequence() waits
    # after each frame it sends during device_init/settings replay. None ⇒
    # no pacing (legacy behaviour). SteelSeries' own GG engine enforces this
    # per firmware family (its `time-between-commands`, pushed to the device
    # over a HIDCONFIG report at connect time) because a command arriving too
    # soon after the previous one is silently dropped on some families — the
    # Nova Pro Omni's Sonar/ChatMix mode switch is one instance of this
    # (#238/#245), but the underlying firmware limitation applies to every
    # command GG sends on the family, not just those two.
    time_between_commands_ms: int | None
    # How long, in milliseconds, to wait after claiming the USB interface
    # before sending the first device_init command. SteelSeries' own GG
    # engine waits this long after a connection event before talking to the
    # device (its `init-sleep-length`) because the firmware itself needs
    # time to finish booting — up to 5s for the Nova Pro Omni/Elite/Wireless
    # family. None ⇒ no wait (legacy behaviour).
    init_sleep_length_ms: int | None
    # Delay, in milliseconds, between retries of a status probe after the
    # *wireless* headset reconnects to its dongle (radio link, not the USB
    # transmitter) — SteelSeries' own GG engine retries reading the device
    # up to 10 times with this delay instead of trusting a single read,
    # because the first attempt(s) right after a radio reconnect can return
    # stale or incomplete data. None ⇒ no retry (legacy single-attempt
    # behaviour); most families never had this problem in the first place.
    radio_reconnect_probe_delay_ms: int | None

    def __init__(self, raw_configuration: dict[str, Any]):
        raw_config: dict[str, Any] | None = raw_configuration.get('device', None)
        if raw_config is None:
            raise ValueError("Invalid configuration: missing 'device' section")

        self.name = raw_config.get('name', '')
        # Optional. Overrides the device name in the virtual channels'
        # descriptions only — the device keeps its own name everywhere else
        # (the GUI header, the D-Bus settings, the bug report). See #208.
        self.channel_label = raw_config.get('channel_label', '')
        self.vendor_id = raw_config.get('vendor_id', 0)
        self.product_ids = raw_config.get('product_ids', [])
        # Optional. PIDs of a second USB device the same hardware enumerates
        # that carries only its audio: the Arctis Pro Wireless base is 0x1290
        # for HID and 0x1294 for the ALSA card. They are used to find the ALSA
        # nodes and to rescan on hotplug, never opened, detached or claimed:
        # listed in product_ids, 0x1294 could be picked as *the* device while
        # 0x1290 was not enumerated yet, and its interface 0, the AudioControl
        # one, was detached from snd-usb-audio, taking the sound card with it
        # (#365).
        self.audio_product_ids: list[int] = [
            int(p) for p in raw_config.get('audio_product_ids', []) or []]
        # True for the profile that stands in for 'no SteelSeries hardware'.
        # See the validation block below and _setup_generic_device (#189).
        self.generic = bool(raw_config.get('generic', False))
        # True for real SteelSeries hardware with no vendor command channel
        # at all — a plain USB Audio Class headset whose only HID interface
        # (if any) is a standard Consumer Control page, not a vendor one
        # (#266). Unlike a 'generic' profile this still has product_ids and
        # is matched by the USB scan; unlike every other real profile it
        # skips the HID conversation entirely rather than describing one.
        self.audio_only = bool(raw_config.get('audio_only', False))
        self.reset_on_resume = bool(raw_config.get('reset_on_resume', False))
        self.time_between_commands_ms = raw_config.get('time_between_commands_ms', None)
        self.init_sleep_length_ms = raw_config.get('init_sleep_length_ms', None)
        self.radio_reconnect_probe_delay_ms = raw_config.get('radio_reconnect_probe_delay_ms', None)
        self.command_interface_index = raw_config.get('command_interface_index', (-1, -1))
        # The HID usage page the vendor interface declares, from SteelSeries'
        # own (sync-interface <page> …). Their specifications address an
        # interface by page rather than by number, which is why every
        # command_interface_index here was written by hand — and why several
        # were wrong. Optional: without it the resolver still prefers any
        # vendor-defined page over the consumer-control one (#213).
        self.hid_usage_page = raw_config.get('hid_usage_page', None)
        # Optional {product_id: reason}. PIDs this hardware is known to
        # enumerate as while being deliberately not driven — a mode switch in
        # a non-SteelSeries position, typically. They are NOT part of
        # product_ids (nothing here can talk to them); they exist so an
        # unmatched PID can be reported as the known situation it is instead
        # of as an unsupported headset (#218).
        self.known_unsupported_product_ids: dict[int, str] = {
            int(pid): str(reason)
            for pid, reason in (raw_config.get('known_unsupported_product_ids') or {}).items()
        }
        # Optional. A second USB product sold with this one that reports its
        # own status — the GameBuds charging case. Not part of product_ids:
        # it has no audio and must never become the device ASM drives, so it
        # is read on the side by charging_case.ChargingCaseMonitor.
        raw_case = raw_config.get('charging_case') or None
        self.charging_case: ChargingCaseConfig | None = (
            ChargingCaseConfig(
                product_ids=[int(p) for p in raw_case.get('product_ids', [])],
                hid_usage_page=raw_case.get('hid_usage_page', None),
                command_interface_index=int(raw_case.get('command_interface_index', 3)),
            ) if raw_case else None
        )
        self.command_transport = CommandTransport(raw_config.get('command_transport', 'interrupt'))
        self.command_report_id = raw_config.get('command_report_id', None)
        self.listen_interface_indexes = raw_config.get('listen_interface_indexes', [])
        self.dial_interface_candidates = raw_config.get('dial_interface_candidates', [])
        # Default dial interface = first listen interface if not specified
        self.dial_interface_index = raw_config.get('dial_interface_index', self.listen_interface_indexes[0] if self.listen_interface_indexes else 0)

        online_status = raw_config.get('online_status', None)
        self.online_status = OnlineStatusConfig(**online_status) if online_status else None

        # Commands that read a setting's current value back from the headset,
        # so a fresh install adopts what the device already has instead of
        # overwriting it with profile defaults.
        self.settings_readback = [
            SettingsReadback(**entry)
            for entry in (raw_config.get('settings_readback', None) or [])
        ]
        # A base station keeps its settings and has its own controls, so what
        # it reports at start is the current state, not a stale copy: it wins
        # over the settings file, as in GG (#359, #331). Off for headsets that
        # may come back from a power cycle with factory values (#221).
        self.settings_readback_wins = bool(raw_config.get('settings_readback_wins', False))
        # Command that saves the current settings to the headset's flash. When
        # set, a change made here is saved once it settles, so a headset whose
        # readback wins (above) comes back from a power cycle with it.
        save = raw_config.get('save_command', None)
        self.save_command: list[int] | None = (
            None if save is None
            else [int(save)] if isinstance(save, int)
            else [int(b) for b in save]
        )

        hardware_eq = raw_config.get('hardware_eq', None) or {}
        self.hardware_eq_command = (
            [int(b) for b in hardware_eq['command']]
            if 'command' in hardware_eq else None
        )
        # Writing the curve and *activating* it are two different commands on
        # some families. The Nova Pro Wireless and the Nova Pro Wired GameDAC
        # declare `selected_eq_preset` (0x2E) alongside `custom_eq` (0x33):
        # [0] Flat [1] Bass Boost [2] Focus [3] Smiley [4] Custom, then the game
        # presets. Writing gains fills the Custom slot — and the DAC screen
        # duly draws them — but the headset keeps applying whichever preset is
        # selected, which ASM sets to Flat at init. The sliders moved, the
        # screen followed, the sound did not.
        #
        # `preset_select` is deliberately not named `*_command`: keys ending
        # that way are forwarded as keyword arguments to the parametric
        # encoders below.
        self.hardware_eq_preset_select = (
            [int(b) for b in hardware_eq['preset_select']]
            if 'preset_select' in hardware_eq else None
        )
        self.hardware_eq_custom_preset_id = int(
            hardware_eq.get('custom_preset_id', 0x04))
        self.hardware_eq_flat_preset_id = int(
            hardware_eq.get('flat_preset_id', 0x00))
        # Families whose EQ takes a full parametric description rather than a
        # flat run of gains name an encoder from hardware_eq.py here, plus the
        # opcodes that encoder needs.
        self.hardware_eq_format = hardware_eq.get('format', None)
        self.hardware_eq_options = {
            key: int(value) for key, value in hardware_eq.items()
            if (key.endswith('_command') or key in ('frame_delay_ms', 'report_id'))
            and value is not None
        }
        # Families whose curve goes out as one HIDFEATURE chunk instead of
        # 64-byte command frames (the Nova Elite: 1036 bytes). 0 = the usual
        # send_command() path.
        self.hardware_eq_feature_report_size = int(
            hardware_eq.get('feature_report_size', 0) or 0)
        # Nova Elite read_radio_eq_settings (0x1A): asked with an output
        # report, answered as a feature report (GG's HIDOUTPUTFEATUREIN).
        feature_readback = hardware_eq.get('feature_readback', None)
        self.hardware_eq_feature_readback = (
            int(feature_readback) if feature_readback is not None else None)
        # Which hardware_eq.BAND_LAYOUTS entry turns the ten sliders into
        # bands: plain peaks, or GG's shelving ends (the Elite family, #327).
        self.hardware_eq_band_layout = str(hardware_eq.get('band_layout', 'graphic'))
        # Gain the on-device curve reaches either way, in dB: ±10 for most,
        # ±12 for the Elite family (#327). Sets the sliders' range.
        self.hardware_eq_range_db = int(hardware_eq.get('range_db', 10))
        if 'bands_carry_connection' in hardware_eq:
            self.hardware_eq_options['bands_carry_connection'] = bool(
                hardware_eq['bands_carry_connection'])
        if 'gain_encoding' in hardware_eq:
            self.hardware_eq_options['gain_encoding'] = str(hardware_eq['gain_encoding'])
        # Firmware value standing for 0 dB. GG derives the byte as
        # 2 * (zero_db_offset + gain), so this is that offset doubled: 20 for
        # the ±10 dB families, 24 for the ±12 dB ones (Nova 4). ASM's sliders
        # are always 0-40 with 20 = 0 dB, and get shifted onto the device's own
        # scale — without this a Nova 4 would sit 2 dB low across the board.
        self.hardware_eq_zero = int(hardware_eq.get('zero_at', 20))
        readback = hardware_eq.get('readback', None)
        self.hardware_eq_readback = HardwareEqReadback(**readback) if readback else None
        if self.hardware_eq_readback is not None and self.hardware_eq_readback.gain_encoding is None:
            self.hardware_eq_readback.gain_encoding = str(
                self.hardware_eq_options.get('gain_encoding', 'decibel_signed'))

        if not self.name:
            raise ValueError("Invalid configuration: 'device.name' must be specified and non-empty")

        # A generic profile describes no USB device at all (#189): ASM drives
        # the audio graph and never opens a HID handle. Every check below asks
        # whether a device can be found and spoken to, so none of them applies.
        # Opting out is explicit rather than inferred from empty fields — those
        # same checks exist to catch a headset profile someone left half
        # written, and that must keep failing loudly.
        if self.generic and self.audio_only:
            raise ValueError(
                "Invalid configuration: 'device.generic' and 'device.audio_only' "
                "are mutually exclusive — generic describes no USB device at "
                "all, audio_only describes a real one with no vendor interface")

        if self.generic:
            if self.product_ids:
                raise ValueError(
                    "Invalid configuration: a 'device.generic' profile must not declare "
                    "product_ids — it would then be selected by the USB scan")
        elif self.audio_only:
            if self.vendor_id == 0:
                raise ValueError("Invalid configuration: 'device.vendor_id' must be specified and non-zero")
            if not self.product_ids:
                raise ValueError("Invalid configuration: 'device.product_ids' must be a non-empty list")
            if self.command_interface_index[0] != -1 or self.command_interface_index[1] != -1:
                raise ValueError(
                    "Invalid configuration: an 'device.audio_only' profile has no vendor "
                    "interface to name — 'device.command_interface_index' must be [-1, -1]")
            if self.listen_interface_indexes:
                raise ValueError(
                    "Invalid configuration: an 'device.audio_only' profile has no vendor "
                    "interface to listen on — 'device.listen_interface_indexes' must be empty")
            # dial_interface_index defaults to 0 — a real interface — when
            # listen_interface_indexes is empty and the profile does not say
            # otherwise (see above). Silently accepting that default here
            # would let a claim/detach cycle reach a real Audio Class
            # interface behind an "audio_only, nothing is touched" profile.
            if self.dial_interface_index != -1:
                raise ValueError(
                    "Invalid configuration: an 'device.audio_only' profile has no vendor "
                    "interface to dial — 'device.dial_interface_index' must be -1")
            if self.dial_interface_candidates:
                raise ValueError(
                    "Invalid configuration: an 'device.audio_only' profile has no vendor "
                    "interface to dial — 'device.dial_interface_candidates' must be empty")
        else:
            if self.vendor_id == 0:
                raise ValueError("Invalid configuration: 'device.vendor_id' must be specified and non-zero")
            if not self.product_ids:
                raise ValueError("Invalid configuration: 'device.product_ids' must be a non-empty list")
            if not self.command_interface_index[0] >= 0 or not self.command_interface_index[1] >= 0:
                raise ValueError("Invalid configuration: 'device.command_interface_index' must represent [bInterfaceNumber and bAlternateSetting]")
            if not self.listen_interface_indexes:
                raise ValueError("Invalid configuration: 'device.listen_interface_indexes' must be a non-empty list")
            if any(i < 0 for i in self.listen_interface_indexes):
                raise ValueError("Invalid configuration: 'device.listen_interface_indexes' must contain only non-negative integers")

        overlap = set(self.product_ids) & set(self.audio_product_ids)
        if overlap:
            raise ValueError(
                "Invalid configuration: 'device.audio_product_ids' must not repeat "
                "product_ids — an audio-only PID must never be selected as the "
                "device ASM talks to: " + ', '.join(f'0x{p:04x}' for p in sorted(overlap)))

        raw_padding = raw_config.get('command_padding', {})
        if raw_padding:
            self.command_padding = ConfigPadding(**raw_padding)
        else:
            raise ValueError("Invalid configuration: 'device.command_padding' must be specified")

        raw_device_init = raw_config.get('device_init', None)
        if raw_device_init is not None:
            self.device_init = raw_device_init
        else:
            self.device_init = None

        self.shutdown_commands = raw_config.get('shutdown_commands', None) or None

        self.probe_queries = []
        for q in raw_config.get('probe_queries') or []:
            frame = [int(b) for b in (q.get('frame') or [])]
            if not frame:
                continue
            self.probe_queries.append({
                'name': str(q.get('name') or f'0x{frame[-1]:02x}'),
                'frame': frame,
                'reply': 'feature' if q.get('reply') == 'feature' else 'interrupt',
                'size': int(q.get('size') or 64),
                # GET_REPORT's id: not always frame[0], profiles that keep
                # the report id out of their frames start with the opcode.
                'report_id': int(q.get('report_id', frame[0])),
                # Reply layout from the spec, offsets counted from the opcode
                # byte: {field: offset} or {field: [offset, size]}.
                'fields': {str(k): ([int(x) for x in v] if isinstance(v, list) else int(v))
                           for k, v in (q.get('fields') or {}).items()},
            })

        raw_status = raw_config.get('status', {})
        if raw_status:
            self.status = ConfigStatus(
                request=raw_status.get('request', 0),
                response_mapping=raw_status.get('response_mapping', []),
                representation=raw_status.get('representation', {}),
                extra_requests=[int(r) for r in raw_status.get('extra_requests', [])],
                # 0 = no periodic poll at all (the device pushes every change,
                # #364); otherwise at least 0.5 s.
                poll_interval_s=(lambda v: 0.0 if v <= 0 else max(0.5, v))(
                    float(raw_status.get('poll_interval_s', 2.0))),
            )
        else:
            self.status = None
        
        raw_status_parse: dict[str, dict[str, Any]] = raw_config.get('status_parse', {})
        self.status_parse = {}
        for status_name, status_raw_values in raw_status_parse.items():
            parser_type = StatusParseType(status_raw_values.get('type', ''))
            init_kwargs = dict(status_raw_values.items())
            del init_kwargs['type']

            self.status_parse[status_name] = ConfigStatusParser(
                name=status_name,
                type=parser_type,
                init_kwargs=init_kwargs,
            )

        raw_audio = raw_config.get('audio', {})
        self.spatial_engine: str = raw_audio.get('spatial_engine', 'hesuvi')

        # Optional per-device WirePlumber ALSA headroom quirk (issue #105 —
        # Nova Pro Wireless USB SYNC endpoint crackle). None for devices that
        # don't declare it (the common case): pw_quirks.apply_alsa_headroom_quirk
        # then removes any stale fragment instead of writing one.
        self.alsa_headroom: int | None = raw_config.get('alsa_headroom', None)

        raw_oled = raw_config.get('oled', None)
        if raw_oled is not None:
            self.oled: OledConfig | None = OledConfig(
                interface=raw_oled.get('interface', 4),
                report_id=raw_oled.get('report_id', 0x06),
                wvalue=raw_oled.get('wvalue', 0x0300),
                width=raw_oled.get('width', 128),
                height=raw_oled.get('height', 64),
                frame_report_size=raw_oled.get('frame_report_size', 1024),
                control_report_size=raw_oled.get('control_report_size', 64),
                min_brightness=raw_oled.get('min_brightness', 0),
                y_offset=int(raw_oled.get('y_offset', 0)),
                reload_on_exit=bool(raw_oled.get('reload_on_exit', False)),
                transpose=bool(raw_oled.get('transpose', False)),
                protocol=raw_oled.get('protocol', 'nova'),
                packing=raw_oled.get('packing', 'column_msb'),
                verified=bool(raw_oled.get('verified', True)),
                keepalive=bool(raw_oled.get('keepalive', True)),
            )
        else:
            self.oled = None

        _cfg_logger = logging.getLogger(__name__)
        raw_settings: dict[str, dict[str, Any]] = raw_config.get('settings', {})
        self.settings = {}
        for setting_section, settings in raw_settings.items():
            self.settings[setting_section] = []
            for setting_name, setting_values in settings.items():
                raw_type = setting_values.get('type', '')
                try:
                    setting_type = SettingType(raw_type)
                except ValueError:
                    _cfg_logger.warning(
                        f"Device YAML: setting '{setting_name}' has unknown type '{raw_type}', skipping."
                    )
                    continue
                setting_default_value = setting_values.get('default', None)

                self.settings[setting_section].append(ConfigSetting(
                    name=setting_name,
                    type=setting_type,
                    default_value=setting_default_value,
                    # Travels to the GUI with the rest of the config, which
                    # groups the Headset page's cards by it.
                    section=setting_section,
                    **{k: v for k, v in setting_values.items() if k not in ['default', 'type']},
                ))

def load_device_configurations() -> list[DeviceConfiguration]:
    result = []
    yaml = YAML(typ='safe')

    logger = logging.getLogger('Configuration')
    logger.info('Loading device configurations...')
    logger.info('Searching configuration files in:')
    for config_path in DEVICES_CONFIG_FOLDER:
        logger.info(f'\t- {config_path}')

    # Track which (family_name) first claimed a PID so we can warn on real
    # cross-family conflicts. Same-family duplicates across paths (HOME shadowing
    # SRC) are by-design and shouldn't warn.
    seen_pids: dict[int, tuple[str, str]] = {}  # pid -> (family_name, file.name)
    for config_path in DEVICES_CONFIG_FOLDER:
        if not config_path.exists() or not config_path.is_dir():
            continue

        for file in sorted(config_path.glob('*.yaml')):
            try:
                config_yaml = yaml.load(file)
                config = DeviceConfiguration(config_yaml)
            except Exception as e:
                # A single malformed YAML (typo in a user override under
                # ~/.config/arctis_manager/devices, partial download, etc.)
                # used to crash the whole daemon. Skip the offending file
                # and surface it loudly so the rest of the headsets still work.
                logger.error(f'Skipping invalid device YAML {file}: {e!r}')
                continue

            real_duplicates = [
                pid for pid in config.product_ids
                if pid in seen_pids and seen_pids[pid][0] != config.name
            ]
            if real_duplicates:
                first_owner = seen_pids[real_duplicates[0]]
                logger.warning(
                    f'{file.name}: PIDs {[f"0x{pid:04x}" for pid in real_duplicates]} '
                    f'already claimed by family {first_owner[0]!r} ({first_owner[1]}) — runtime selection is order-dependent.'
                )
            for pid in config.product_ids:
                seen_pids.setdefault(pid, (config.name, file.name))

            logger.info(f'Found: {config.name} (0x{config.vendor_id:04x}, {[f"0x{pid:04x}" for pid in config.product_ids]}) from {file}')

            result.append(config)

    return result

status_parsers: list[Callable[..., Any]] = []
for name, obj in inspect.getmembers(status_parser_fn, inspect.isfunction):
    if hasattr(obj, '_status_type'):
        status_parsers.append(obj)

def parsed_status(raw_status: dict[str, int]|None, device_config: DeviceConfiguration|None) -> dict[str, Any]:
    if raw_status is None or device_config is None:
        return {}

    result = {}
    for key, raw_value in raw_status.items():
        status_parse_config = next((csp for sp, csp in device_config.status_parse.items() if sp == key), None)
        if status_parse_config is None or isinstance(raw_value, str):
            # A str is already a label (an `if_connected` fallback), not a
            # byte for the parser to scale.
            result[key] = raw_value
            continue
        parser = next((p for p in status_parsers if getattr(p, '_status_type') == status_parse_config.type.value), None)
        if parser is None:
            result[key] = raw_value
            continue
        result[key] = parser(value=raw_value, **status_parse_config.init_kwargs)
    
    return result
