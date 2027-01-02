# Copyright (C) 2022 Giacomo Furlan (elegos) — original work
# Copyright (C) 2026 loteran — modifications
# SPDX-License-Identifier: GPL-3.0-or-later

import asyncio
import errno
import functools
import json
import logging
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Coroutine, Literal, cast

import usb
from usb.core import Device

from arctis_sound_manager import device_state
from arctis_sound_manager.bug_reporter import (find_interface_sysfs_dir,
                                               kernel_driver_for_interface,
                                               usage_page_for_interface,
                                               usage_page_of_descriptor)
from arctis_sound_manager.config import (CommandTransport,
                                         DeviceConfiguration,
                                         load_device_configurations,
                                         parsed_status)
from arctis_sound_manager.constants import (PULSE_AUX_NODE_NAME,
                                            PULSE_CHAT_NODE_NAME,
                                            PULSE_GAME_NODE_NAME,
                                            PULSE_MEDIA_NODE_NAME,
                                            STEELSERIES_VENDOR_ID)
from arctis_sound_manager.hidraw_transport import (USB_TRANSPORT_STATE_FILE, HidrawTransport,
                                                   KERNEL_DRIVER_BLOCKED, describe_interface_binding,
                                                   find_hidraw_nodes, kernel_driver_blocked)
from arctis_sound_manager.loopback_manager import (LoopbackManager, make_specs, OPTIONAL_CHANNELS,
                                                   current_pipewire_socket_signature)
from arctis_sound_manager.channel_volumes import load_channel_volumes
from arctis_sound_manager.pactl import ONLY_PHYSICAL, PulseAudioManager
from arctis_sound_manager.settings import DeviceSettings, GeneralSettings
from arctis_sound_manager.usb_devices_monitor import USBDevicesMonitor
from arctis_sound_manager.watch.counters import note_event
from arctis_sound_manager.charging_case import ChargingCaseMonitor
from arctis_sound_manager.usb_reenumerate import (reset_via_usbfs,
                                                  sysfs_device_dir, usbfs_holders,
                                                  refresh_libusb_context, sysfs_has_device)
from arctis_sound_manager.utils import ObservableDict
from arctis_sound_manager import kernel_status_poll
from arctis_sound_manager.oled_manager import OledManager
from arctis_sound_manager.audio_actions import AudioActionTimeout, get_queue

# Mixins holding groups of CoreEngine methods (split out of this module for
# readability). Module-level names that moved along with them are re-exported
# here so ``from arctis_sound_manager.core import X`` keeps working.
from arctis_sound_manager.core_eq import (EQ_BAND_COUNT, EQ_BAND_MAX, EQ_BAND_MIN,
                                          EQ_BAND_ZERO, EqMixin, eq_band_bounds,
                                          sanitise_eq_bands)
from arctis_sound_manager.core_health import HealthMixin
from arctis_sound_manager.core_loopbacks import LoopbacksMixin
from arctis_sound_manager.core_probe import ProbeMixin
from arctis_sound_manager.core_redirect import _OFFLINE_REDIRECT_DELAY_S, RedirectMixin
from arctis_sound_manager.core_replay import (_RADIO_RECONNECT_PROBE_ATTEMPTS,
                                              _SETTINGS_REPLAY_MIN_INTERVAL_S,
                                              _SETTINGS_REPLAY_SETTLE_S, ReplayMixin,
                                              init_entry_pause_seconds)
from arctis_sound_manager.core_status import StatusMixin
from arctis_sound_manager.core_watchdog import WatchdogMixin

# How often (in seconds) the loop retries detection when the device was not
# ready during the initial scan. A device present at boot fires no udev 'add'
# event, so without this retry it would never be picked up until a replug or
# USB autosuspend resume. (issue #76)
RESCAN_INTERVAL_S: float = 3.0

# How long a listen task waits before returning when it has nothing to read:
# no device attached, or an interface the profile declares that this model does
# not expose. loop() resubmits a finished listen task immediately, so a path
# that returns without awaiting anything would spin a core (#211).
_LISTEN_IDLE_BACKOFF_S: float = 1.0


class TypedDevice(Device):
    idVendor: int
    idProduct: int


def _device_identity(dev: 'Device') -> str:
    """A replug-stable id for one physical Arctis unit (issue #199).

    ``vendor:product`` alone identifies the *model* — enough to pick a Nova
    Pro Wireless base station over a GameBuds dongle, the case the issue was
    filed for. Where pyusb also exposes the device's USB bus/port path — read
    straight from enumeration, no control transfer needed, the same source
    ``_interface_kernel_driver`` already uses for its diagnostic — it is
    appended too, so two identical dongles plugged into different ports don't
    collide.

    ``iSerialNumber`` would be a better secondary key (it survives a move to
    another port, the port path does not), but reading a string descriptor
    needs an actual control transfer to the device, and nothing guarantees a
    SteelSeries dongle exposes one. Not worth the extra USB round-trip on a
    path that runs on every device scan; the port-path suffix is a cheaper,
    read-only way to cover the "two identical dongles" case, at the cost of
    the id changing if the unit is moved to a different port (in which case
    the preferred-device match simply falls back, same as an unplugged one).
    """
    try:
        base = f"{dev.idVendor:04x}:{dev.idProduct:04x}"
    except Exception:
        return "unknown"
    try:
        bus = dev.bus
        ports = getattr(dev, 'port_numbers', None)
    except Exception:
        bus, ports = None, None
    if bus is not None and ports:
        return f"{base}@{bus}-" + ".".join(str(p) for p in ports)
    return base


# Backoff before re-attempting a USB acquisition that failed with EACCES, in
# seconds. Covers the boot-time race between udev applying the access rights
# and the daemon claiming the device, without making a genuinely missing rules
# file take noticeably longer to report.
# How long ASM waits for udev to catch up before it decides a USB EACCES is a
# real permissions problem rather than a boot-time race.
#
# The first version of this stopped after 1+3+6 = 10 seconds. That is not
# enough on a machine where the dongle is enumerated early in a busy boot:
# udev had not applied the rules yet, ASM spent its whole budget, and the
# dialog appeared even though the rules on disk were perfectly valid — the
# exact symptom this retry was added to fix, still reported on a clean install
# months later (discussion #140, #190).
_USB_PERMISSION_RETRY_DELAYS = (1.0, 2.0, 4.0, 8.0, 15.0, 30.0)

# Once the budget above is spent the dialog is shown — the user does need to
# know — but ASM keeps trying at this interval instead of giving up forever.
#
# Giving up was the second half of the bug. The retry budget was only reset by
# a successful acquisition or by the device disappearing, so on the common
# setup where the dongle never leaves its port, a single slow boot meant the
# popup stayed until the next physical replug. Nothing else in the running
# system would ever re-check. With a slow watch, a late udev, a manual
# `udevadm trigger` or a rules install from any other window repairs ASM on
# its own, and the dialog the user is looking at stops being the only way out.
_USB_PERMISSION_WATCH_INTERVAL = 30.0


# usb.core.Device objects whose libusb handle has been disposed (#435).
#
# Disposing closes the handle, but the libusb_device itself is only freed by
# the last libusb_unref_device(), which pyusb issues from a finalizer. For a
# device that has left the bus, that last unref used to land whenever Python
# happened to collect the object — typically while deallocating an asyncio
# task that still held it in a local — and libusb 1.0.x segfaulted there four
# times in two weeks on a Nova 5 dongle that kept re-enumerating. Keeping the
# object referenced means that free never happens behind our back. The cost is
# a few hundred bytes per re-enumeration; entries for devices still on the bus
# (libusb's own device list keeps those alive anyway) are dropped once the
# list grows, so a dongle cycling for days does not grow it without bound.
_RETIRED_USB_DEVICES: list[Any] = []
_RETIRED_USB_DEVICES_SOFT_CAP = 64
try:
    # Interpreter shutdown clears module globals and would run those
    # finalizers after all, in no particular order with libusb_exit(). One
    # extra reference keeps the list itself out of that teardown.
    import ctypes as _ctypes
    _ctypes.pythonapi.Py_IncRef(_ctypes.py_object(_RETIRED_USB_DEVICES))
except Exception:  # noqa: BLE001 — best effort, e.g. on a PyPy build
    pass


def _usb_device_still_attached(device: Any) -> bool:
    try:
        return Path(f"/dev/bus/usb/{int(device.bus):03d}/{int(device.address):03d}").exists()
    except Exception:  # noqa: BLE001 — unknown means keep it
        return False


def _installed_udev_rules() -> str | None:
    """Path of the installed ASM udev rules file, or None when there is none."""
    from arctis_sound_manager.constants import UDEV_RULES_PATHS
    for path in UDEV_RULES_PATHS:
        if Path(path).is_file():
            return path
    return None


def _eacces_cause_hint(remedy: str) -> str:
    """Why an EACCES on detach most likely happened, for the error log (#435).

    With the rules on disk, "the rules are missing" sends the user to fix
    something that is not broken. The usual cause then is a dongle whose
    interfaces failed to come up (kernel log: "can't add hid device: -110"),
    or udev not having applied the rules to this device node yet.
    """
    rules = _installed_udev_rules()
    if rules is None:
        return ("udev rules are missing or have not been applied to the "
                "currently-attached device. " + remedy)
    return (f"The udev rules are installed ({rules}), so the device most likely "
            "is not answering (look for \"can't add hid device: -110\" in "
            "`journalctl -k`) or udev has not applied the rules to it yet. "
            "ASM keeps retrying on its own; if this persists, replug the dongle.")


def _usb_permission_retry_pending(engine: Any) -> bool:
    """Whether a permission retry timer is armed and has not fired yet (#435)."""
    # vars(): engines built without __init__ (tests) have no deadline.
    due = vars(engine).get('_usb_permission_retry_due', 0.0)
    return isinstance(due, float) and time.monotonic() < due


def retire_usb_device(device: Any) -> None:
    """Keep a disposed usb.core.Device alive for the rest of the process (#435)."""
    if device is None or any(d is device for d in _RETIRED_USB_DEVICES):
        return
    _RETIRED_USB_DEVICES.append(device)
    if len(_RETIRED_USB_DEVICES) > _RETIRED_USB_DEVICES_SOFT_CAP:
        _RETIRED_USB_DEVICES[:] = [
            d for d in _RETIRED_USB_DEVICES if not _usb_device_still_attached(d)
        ]

# Extra tokens a profile's update_sequence can use, for commands that carry a
# byte derived from the setting rather than the setting itself. The Nova Pro
# Omni's mic noise reduction needs both: an on/off byte telling the firmware
# which microphones are being adjusted, and a level the firmware requires to
# stay >= 1 even while that feature is off.
# GeneralSettings.usb_transport: how ASM talks to the headset.
_USB_TRANSPORT_LIBUSB = 0
_USB_TRANSPORT_HIDRAW = 1


# Module functions rather than methods: plenty of tests drive CoreEngine code
# with a MagicMock standing in for the engine, where any method call returns
# a truthy mock and would send everything down the hidraw path.
def _wants_hidraw(engine) -> bool:
    """True when the user chose the hidraw transport in Settings."""
    choice = getattr(getattr(engine, 'general_settings', None), 'usb_transport', 0)
    return isinstance(choice, int) and not isinstance(choice, bool) and choice == _USB_TRANSPORT_HIDRAW


def _active_hidraw(engine) -> 'HidrawTransport | None':
    """The open hidraw transport, or None on the libusb path."""
    transport = getattr(engine, '_hidraw', None)
    return transport if isinstance(transport, HidrawTransport) else None


# (product id, monotonic time) -> answer of udev_checker.hidraw_rules_cover().
# kernel_detach runs again on every EIO recovery, and inside a container the
# check shells out to the host: re-read at most once a minute.
_HIDRAW_RULES_CACHE: dict[int, tuple[float, bool]] = {}
_HIDRAW_RULES_CACHE_S = 60.0


def _hidraw_rules_allow(engine, usb_device) -> bool:
    """False only when the rules udev reads certainly lack a hidraw line.

    Unknown (no ASM rules file, unreadable, a mock device) counts as allowed:
    _open_hidraw then decides, as it did before this check existed.
    """
    pid = getattr(usb_device, 'idProduct', None)
    if not isinstance(pid, int):
        return True
    now = time.monotonic()
    cached = _HIDRAW_RULES_CACHE.get(pid)
    if cached is not None and now - cached[0] < _HIDRAW_RULES_CACHE_S:
        return cached[1]
    try:
        from arctis_sound_manager.udev_checker import hidraw_rules_cover
        allowed = hidraw_rules_cover(pid) is not False
    except Exception as e:  # noqa: BLE001 — never the thing that blocks a connect
        logging.getLogger(__name__).debug("hidraw rules check failed: %r", e)
        allowed = True
    _HIDRAW_RULES_CACHE[pid] = (now, allowed)
    return allowed
# How long to wait for the hidraw nodes after handing interfaces back to the
# kernel's HID driver.
_HIDRAW_NODE_WAIT_S = 2.0


# How often configure_virtual_sinks may rebuild the libusb context when the
# kernel lists a headset libusb does not (#325).
_LIBUSB_REFRESH_MIN_S = 30.0

_DERIVED_TOKENS = {
    'value.enabled': lambda value: 0 if value == 0 else 1,
    'value.at_least_1': lambda value: max(1, value),
    # A delay chosen in minutes that the firmware takes as big-endian
    # seconds on two bytes (Arctis 9 inactivity_timer, #331).
    'value.minutes_as_seconds_hi': lambda value: (value * 60) >> 8 & 0xff,
    'value.minutes_as_seconds_lo': lambda value: (value * 60) & 0xff,
    # Byte n (little-endian) of a value wider than one byte: a setting whose
    # frame carries a 16-bit level, or several fields that move together
    # (Arctis 5 2017 dynamic range compression, #331).
    'value.b0': lambda value: value & 0xff,
    'value.b1': lambda value: value >> 8 & 0xff,
    'value.b2': lambda value: value >> 16 & 0xff,
}


# How long init_device() waits for settings-readback replies before pushing
# the profile's settings anyway. A reply takes milliseconds; this only bounds
# a headset that never answers.
_READBACK_WAIT_S = 0.5
# A base station (`settings_readback_wins`) answers later than that — over a
# second on a Nova Pro Wireless right after it enumerates — and its reply is
# the one that counts, so it gets longer. Still unanswered past it, device_init
# leaves the settings that reply covers alone and the reply wins when it comes
# (#376: the saved mic gain kept going out over the one set on the base).
_READBACK_WINS_WAIT_S = 3.0

# Issue #238: on some families (Nova Pro Omni) the ChatMix event stream stays
# dead after a system resume until the DAC is replugged, even though
# configure_virtual_sinks() re-acquires the USB handle cleanly. A USB reset
# (USBDEVFS_RESET) forces the port to re-enumerate — see resume_from_sleep().
# Rate-limited independently of the settings replay above: a reset drops the
# ALSA node for a couple of seconds, so it gets a wider minimum interval and
# at most one attempt per suspend/resume cycle.
_USB_RESET_MIN_INTERVAL_S = 60.0
_USB_RESET_SETTLE_S = 2.0
# Consecutive EOVERFLOW reads on one interface (one every ~0.5 s) before the
# device is taken for stuck and reset (#317).
_OVERFLOW_RESET_STREAK = 10
# Still overflowing ~30 s in, reset included: the dongle is stuck and every
# read is one more babble on the bus, for nothing. Hours of it at two a second
# ended with the dongle dropping off the bus, which it does not do without ASM
# (#479); a hub answers babble by disabling the port. Try rarely instead.
_OVERFLOW_BACKOFF_STREAK = 60
_OVERFLOW_BACKOFF_S = 30.0
_RESUME_STATUS_PROBE_TIMEOUT_S = 3.0
# Worst case observed across profiles: init_sleep_length_ms tops out at 5s
# (Nova Pro Omni/Elite/Wireless family) plus a few more seconds for
# device_init itself once time_between_commands_ms pacing is applied to
# every frame. Generous on purpose — this only gates how long the resume
# status probe waits before giving up on configure_virtual_sinks() ever
# finishing, not a normal-path duration.
_RESUME_CONFIGURE_WAIT_TIMEOUT_S = 12.0


# Breadcrumb file for bug reports — see CoreEngine._record_usb_reset_attempt.
_RESUME_RESET_STATE_PATH = Path.home() / '.config' / 'arctis_manager' / 'usb_resume_reset_state.json'


#: Auto mic-switch trigger, stored as an int in the ``micro_autoswitch`` setting.
_MIC_AUTOSWITCH_MODES = {0: 'off', 1: 'connection', 2: 'mute', 3: 'both'}


def resolve_mic_autoswitch_target(
    mode: str,
    key: str,
    online_var: str | None,
    is_online: bool,
    mic_muted: bool,
    alt_source: str,
) -> str | None:
    """Decide which source the Sonar Micro EQ input should switch to.

    Pure so it can be tested without a live device. Returns the target for
    ``micro_input_source`` — ``"__auto__"`` (headset mic) or *alt_source* — or
    ``None`` when *key* is not the trigger for *mode* (nothing to do). Returns
    ``None`` too when the feature is off or no alternate is configured, which is
    what keeps it inert on any headset that never reports the matching status.
    """
    if mode == 'off' or not alt_source:
        return None
    if mode == 'connection' and online_var is not None and key == online_var:
        return alt_source if not is_online else '__auto__'
    if mode == 'mute' and key == 'mic_status':
        return alt_source if mic_muted else '__auto__'
    if mode == 'both' and ((online_var is not None and key == online_var) or key == 'mic_status'):
        # Either condition engages the alternate; the headset mic returns only
        # when it is both connected and unmuted (community request).
        return alt_source if (not is_online or mic_muted) else '__auto__'
    return None


def _overflow_stuck(counts: dict[int, int]) -> bool:
    """True once a listened interface has done nothing but overflow for long."""
    return any(count >= _OVERFLOW_BACKOFF_STREAK for count in counts.values())


class CoreEngine(WatchdogMixin, HealthMixin, RedirectMixin, LoopbacksMixin,
                 ProbeMixin, ReplayMixin, EqMixin, StatusMixin):
    logger: logging.Logger
    device_configurations: list[DeviceConfiguration]
    pa_audio_manager: PulseAudioManager
    usb_devices_monitor: USBDevicesMonitor

    device_config: DeviceConfiguration | None = None
    usb_device: TypedDevice | None = None
    general_settings: GeneralSettings
    # None until a headset has been set up — and for good in generic mode
    # (#189), which has no headset to hold settings for. A bare annotation
    # left the attribute missing there, so GetSettings raised AttributeError
    # and the GUI Settings page came up blank (#259/#290).
    device_settings: DeviceSettings | None = None

    # Set to True when kernel_detach hits EACCES on a USB interface — read by
    # the GUI (via D-Bus GetSettings) to surface UdevRulesDialog(mode="reload").
    # Cleared automatically on the next successful kernel_detach pass.
    permission_error: bool = False

    device_status: ObservableDict[str, int]|None = None
    oled_manager: 'OledManager | None' = None

    media_mix: int
    chat_mix: int
    _active_extra_dial_interfaces: list[int]


    # Serializes a USB reset with any release of the same handle. The reset
    # re-enumerates the device, so the pyudev thread sees it and releases the
    # "stale" handle while USBDEVFS_RESET is still running on it in the main
    # thread: libusb aborted the daemon on a destroyed mutex (#374). Never
    # held across an await. Class-level: one engine per process, and several
    # tests build theirs without __init__.
    _usb_reset_lock = threading.Lock()

    def __init__(self) -> None:
        self.media_mix = 100
        self.chat_mix = 100
        self._mix_applied = False
        self._active_extra_dial_interfaces = []
        # EIO streak per listened interface (see listen_endpoint_loop).
        self._eio_counts: dict[int, int] = {}
        # EOVERFLOW streak per listened interface, and whether the USB reset
        # it may trigger was already used up (see _on_listen_overflow).
        self._overflow_counts: dict[int, int] = {}
        self._overflow_reset_spent = False
        # Interfaces the profile names but this model does not expose. Kept so
        # the "no endpoint" warning is logged once per connection rather than
        # on every read attempt.
        self._endpointless_interfaces: set[int] = set()
        # The hidraw nodes in use when the user chose that transport and it
        # could be opened; None means the libusb path. usb_transport_active
        # says which one is really talking to the headset, for the log and
        # the bug report (the setting alone does not: hidraw falls back).
        self._hidraw: HidrawTransport | None = None
        self._hidraw_failure: str | None = None
        self.usb_transport_active: str = 'libusb'
        self._device_lock = threading.RLock()
        self._usb_write_lock = threading.Lock()
        # monotonic() of the last frame send_command() put on the wire, so the
        # next one can honour time_between_commands_ms whoever sends it (#271).
        self._last_usb_write_monotonic: float = 0.0

        # Set to True when kernel_detach hits EACCES on a USB interface
        # (udev rules missing or not yet applied to the connected device).
        # Read by the GUI to surface a "Fix permissions" action.
        self.permission_error: bool = False
        # True once the fast retries are spent and the slow watch is armed,
        # so only one timer chain runs and the error is logged once.
        self._usb_permission_watching: bool = False
        # How many permission retries are still pending for this device. A
        # dongle plugged in before boot can be enumerated before its access
        # rights are in place, so the very first acquisition of the session
        # races udev and loses; see _schedule_usb_permission_retry().
        self._usb_permission_attempt: int = 0

        self.general_settings = GeneralSettings.read_from_file()
        # Contradictions found by settings_sanity at device setup (#444);
        # read by the bug reporter.
        self._settings_findings: list[str] = []
        # Findings about the system as it is now (a device absent), kept apart:
        # the health tick re-checks them and drops each one once it is no
        # longer true (settings_sanity.live_findings).
        self._settings_live_findings: list[str] = []
        self._settings_sanity_key: str | None = None

        self.logger = logging.getLogger('CoreEngine')
        self.pa_audio_manager = PulseAudioManager.get_instance()
        self.usb_devices_monitor = USBDevicesMonitor.get_instance()

        # Dynamic loopback manager: owns the pw-loopback child processes for
        # Arctis_Game / Arctis_Chat / Arctis_Media virtual sinks.
        self.loopback_manager = LoopbackManager()

        # Futures waiting on a specific reply opcode from listen_endpoint_loop
        # (e.g. read_hardware_eq()'s 0x32/0xA6 queries). Only that loop ever
        # reads the listen endpoint, so a request/response caller must not
        # open a second reader on it — racing the daemon's own continuous
        # status polling for whichever packet the kernel hands out next would
        # lose packets on both sides. Registering a future here and letting
        # the existing reader resolve it keeps there being exactly one
        # reader.
        self._raw_response_waiters: dict[int, list[asyncio.Future]] = {}
        # Every listen-endpoint frame also goes to these lists while one is
        # registered — probe_device() records what follows each query without
        # knowing in advance which byte its reply starts with.
        self._frame_taps: list[list[list[int]]] = []
        # Settings-readback replies still awaited by init_device(): it must not
        # push settings before they are in, or a never-chosen setting goes out
        # as the profile default while the reply adopts the device's own value.
        self._readback_pending: set[int] = set()
        self._readback_done = threading.Event()
        # True only between the start readback and device_init: a late reply
        # must not undo what device_init has just pushed.
        self._readback_wins_window = False
        # Readback queries a base station had not answered when device_init
        # ran: their reply still wins when it arrives, since device_init did
        # not push the settings they cover (#376).
        self._readback_late_wins: set[int] = set()

        # Requests sent whose replies carry no opcode (status mappings with
        # `reply_to`), oldest first: the device answers in order, so the next
        # frame read answers the head of this queue (#305).
        self._untagged_requests_pending: deque[int] = deque()
        # When the last reply to status.request was read — ASM's own or one
        # the kernel driver asked for (kernel_status_poll).
        self._last_status_reply_monotonic = float('-inf')
        self._kernel_poll_shared: bool | None = None
        self._kernel_poll_shared_since = float('-inf')
        # True while `asm-cli tools probe` runs: its window keeps every frame,
        # so a status poll landing inside it was recorded as the probe's reply
        # (#363: rf_status filed under read_onboard_profile_0).
        self._status_poll_paused = False

        # EQ mode the on-device equaliser was last set for ("sonar"/"custom"),
        # so reconcile_hardware_eq_mode() writes on a change and stays quiet
        # otherwise. None until the first reconciliation.
        self._applied_eq_mode: str | None = None

        # Readiness tracking for the periodic re-scan (issue #76).
        # A device present at boot fires no udev 'add' event; these flags let
        # loop() retry detection until the USB/ALSA stack is fully ready.
        self._device_ready: bool = False
        self._detect_lock = threading.Lock()   # serialises detection attempts
        self._rescan_in_flight: bool = False
        self._logged_no_device: bool = False   # throttle the "no device" warning
        self._warned_no_out_endpoint: bool = False  # log once per device attach
        self._last_recreate_loopbacks: float = 0.0  # debounce rapid D-Bus calls
        # Serialises Spatial Audio applies (#169): a filter-chain restart is
        # blocking, so a second slider-driven call arriving mid-restart is
        # dropped rather than overlapped — the conf already reflects the latest
        # JSON, so the in-flight restart loads it.
        self._spatial_apply_lock = threading.Lock()
        # Serialises apply_streamer_mode(): a quick on/off/on must not run two
        # filter-chain restarts over each other.
        self._streamer_apply_lock = threading.Lock()

        # Channels whose persisted virtual-sink volume still needs to be
        # re-asserted after a (re)creation, mapped to remaining retry ticks
        # (issue #134). Populated by setup_loopbacks and the watchdog's
        # dead-process pass; drained by the watchdog once each sink appears.
        self._volume_restore_pending: dict[str, int] = {}

        # Incremented every time the loopback set is torn down and rebuilt for
        # a device (attach, reconnect, teardown). The watchdog's per-channel
        # anti-flap state is keyed by channel *name*, which outlives the
        # processes it describes; comparing this counter lets it tell "the same
        # troubled channel" from "a brand new process that happens to have the
        # same name" and reset accordingly.
        self._device_session_id: int = 0

        # When the settings last went out to the headset, and the timer that
        # will send them again once it comes back on. See
        # _schedule_settings_replay().
        self._last_settings_push: float = 0.0
        self._settings_replay_timer: threading.Timer | None = None
        # Pending "redirect on disconnect" after the headset reported offline;
        # see on_device_status_changed (#349).
        self._offline_redirect_timer: threading.Timer | None = None
        # The first offline redirect of this run is unconditional: with the
        # headset already off at start, the default is wherever WirePlumber
        # or a previous quit left it. Cleared by the first one, or as soon as
        # the headset is seen on; re-armed when PipeWire restarts under us.
        self._offline_redirect_at_start = True
        # Last disconnect device warned about as matching no output.
        self._unresolved_disconnect_device: str | None = None

        # Guards for the resume-time USB reset escalation (#238). Reset by
        # prepare_for_sleep() so at most one attempt happens per suspend cycle;
        # the monotonic timestamp additionally rate-limits across cycles.
        self._resume_reset_attempted: bool = False
        # -inf, not 0.0: monotonic() counts from boot, so a daemon started at
        # login would otherwise see a reset "0s ago" and skip the first one.
        self._last_usb_reset_monotonic: float = float('-inf')
        # One init_device-triggered reset per wedge, not one per minute (#299):
        # with every write timing out, the 38-command init itself outlasts
        # _USB_RESET_MIN_INTERVAL_S, so the rate limit alone let each failed
        # init fire a fresh reset — the headset dropped off the bus every
        # couple of minutes, taking the audio with it. Re-armed only once an
        # init succeeds again, or on the next suspend.
        self._wedged_reset_spent: bool = False

        # configure_virtual_sinks() runs on the pyudev observer thread, which
        # must not block (it is the single path for every USB hotplug event,
        # not just this device's) — so a profile's init_sleep_length_ms is
        # served by a background timer rather than a plain time.sleep(). This
        # event is cleared when detection starts and set once the deferred
        # (or immediate, when no settle is needed) work finishes, so anything
        # that needs to wait for a real configuration — resume_from_sleep()'s
        # status probe, in particular — has something to wait on instead of
        # assuming configure_virtual_sinks() already did the work by the time
        # it returns.
        self._device_configured_event = threading.Event()
        self._device_configured_event.set()  # nothing pending yet
        self._pending_init_timer: threading.Timer | None = None

        # The main asyncio loop, captured in start() — lets a plain
        # threading.Timer callback (replay_device_settings runs on one, not
        # on the loop) run an async probe via run_coroutine_threadsafe.
        self._main_event_loop: asyncio.AbstractEventLoop | None = None
        # Output devices muted for a chain rebuild, and the unmute timer.
        self._hushed: set[str] = set()
        self._hush_timer = None

        self.reload_device_configurations()
        self.usb_devices_monitor.register_on_connect(self.on_device_connected)
        self.usb_devices_monitor.register_on_disconnect(self.on_device_disconnected)
        # A charging case is read on the side, never as the driven device.
        self.charging_case = ChargingCaseMonitor(lambda: self.device_configurations)
        self.usb_devices_monitor.register_on_connect(self.charging_case.on_device_connected)
        self.usb_devices_monitor.register_on_disconnect(self.charging_case.on_device_disconnected)
    
    def new_device_status(self) -> ObservableDict:
        device_status = ObservableDict()
        device_status.add_observer(self.on_device_status_changed)

        return device_status

    # ── Loopback helpers ──────────────────────────────────────────────────────

    @staticmethod
    def _read_eq_mode_is_sonar() -> bool:
        """Return True if the EQ mode file indicates Sonar mode.

        The mode file lives at ``~/.config/arctis_manager/.eq_mode``.
        If the file is absent or contains anything other than ``"sonar"``,
        simple (non-Sonar) mode is assumed.
        """
        # Safe mode wins over the stored choice (issue #203). When the
        # filter-chain crash-loops, _enter_filter_chain_safe_mode() moves the
        # ASM confs aside, so effect_input.sonar-*-eq no longer exists — but
        # this function kept answering "sonar", so make_specs() went on
        # pointing every loopback at a node that was gone. The loopbacks were
        # then unlinkable and the user got silence, from the very mechanism
        # whose log line promises "audio will be flat but stable".
        #
        # The stored mode is left untouched: this is a live override, and Sonar
        # comes back on its own when safe mode is cleared.
        try:
            from arctis_sound_manager.sonar_to_pipewire import \
                is_filter_chain_safe_mode_armed
            if is_filter_chain_safe_mode_armed():
                return False
        except Exception:
            pass

        state_file = Path.home() / ".config" / "arctis_manager" / ".eq_mode"
        try:
            return state_file.exists() and state_file.read_text().strip() == "sonar"
        except OSError:
            return False

    def setup_loopbacks(self) -> None:
        """Create or recreate the Arctis virtual loopbacks for the current mode.

        Reads the EQ mode from disk, resolves physical output nodes from
        ``device_state``, builds ``LoopbackSpec`` objects via ``make_specs``,
        and calls ``LoopbackManager.recreate_all`` to tear down any existing
        loopbacks and launch fresh ``pw-loopback`` processes.

        No-op (with a log message) when no device is registered in
        ``device_state`` — the loopbacks will be created when the device is
        detected and ``configure_virtual_sinks`` is called.
        """
        if not device_state.is_device_set():
            self.logger.info("setup_loopbacks: no device registered, skipping loopback creation")
            return
        sonar = self._read_eq_mode_is_sonar()
        physical_game = device_state.get_physical_out_game()
        physical_chat = device_state.get_physical_out_chat()
        dev_name = device_state.get_channel_label()
        specs = make_specs(
            sonar=sonar,
            physical_game=physical_game,
            physical_chat=physical_chat,
            destination=self._channel_destination,
            device_name=dev_name,
            aux=bool(getattr(getattr(self, 'general_settings', None),
                          'aux_enabled', False)),
        )
        # Every loopback process is about to be replaced: this is a new device
        # session. Bumping the counter tells the watchdog to drop the anti-flap
        # bookkeeping it accumulated for the *previous* session's processes —
        # see _loopback_watchdog. Without it, a channel that flapped shortly
        # before the headset was switched off stays in cooldown for up to five
        # minutes after it comes back, silently skipped even though its process
        # is brand new.
        self._device_session_id += 1
        self._hush_outputs_while_rebuilding({physical_game, physical_chat})
        # The channels vanish and come back with new indices: what PipeWire or
        # WirePlumber does to the streams meanwhile is not the user's choice,
        # so tell the router not to save it (#353; same window the filter-chain
        # restarts open). Closed once the streams have been put back below.
        try:
            from arctis_sound_manager import audio_reconfig
            audio_reconfig.begin()
        except Exception as e:  # noqa: BLE001 — never block a reconnect
            self.logger.debug("setup_loopbacks: reconfig window not opened: %r", e)
            audio_reconfig = None
        try:
            self.loopback_manager.recreate_all(specs)
            self.logger.info(
                "setup_loopbacks: loopbacks recreated (sonar=%s, game=%s, chat=%s)",
                sonar, physical_game, physical_chat,
            )
            self._link_loopbacks(specs)
            # The fresh pw-loopback sinks come up at 100%; queue a restore of
            # each channel's persisted level so the watchdog re-asserts it once
            # the sink appears (issue #134).
            self._queue_volume_restore(spec.channel for spec in specs)
            # This is the headset attach/reconnect path: all three sinks were
            # just destroyed and recreated with new indices, so every app the
            # user had pinned to them (routing_overrides.json) has fallen back
            # to the system default. Nothing replayed those pins here — only a
            # Chat recreate in the watchdog did — so after a replug, Firefox,
            # games and video players silently stopped following the headset.
            try:
                from arctis_sound_manager.pw_utils import (
                    reapply_routing_overrides, restore_channel_streams)
                reapply_routing_overrides()
                # And the apps that were on a channel without a pin (#343).
                snapshot = getattr(self, '_channel_streams_before_teardown', None)
                if snapshot:
                    self._channel_streams_before_teardown = None
                    restore_channel_streams(snapshot)
            except Exception as exc:
                self.logger.warning(
                    "setup_loopbacks: could not reapply routing overrides: %r", exc
                )
        except Exception as exc:
            self.logger.error("setup_loopbacks: failed to recreate loopbacks: %r", exc)
        finally:
            # end() keeps a short tail, past which the router may record
            # moves again; a window left open expires on its own.
            if audio_reconfig is not None:
                try:
                    audio_reconfig.end()
                except Exception:  # noqa: BLE001
                    pass

    def _restore_channel_volumes(self, channels) -> set[str]:
        """Re-apply persisted virtual-sink volumes for *channels*.

        Returns the subset of *channels* whose sink was not present yet (so the
        caller can retry on a later tick). A channel with no saved volume, or
        no known loopback spec, is treated as done (not returned) — there is
        nothing to restore and nothing to wait for.

        Only fires on discrete (re)creation events, never continuously, so it
        re-asserts the user's level after ASM churns the sink without fighting a
        deliberate change the user makes from the system mixer afterwards.
        """
        saved = load_channel_volumes()
        specs = self.loopback_manager.specs()
        still_pending: set[str] = set()
        for channel in channels:
            spec = specs.get(channel)
            if spec is None:
                continue
            pct = saved.get(spec.capture_name)
            if pct is None:
                continue
            if not self.pa_audio_manager.set_sink_volume_by_node(spec.capture_name, pct):
                still_pending.add(channel)
            else:
                self.logger.info(
                    "restored volume %d%% on %s (issue #134)", pct, spec.capture_name,
                )
        return still_pending

    def recreate_loopbacks_game_media(self) -> None:
        """Recreate only Game and Media loopbacks, leaving Chat intact.

        After a filter-chain restart (EQ preset / profile change), Chat
        (always 2ch) auto-reconnects to effect_input.sonar-chat-eq without
        being recreated.  Keeping Arctis_Chat alive prevents Discord and other
        Electron apps from losing the sink from their device list — they
        enumerate devices once and do not detect sinks that reappear.

        Uses the same debounce as recreate_loopbacks.
        """
        now = time.monotonic()
        elapsed = now - self._last_recreate_loopbacks
        if elapsed < self._RECREATE_DEBOUNCE_S:
            self.logger.debug(
                "recreate_loopbacks_game_media: debounced (%.1f s since last call)",
                elapsed,
            )
            return
        self._last_recreate_loopbacks = now
        self.logger.info("recreate_loopbacks_game_media: requested via D-Bus")
        try:
            if not device_state.is_device_set():
                self.logger.info("recreate_loopbacks_game_media: no device, skipping")
                return
            sonar = self._read_eq_mode_is_sonar()
            if sonar:
                self._repair_sonar_configs()
            physical_game = device_state.get_physical_out_game()
            physical_chat = device_state.get_physical_out_chat()
            dev_name = device_state.get_channel_label()
            specs = make_specs(
                sonar=sonar,
                physical_game=physical_game,
                physical_chat=physical_chat,
                destination=self._channel_destination,
                device_name=dev_name,
                aux=bool(getattr(getattr(self, 'general_settings', None),
                              'aux_enabled', False)),
            )
            recreated = [s for s in specs if s.channel != "chat"]
            snapshot = self._snapshot_sink_streams([s.capture_name for s in recreated])
            for spec in recreated:
                self.loopback_manager.recreate(spec)  # keep Arctis_Chat alive — Discord-safe
            self._link_loopbacks(recreated)
            self._restore_sink_streams(snapshot)

            self.logger.info(
                "recreate_loopbacks_game_media: game+media recreated, chat preserved"
            )
        except Exception as exc:
            self.logger.error("recreate_loopbacks_game_media: unexpected error: %r", exc)

    def ensure_optional_loopbacks(self) -> list[str]:
        """Start the opt-in loopbacks (Aux) that are switched on but not running.

        The Aux sink used to exist only if ``setup_loopbacks()`` ran after the
        setting was on. Turning it on while the headset was away (or any path
        that left a device registered without a rebuild) therefore left the
        setting on and no ``Arctis_Aux`` sink, until the next full device
        configure. Idempotent and cheap: a dict lookup when nothing is missing.
        Returns the channels it started.
        """
        if not device_state.is_device_set():
            return []
        if not bool(getattr(getattr(self, 'general_settings', None), 'aux_enabled', False)):
            return []
        known = self.loopback_manager.specs()
        specs = make_specs(
            sonar=self._read_eq_mode_is_sonar(),
            physical_game=device_state.get_physical_out_game(),
            physical_chat=device_state.get_physical_out_chat(),
            destination=self._channel_destination,
            device_name=device_state.get_channel_label(),
            aux=True,
        )
        missing = [s for s in specs
                   if s.channel in OPTIONAL_CHANNELS and s.channel not in known]
        for spec in missing:
            self.logger.info("ensure_optional_loopbacks: %s is enabled but missing — "
                             "creating it", spec.capture_name)
            self.loopback_manager.start(spec)
        if missing:
            self._link_loopbacks(missing)
            self._queue_volume_restore(s.channel for s in missing)
        return [s.channel for s in missing]

    def recreate_loopback_single(self, channel: str) -> None:
        """Recreate the loopback for a single channel, leaving all others intact.

        Used when only one EQ channel's preset changed — avoids disrupting the
        sibling channel's audio stream (e.g. editing Media EQ no longer cuts Game).
        Chat is never recreated via this path: it auto-reconnects after a
        filter-chain restart without process teardown.

        Uses the same debounce timestamp as recreate_loopbacks_game_media so
        rapid successive per-channel calls are also throttled.
        """
        if channel not in ("game", "media"):
            self.logger.debug(
                "recreate_loopback_single: channel=%r has no Arctis_* loopback, skipping",
                channel,
            )
            return
        now = time.monotonic()
        elapsed = now - self._last_recreate_loopbacks
        if elapsed < self._RECREATE_DEBOUNCE_S:
            self.logger.debug(
                "recreate_loopback_single(%s): debounced (%.1f s since last call)",
                channel, elapsed,
            )
            return
        self._last_recreate_loopbacks = now
        self.logger.info("recreate_loopback_single: channel=%r requested via D-Bus", channel)
        try:
            if not device_state.is_device_set():
                self.logger.info("recreate_loopback_single: no device, skipping")
                return
            sonar = self._read_eq_mode_is_sonar()
            physical_game = device_state.get_physical_out_game()
            physical_chat = device_state.get_physical_out_chat()
            dev_name = device_state.get_channel_label()
            specs = make_specs(
                sonar=sonar,
                physical_game=physical_game,
                physical_chat=physical_chat,
                destination=self._channel_destination,
                device_name=dev_name,
                aux=bool(getattr(getattr(self, 'general_settings', None),
                              'aux_enabled', False)),
            )
            for spec in specs:
                if spec.channel == channel:
                    snapshot = self._snapshot_sink_streams([spec.capture_name])
                    self.loopback_manager.recreate(spec)
                    self._link_loopbacks([spec])
                    self._restore_sink_streams(snapshot)
                    self.logger.info(
                        "recreate_loopback_single: channel=%r recreated", channel,
                    )
                    return
            self.logger.warning("recreate_loopback_single: spec for channel=%r not found", channel)
        except Exception as exc:
            self.logger.error("recreate_loopback_single: unexpected error: %r", exc)

    def start(self) -> Coroutine:
        self._stopping = False
        self._main_event_loop = asyncio.get_running_loop()
        self.usb_devices_monitor.start()
        self.charging_case.scan()
        self._recover_hushed_outputs()

        # Apply the configured quantum (#183) — including 0, which is what
        # makes this self-healing: if a previous run was killed before stop()
        # could release it, the forced value would otherwise stay set for the
        # whole session with nothing left to undo it.
        try:
            from arctis_sound_manager.pw_utils import apply_force_quantum
            apply_force_quantum(int(getattr(self.general_settings, 'pipewire_quantum', 0)))
        except Exception as exc:
            self.logger.warning("start(): could not apply quantum setting: %r", exc)

        return self.loop()
    
    def stop(self):
        self.logger.info("Stopping CoreEngine...")
        self._stopping = True
        # One look for the redirect target on the way out, no retries (#478).
        self.pa_audio_manager.shutting_down = True
        self.usb_devices_monitor.stop()
        self.charging_case.stop()
        self._hush_outputs_for_shutdown()
        # Honor "redirect on disconnect" *before* tearing down the loopbacks.
        # redirect_audio_on_disconnect() only fires when the current default is
        # still an Arctis-owned sink (its guard); once stop_all() removes the
        # Arctis_* sinks below, PipeWire falls back to some other device and the
        # guard no longer matches — which is why quitting ASM left audio on the
        # wrong output instead of the user's configured disconnect device.
        # teardown() calls this again later, but by then it's a no-op.
        try:
            self.redirect_audio_on_disconnect()
        except Exception as exc:
            self.logger.warning("stop(): redirect on disconnect failed: %r", exc)
        # Stop all pw-loopback child processes so they don't become orphans
        # when the daemon exits via SIGTERM/SIGINT.  Without this, every
        # `systemctl --user restart arctis-manager` leaves orphan processes
        # that conflict with the next startup (duplicate node.name).
        # Called synchronously from an asyncio signal handler, so we keep it
        # fast and best-effort — never raise.
        try:
            self.loopback_manager.stop_all()
        except Exception as exc:
            self.logger.warning("stop(): error stopping loopbacks: %r", exc)

        # Release the forced quantum (#183). It is a system-wide PipeWire
        # setting, so leaving it set would keep every other application on a
        # larger buffer for the rest of the session, long after ASM is gone.
        if getattr(self.general_settings, 'pipewire_quantum', 0):
            try:
                from arctis_sound_manager.pw_utils import apply_force_quantum
                apply_force_quantum(0)
            except Exception as exc:
                self.logger.warning("stop(): could not release forced quantum: %r", exc)

    # The ChatMix dial is an analogue control, and an analogue control that
    # nobody is touching still reports a position wobbling by a point: a
    # headset left alone on the desk sends 100, 99, 100, 99 … for as long as it
    # is on. Every one of those used to be written to the virtual sinks, which
    # on a desktop whose default output *is* one of them — and ASM makes
    # Arctis_Media the default — means the system volume OSD popping up over
    # whatever the user is doing, every few seconds, on its own. A move this
    # small is noise, not an intent: a hand on the dial moves it further.
    _MIX_JITTER_TOLERANCE = 1

    def _mix_is_jitter(self, new_media_mix: int, new_chat_mix: int) -> bool:
        """Whether a new dial reading is too small a move to be a real one.

        Both channels have to be within tolerance — a genuine turn moves at
        least one of them further. The travel ends (0 and 100) are always taken
        as real even when they are one point away: those are the positions the
        user can feel, and stopping a point short of silence (or of full
        volume) is exactly the kind of "not quite right" the dial is used to
        fix.
        """
        for new, current in ((new_media_mix, self.media_mix),
                             (new_chat_mix, self.chat_mix)):
            if new != current and new in (0, 100):
                return False
            if abs(new - current) > self._MIX_JITTER_TOLERANCE:
                return False
        return True

    def manage_mix_change(self):
        if not self.device_status or not self.device_config:
            return

        new_media_mix = self.device_status.get('media_mix', None)
        new_chat_mix = self.device_status.get('chat_mix', None)

        if new_media_mix is None or new_chat_mix is None:
            return

        new_media_mix = parsed_status({'media_mix': new_media_mix}, self.device_config).get('media_mix', self.media_mix)
        new_chat_mix = parsed_status({'chat_mix': new_chat_mix}, self.device_config).get('chat_mix', self.chat_mix)

        # The first reading is always written: the mix streams come back at
        # whatever level WirePlumber remembered, which need not be where the
        # dial sits now.
        first = not getattr(self, '_mix_applied', False)
        if not first and new_media_mix == self.media_mix and new_chat_mix == self.chat_mix:
            return
        if not first and self._mix_is_jitter(new_media_mix, new_chat_mix):
            # Deliberately not stored: keeping the settled values as the
            # reference is what lets a slow, real turn accumulate past the
            # tolerance instead of drifting one ignored point at a time.
            self.logger.debug(
                "Ignoring ChatMix jitter: media %d→%d, chat %d→%d",
                self.media_mix, new_media_mix, self.chat_mix, new_chat_mix,
            )
            return

        self.media_mix = new_media_mix
        self.chat_mix = new_chat_mix
        self._mix_applied = True
        self.pa_audio_manager.set_mix(self.media_mix, self.chat_mix)
    
    async def listen_endpoint_loop(self, interface_id: int):
        # Every early return here has to cost time. This runs one read and
        # ends, and loop() resubmits it the moment it does; a path that returns
        # without ever awaiting therefore spins a core (#211). It could not
        # before, because gather() held the turn until the slowest interface
        # finished, which quietly paced the failing ones too. Waiting on the
        # first completed read removed that accidental brake.
        # Snapshot under the lock, sleep outside it. This used to await inside
        # the `with`, which parks the coroutine while the event-loop thread
        # still owns the RLock. Anything else needing _device_lock from
        # another thread then blocks until this coroutine is resumed - and it
        # is not resumed if the loop thread itself goes on to block
        # synchronously. That is exactly the wake-from-suspend deadlock (#238,
        # 1.4.25): the pyudev thread in configure_virtual_sinks() waited here
        # holding _detect_lock, while resume_from_sleep() sat in a blocking
        # _detect_lock.acquire() on the loop thread. Neither could move, and
        # the daemon stayed frozen until SIGKILL.
        with self._device_lock:
            usb_device = self.usb_device
        if usb_device is None:
            await asyncio.sleep(_LISTEN_IDLE_BACKOFF_S)
            return

        hidraw = _active_hidraw(self)
        if hidraw is not None:
            # The kernel's HID driver does the reading; an interface it does
            # not hold (no hidraw node) is as good as one with no endpoint.
            endpoint, max_packet_size = (interface_id, 64) if hidraw.has(interface_id) else (None, None)
        else:
            try:
                endpoint, max_packet_size = self.guess_interface_endpoint('in', interface_id)
            except Exception:  # noqa: BLE001 — no such interface on this model
                # Raised before any await, this returned at once and loop()
                # resubmitted it at once: a busy loop (#369). Same as an
                # interface without an endpoint.
                endpoint, max_packet_size = None, None

        if not endpoint and endpoint != 0:
            # Declared in the YAML but absent on this model: permanent for as
            # long as this device is attached, so back off hard rather than ask
            # again every few milliseconds. Logged once per connection, not per
            # attempt, or it would fill the journal on its own.
            if interface_id not in self._endpointless_interfaces:
                self._endpointless_interfaces.add(interface_id)
                self.logger.warning(
                    'Failed to find listen interface endpoint %d for device: '
                    '%04x:%04x', interface_id,
                    usb_device.idProduct, usb_device.idVendor)
            await asyncio.sleep(_LISTEN_IDLE_BACKOFF_S)
            return

        try:
            # 1 s read timeout, not 200 ms: an interrupt IN read returns the
            # instant the device sends a frame, so a longer timeout does NOT add
            # latency — it only lowers how often the loop wakes on an idle
            # endpoint. Paired with the timeout no longer triggering a back-off
            # (see the except below), this is what makes a turned dial land in
            # milliseconds instead of every second or two (GameDAC 2 volume /
            # ChatMix responsiveness).
            if hidraw is not None:
                read_input = list(await asyncio.to_thread(hidraw.read, interface_id, max_packet_size, 1000))
            else:
                read_input = list(await asyncio.to_thread(usb_device.read, endpoint, max_packet_size, 1000))
            self._eio_counts.pop(interface_id, None)  # this interface read fine again
            self._overflow_counts.pop(interface_id, None)
            with self._device_lock:
                config_gone = self.device_config is None
            if config_gone:
                # Mid-disconnect: a read can still complete here, and loop()
                # resubmits the task at once. Without a wait this would spin
                # for as long as the frames keep arriving.
                await asyncio.sleep(_LISTEN_IDLE_BACKOFF_S)
                return

            if self.device_config.status is not None:
                self.logger.debug(f'Response: {read_input}')
                if read_input and read_input[0] == 0x07:
                    self.logger.debug(f'EVENT: {[hex(b) for b in read_input[:8]]}')

                # Which request this frame answers, for replies without an
                # opcode; None for an unsolicited frame.
                answers = None
                if self.device_config.status.untagged_requests and self._untagged_requests_pending:
                    answers = self._untagged_requests_pending.popleft()
                elif (self.device_config.status.request in self.device_config.status.untagged_requests
                      and interface_id == self.kernel_status_interface()):
                    # Nothing asked from here: the kernel driver did (Arctis 9).
                    answers = kernel_status_poll.request_answered(
                        usb_device.idProduct, read_input, self.device_config.status.request)
                main_request = self.device_config.status.request

                for mapping in self.device_config.status.response_mapping:
                    if mapping.reply_to is not None and mapping.reply_to != answers:
                        continue
                    starts_with = '' if mapping.starts_with is None else f'{mapping.starts_with:02x}'
                    if len(starts_with) % 2 != 0:
                        starts_with = f'0{starts_with}'
                    read_hex_str = ''.join(f'{byte:02x}' for byte in read_input)

                    if read_hex_str.startswith(starts_with):
                        if mapping.reply_to == main_request or mapping.starts_with == main_request:
                            self._last_status_reply_monotonic = time.monotonic()
                        device_status = mapping.get_status_values(read_input)
                        if self.device_status is None:
                            self.device_status = self.new_device_status()
                        self.device_status.update(device_status)

                        # If this packet arrived on an extra dial candidate interface, cache it
                        if interface_id not in self.device_config.listen_interface_indexes:
                            cached = self.device_settings.get_dial_interface()
                            if cached != interface_id:
                                self.logger.info(f"Dial interface detected on interface {interface_id}, caching")
                                self.device_settings.set_dial_interface(interface_id)
                                self._active_extra_dial_interfaces = [interface_id]

                self.manage_mix_change()
                # station_volume (the GameDAC wheel) is deliberately not
                # applied to any sink: the DAC already attenuates in hardware,
                # so mirroring it into PipeWire attenuated twice (#268).

            self._absorb_settings_readback(read_input)
            self._resolve_raw_response_waiters(read_input)
            for tap in self._frame_taps:
                tap.append(list(read_input))

            # Yield to the loop, but do not sleep. This used to be a flat
            # 100 ms after every frame, so a burst of wheel reports (the Nova
            # Pro Wired DAC pushes one 0x0725 per notch) was drained at ten per
            # second while usbhid drains it instantly. The DAC holds the next
            # event until the pending IN report has been read, so a quick spin
            # of the knob showed up late and in one jump (#321). Nothing here
            # can turn into a busy loop: a read with nothing to deliver blocks
            # for its full timeout, and every failure path below backs off.
            await asyncio.sleep(0)
        except usb.core.USBError as e:
            if isinstance(e, usb.core.USBTimeoutError) or e.errno == 110:  # ETIMEDOUT
                # A plain interrupt-read timeout is the NORMAL idle state — no
                # frame was pending — not an error, so it must not be backed off
                # from. The old 1 s sleep here left the endpoint deaf for a full
                # second at a time, so a dial's real-time push frames (0x0725
                # volume, 0x0745 ChatMix) were only picked up about once a
                # second — the "updates every few seconds / turn it back the
                # other way to register" the GameDAC 2 users saw. The read
                # timeout paces the loop on its own; just read again.
                pass
            elif e.errno == 16:  # EBUSY — interface genuinely busy, back off
                await asyncio.sleep(1.0)
            elif e.errno in (19, 2):  # ENODEV / ENOENT — dongle present, RF link gone
                self._enodev_count = getattr(self, '_enodev_count', 0) + 1
                if self._enodev_count == 1 or self._enodev_count % 50 == 0:
                    self.logger.warning('USB device unreachable (errno %d ×%d): %s',
                                        e.errno, self._enodev_count, e)
                await asyncio.sleep(1.0)
                if self._enodev_count >= 10:
                    self.logger.info('Device unreachable for >10 s, releasing handle to allow RF re-association')
                    self._enodev_count = 0
                    self.on_device_disconnected(0, 0)
            elif e.errno == 5:  # EIO — interface got rebound by the kernel driver (usbhid)
                # Counted per interface. One shared counter was reset by every
                # successful read on the status interface, so a dial candidate
                # that failed on every read never reached the recovery below
                # and logged "×1" at each attempt instead — ~10 000 lines in
                # three days, enough to rotate the journal within a day.
                eio_count = self._eio_counts.get(interface_id, 0) + 1
                self._eio_counts[interface_id] = eio_count
                if eio_count == 1 or eio_count % 20 == 0:
                    # Naming the driver, not just "the kernel driver": once
                    # hid-steelseries exists (Linux 7.3+) this line is what
                    # tells "usbhid/hid-generic won the race again" apart
                    # from "hid-steelseries is now actively polling this
                    # interface" — see INT-1 in docs/HARDWARE-QUESTIONS.md.
                    self.logger.warning(
                        'USB I/O error (errno 5 ×%d) on interface %d, currently held '
                        'by driver=%s: %s', eio_count, interface_id,
                        self._interface_kernel_driver(usb_device, interface_id), e)
                await asyncio.sleep(0.5)
                if eio_count == 10:
                    # ~5 s of consecutive EIO: try to reclaim the interface(s)
                    # from the kernel before giving up on this connection.
                    with self._device_lock:
                        usb_device, device_config = self.usb_device, self.device_config
                    if usb_device is not None and device_config is not None:
                        self.logger.info('Re-acquiring USB interfaces after repeated EIO errors')
                        self.kernel_detach(usb_device, device_config)
                elif eio_count >= 20 and interface_id in self._active_extra_dial_interfaces:
                    # A dial *candidate* (listed for a sibling model, e.g. the
                    # WoW Edition's interface 5) that the kernel driver keeps
                    # and that never yields a dial frame is not worth a device
                    # reset: the status interface is fine and audio is
                    # playing. Stop scanning it for this connection; the next
                    # connect starts the scan afresh.
                    self.logger.warning(
                        'Interface %d is not readable (EIO ×%d, held by driver=%s) — '
                        'giving up on it as a dial candidate for this connection',
                        interface_id, eio_count,
                        self._interface_kernel_driver(usb_device, interface_id))
                    self._active_extra_dial_interfaces = [
                        i for i in self._active_extra_dial_interfaces if i != interface_id]
                    self._eio_counts.pop(interface_id, None)
                elif eio_count >= 20:
                    self.logger.warning('EIO persists after re-acquisition attempt, forcing device reset')
                    self._eio_counts.pop(interface_id, None)
                    self.on_device_disconnected(0, 0)
            elif e.errno == 75:  # EOVERFLOW — the device sent more than a packet
                self._on_listen_overflow(interface_id, e)
                stuck = self._overflow_counts.get(interface_id, 0) >= _OVERFLOW_BACKOFF_STREAK
                await asyncio.sleep(_OVERFLOW_BACKOFF_S if stuck else 0.5)
            else:
                self._enodev_count = 0
                self.logger.warning('USB error: %s', e)
                await asyncio.sleep(0.5)
        except AttributeError:
            # self.usb_device can be None mid-disconnect. Costs a short wait:
            # loop() resubmits at once and nothing else here paces it.
            await asyncio.sleep(0.1)
        
    
    async def loop(self):
        # Keyed by interface so a finished read can be resubmitted on its own,
        # without waiting for the other interfaces (#211, see the wait() below).
        listen_tasks: dict[int, asyncio.Task] = {}
        listen_coroutines: list[asyncio.Task] = []
        poll_task: asyncio.Task | None = None
        # Unlike poll_task this is not tied to a connected headset: it watches
        # the audio graph, which outlives any single connection, and it must
        # not restart (and reset its once-per-session notice) on every replug.
        xrun_task: asyncio.Task = asyncio.create_task(self._xrun_watch_loop())
        last_rescan: float = 0.0
        while not self._stopping:
            if not self._device_ready:
                # Cancel any leftover tasks from a previous connection
                for task in listen_coroutines:
                    task.cancel()
                listen_coroutines = []
                listen_tasks.clear()
                if poll_task is not None:
                    poll_task.cancel()
                    poll_task = None

                # Periodically retry detection for devices present at boot.
                # Such devices fire no udev 'add' event, so without this retry
                # they would only appear after a replug or USB autosuspend
                # resume. (issue #76)
                event_loop = asyncio.get_event_loop()
                now = event_loop.time()
                # While a permission retry is pending it owns the retries,
                # with its own back-off: rescanning on top of it re-opened and
                # disposed a hung dongle every couple of seconds (#435).
                if (not self._rescan_in_flight
                        and not _usb_permission_retry_pending(self)
                        and (now - last_rescan) >= RESCAN_INTERVAL_S):
                    last_rescan = now
                    self._rescan_in_flight = True
                    event_loop.run_in_executor(None, self._rescan_for_device)

                await asyncio.sleep(0.1)
                continue

            if self.device_config is not None:
                all_listen = list(set(self.device_config.listen_interface_indexes + self._active_extra_dial_interfaces))

                # Resubmit only the interfaces whose read has come back, and
                # leave the others reading. Each task performs a single read
                # and returns, so this keeps one read in flight per interface.
                for interface_id in all_listen:
                    task = listen_tasks.get(interface_id)
                    if task is None or task.done():
                        if task is not None and not task.cancelled():
                            # gather(return_exceptions=True) used to swallow
                            # these. asyncio.wait() does not: an exception left
                            # unread on a discarded task logs "Task exception
                            # was never retrieved" on every turn of this loop.
                            exc = task.exception()
                            if exc is not None:
                                self.logger.debug(
                                    'listen loop on interface %d ended with %r',
                                    interface_id, exc)
                        listen_tasks[interface_id] = asyncio.create_task(
                            self.listen_endpoint_loop(interface_id))

                # An interface can leave the set: the dial candidate is dropped
                # once the real one is known. Stop reading from it.
                for interface_id in [i for i in listen_tasks if i not in all_listen]:
                    listen_tasks.pop(interface_id).cancel()

                listen_coroutines = list(listen_tasks.values())

                if poll_task is None or poll_task.done():
                    poll_task = asyncio.create_task(self._status_poll_loop())

            if not listen_coroutines:
                # Nothing to listen on. This guard was written when the wait
                # below was a gather(), which returns immediately on an empty
                # list and span this while-loop at 100% CPU without ever
                # yielding, so the event loop never acquired the D-Bus name and
                # the GUI found no daemon at all. It matters more now:
                # asyncio.wait() raises ValueError on an empty set rather than
                # spinning, which would take the loop down outright instead of
                # merely pinning a core.
                #
                # No headset reaches this: every profile declares at least one
                # listen interface, and the validation refuses one that does
                # not. The generic profile (#189) has none by definition, which
                # is how this surfaced — on hardware, not in a test.
                await asyncio.sleep(1)
                continue

            # FIRST_COMPLETED, not gather(): gather waits for every interface,
            # so the slowest one set the pace for all of them. On a Nova 7 the
            # ChatMix dial pushes its frames on one interface while another
            # only answers a polled status frame, and that quiet interface
            # blocks until its 1 s read timeout expires. Every dial frame
            # arriving during that second was read late or not at all, which is
            # the wheel "jumping from 100 to 53" instead of moving through the
            # values (#211). Waking on the first completed read and resubmitting
            # just that one keeps the dial at its own pace.
            await asyncio.wait(listen_coroutines,
                               return_when=asyncio.FIRST_COMPLETED)

        # Cleanup on stop
        for task in listen_coroutines:
            task.cancel()
        if poll_task is not None:
            poll_task.cancel()
        xrun_task.cancel()

    def _rescan_for_device(self) -> None:
        """Re-attempt detection for a device present at boot but not yet ready.

        A device already plugged in at startup fires no udev 'add' event, so
        without this retry it would never be picked up until a manual replug or
        a USB wake event. Called from loop() via run_in_executor. (issue #76)
        """
        try:
            # A detection already running (udev saw the device, or one is
            # waiting out init_sleep_length_ms with _device_ready still False)
            # is doing this work. Queuing behind its lock re-ran the whole
            # detection right after it finished: the stale-handle release,
            # loopbacks and init twice, a second audio cut on every replug
            # (#479).
            if not self._device_ready and not self._detect_lock.locked():
                self.configure_virtual_sinks(only_if_not_ready=True)
        except Exception as e:
            self.logger.warning("Periodic device re-scan failed: %r", e)
        finally:
            self._rescan_in_flight = False

    def on_device_connected(self, vendor_id: int, product_id: int, product_name: str = '') -> None:
        note_event('device-connected')
        for device_config in self.device_configurations:
            # An audio-only PID (the Pro Wireless base's ALSA card, #365) is
            # not selected by the scan, but its arrival is still a reason to
            # run it: the card may show up after the HID device was set up.
            if device_config.vendor_id == vendor_id and (
                    product_id in device_config.product_ids
                    or product_id in getattr(device_config, 'audio_product_ids', [])):
                if self._detect_lock.locked():
                    # A detection is already in progress (e.g. a burst of udev
                    # 'add' events for the same device) — skip this one instead
                    # of blocking on the lock, which would call
                    # configure_virtual_sinks() again right after the running
                    # one finishes and re-release the just-claimed USB handle
                    # (EBUSY window). If this event turns out to have been
                    # needed, the periodic _rescan_for_device() retry catches
                    # it (issue #90-adjacent, adapted from PR #104).
                    self.logger.debug("on_device_connected: detection already in progress, skipping")
                    return
                self.configure_virtual_sinks()
                return

        # Reached only when the connected device matches no YAML — surface this
        # loudly so unsupported PIDs are easy to spot in journalctl / bug
        # reports. Limited to the SteelSeries vendor to avoid noise from the
        # rest of the bus when running under the polling backend.
        if vendor_id != 0x1038:
            return

        # A charging case: ChargingCaseMonitor has its own callback for it.
        if any(c.vendor_id == vendor_id and getattr(c, 'charging_case', None)
               and product_id in c.charging_case.product_ids
               for c in self.device_configurations):
            return

        # Some hardware enumerates under more than one PID and only answers on
        # one of them — the Nova Pro Omni's DAC has a physical USB-1/USB-2/XBOX
        # switch, and two of the three positions are mute to us by design. Those
        # PIDs are declared in the owning YAML, so this is a known state to
        # explain, not an unsupported headset to report (#218).
        for device_config in self.device_configurations:
            if device_config.vendor_id != vendor_id:
                continue
            reason = device_config.known_unsupported_product_ids.get(product_id)
            if reason is not None:
                self.logger.warning(
                    f"USB device {vendor_id:04x}:{product_id:04x} is a {device_config.name}, "
                    f"but {reason}. ASM cannot control it in this state — no need to report it."
                )
                return

        self.logger.warning(
            f"USB device {vendor_id:04x}:{product_id:04x}"
            + (f" (iProduct: {product_name!r})" if product_name else "")
            + " appeared but no device YAML matches. "
            "If this is a SteelSeries Arctis headset, please open an issue "
            "with this PID and product name so support can be added."
        )
    
    def on_device_disconnected(self, vendor_id: int, product_id: int, product_name: str = '') -> None:
        note_event('device-disconnected')
        # vendor_id and product_id are not available. Check if the current device is still plugged in.

        if self.usb_device is None or self.device_config is None:
            return

        current_usb_device = self._find_hid_device(self.device_config.vendor_id, self.device_config.product_ids)

        if current_usb_device is None:
            # A replug is a fresh start: give the next acquisition its full
            # allowance of permission retries instead of inheriting a budget
            # already spent on the previous session.
            self._usb_permission_attempt = 0
            self._usb_permission_watching = False
            self.teardown()
    
    def _update_active_dial_interfaces(self) -> None:
        """Compute which extra interfaces (outside listen_interface_indexes) to scan for the dial.

        Uses the cached value from DeviceSettings if available, otherwise falls back to
        all dial_interface_candidates that are not already in listen_interface_indexes.
        """
        if not self.device_config:
            self._active_extra_dial_interfaces = []
            return

        # All declared dial interfaces that are not already covered by the status listener
        # A negative index is the YAML's "none" (audio-only profiles declare
        # dial_interface_index: -1). Scanning it made listen_endpoint_loop
        # raise at once on every turn and loop() resubmit it at once: 100 % of
        # a core on the Arctis Pro 2019 and Arctis 5 since 1.6.6 (#369).
        all_candidates = list({
            i for i in [self.device_config.dial_interface_index] + self.device_config.dial_interface_candidates
            if isinstance(i, int) and i >= 0
        })
        extra_candidates = [i for i in all_candidates if i not in self.device_config.listen_interface_indexes]

        if not extra_candidates:
            self._active_extra_dial_interfaces = []
            return

        cached = self.device_settings.get_dial_interface()
        if cached is not None:
            # Use only the confirmed interface; skip scanning the others
            self._active_extra_dial_interfaces = [cached] if cached not in self.device_config.listen_interface_indexes else []
            self.logger.info(f"Dial interface loaded from cache: {cached}")
        else:
            # No cache yet — scan all candidates until the dial is turned
            self._active_extra_dial_interfaces = extra_candidates
            self.logger.info(f"Dial interface unknown, scanning candidates: {extra_candidates}")

    def reload_device_configurations(self) -> None:
        self.device_configurations = load_device_configurations()
        self.configure_virtual_sinks()

    def reset_filter_chain_safe_mode(self) -> bool:
        """User-initiated: clear filter-chain safe mode and bring EQ back (#88).

        Restores the EQ configs safe mode disabled, clears the latch and
        restarts the filter-chain. If the graph still genuinely crashes it
        re-arms safe mode. Returns True on success."""
        try:
            from arctis_sound_manager.sonar_to_pipewire import clear_safe_mode_and_restore
            clear_safe_mode_and_restore()
            return True
        except Exception as exc:
            self.logger.warning("reset_filter_chain_safe_mode failed: %r", exc)
            return False

    def _resolve_sink_name(self, wanted: str, source: bool = False) -> str | None:
        """Turn a saved device id into the ``node.name`` the graph uses.

        Settings store whichever id the picker offered — a ``node.nick`` from
        the Channels tab, a ``node.name`` elsewhere — so both are matched, the
        same rule the rest of the app follows.
        """
        if not wanted:
            return None
        try:
            import pulsectl
            with pulsectl.Pulse("asm-generic-resolve") as pulse:
                # The microphone is a source: it was looked up among the
                # sinks, never found, and generic mode always ran with "no
                # microphone configured" whatever had been chosen.
                nodes = pulse.source_list() if source else pulse.sink_list()
                for node in nodes:
                    if wanted in (node.name, node.proplist.get("node.nick", "")):
                        # What the GUI shows for the no-headset mode.
                        self._node_descriptions = getattr(self, "_node_descriptions", {})
                        self._node_descriptions[node.name] = (
                            node.proplist.get("node.description") or node.description or node.name)
                        return node.name
                if not source:
                    # Saved under another profile of the same card.
                    from arctis_sound_manager.pw_utils import (
                        resolve_device_name, sink_candidates)
                    return resolve_device_name(wanted, sink_candidates(nodes))
        except Exception as exc:
            self.logger.debug("could not resolve generic output %r: %r", wanted, exc)
        return None

    def generic_devices(self) -> dict[str, str] | None:
        """The no-headset mode's devices by name, while that mode is active."""
        config = self.device_config
        if config is None or not getattr(config, "generic", False):
            return None
        from arctis_sound_manager import device_state
        names = getattr(self, "_node_descriptions", {})
        out, mic = device_state.get_physical_out_game(), device_state.get_physical_in()
        return {"output": names.get(out, out or ""), "input": names.get(mic, mic or "")}

    def _setup_generic_device(self) -> bool:
        """Build the channels on a device ASM does not talk to (#189).

        Everything below the HID layer is unchanged: the loopbacks, the Sonar
        EQ chains, HeSuVi and the router only ever need sink names. What is
        skipped is the conversation with the headset — init_device() and the
        OLED — because there is no headset to hold it with.

        Returns True when generic mode handled this pass, so the caller stops
        treating "no Arctis found" as an error.
        """
        # Read through a missing attribute, not just a missing value: this runs
        # on the "no device found" path, which is reached before general_settings
        # exists in some start-up orders — and by every test that builds a bare
        # engine. Anything raising here would turn "no headset attached", an
        # ordinary state, into a crash.
        settings = getattr(self, "general_settings", None)
        if not getattr(settings, "generic_device_mode", False):
            return False

        device_config = next(
            (c for c in self.device_configurations if getattr(c, "generic", False)), None)
        if device_config is None:
            self.logger.error(
                "generic_device_mode is on but no profile declaring 'generic: true' "
                "was loaded — devices/generic.yaml is missing or was skipped as "
                "invalid; see the 'Skipping invalid device YAML' warnings above")
            return False

        wanted = getattr(settings, "generic_output_device", None)
        sink = self._resolve_sink_name(wanted or "")
        if sink is None:
            # Not an error worth repeating on every rescan: a Bluetooth headset
            # in its case is the ordinary case, and it comes back on its own.
            if not self._logged_no_device:
                self.logger.warning(
                    "Generic mode: output device %r is not in the graph — "
                    "waiting for it. Pick another in Settings if it is gone for good.",
                    wanted or "(unset)")
                self._logged_no_device = True
            return True

        self._logged_no_device = False

        if self.device_config is not None and self.device_config != device_config:
            self.teardown()

        self.device_config = device_config
        self.usb_device = None          # nothing to claim, detach or write to
        self.device_status = None
        self.device_settings = None     # nor any headset settings to hold

        source = self._resolve_sink_name(
            getattr(settings, "generic_input_device", None) or "", source=True)

        # Game and Chat share one sink here. A real Arctis exposes two PCMs and
        # ASM separates them; a generic headset has one output, so both channels
        # land on it. They stay independent where it matters — own volume, own
        # EQ, own place in the mixer and in ChatMix — they simply end up in the
        # same jack.
        device_state.set_current_device(
            physical_out_game=sink,
            physical_out_chat=sink,
            physical_in=source or "",
            spatial_engine=device_config.spatial_engine,
            device_name=device_config.name,
            channel_label=device_config.channel_label,
        )
        self.logger.info(
            "Generic mode: channels on %s%s", sink,
            f", microphone from {source}" if source else ", no microphone configured")

        try:
            from arctis_sound_manager.sonar_to_pipewire import check_and_fix_stale_configs
            fixed, needs_pw_restart = check_and_fix_stale_configs()
            if fixed:
                from arctis_sound_manager import service_control as sc
                if needs_pw_restart:
                    sc.restart("pipewire", "wireplumber", "pipewire-pulse", timeout=20)
                sc.restart("filter-chain", timeout=20)
        except Exception as exc:
            self.logger.warning("generic mode: config repair failed: %r", exc)

        self.setup_loopbacks()
        if source:
            self._claim_default_source()

        self.redirect_to_media_sink()
        self._device_ready = True
        return True

    _SINK_ID_SETTINGS = ('external_output_device', 'redirect_audio_on_disconnect_device',
                         'generic_output_device')

    def _migrate_unstable_output_ids(self) -> None:
        """Pin saved outputs stored as an unstable nick to their node.name.

        Once per daemon run (see pw_utils.migrate_unstable_sink_ids): a value
        saved as "USB Audio #2" before nicks shared by one card's outputs
        stopped being used as ids. Read-modify-write, as the GUI writes the
        same file. Tried again at the next call while a saved nick has no sink
        in the graph: at login an HDMI output appears after the daemon.
        """
        if getattr(self, '_sink_ids_migrated', False):
            return
        self._sink_ids_migrated = True
        settings = getattr(self, 'general_settings', None)
        if settings is None:
            return
        values = {k: getattr(settings, k, None) for k in self._SINK_ID_SETTINGS}
        values = {k: v for k, v in values.items() if isinstance(v, str) and v}
        if not values:
            return
        try:
            import pulsectl
            from arctis_sound_manager.pw_utils import migrate_unstable_sink_ids
            with pulsectl.Pulse('asm-sink-id-migration') as pulse:
                sinks = pulse.sink_list()
            from arctis_sound_manager.sonar_to_pipewire import (
                remembered_output_target, _sync_output_setting_snapshot)
            built_for, built_target = remembered_output_target()
            remembered = {built_for: built_target}
            node = getattr(settings, 'redirect_audio_on_disconnect_node', None)
            node_for = getattr(settings, 'redirect_audio_on_disconnect_node_for', None)
            if isinstance(node, str) and isinstance(node_for, str):
                remembered.setdefault(node_for, node)
            changes = migrate_unstable_sink_ids(values, sinks, remembered)
            known = {n for s in sinks for n in (s.name, s.proplist.get('node.nick', ''))}
            self._sink_ids_migrated = all(
                k in changes or v in known or v.startswith(('alsa_output.', 'bluez_output.'))
                for k, v in values.items())
            if changes:
                on_disk = GeneralSettings.read_from_file()
                for key, node_name in changes.items():
                    self.logger.info("Saved output %s=%r pinned to %s (unstable nick)",
                                     key, values[key], node_name)
                    setattr(settings, key, node_name)
                    setattr(on_disk, key, node_name)
                on_disk.write_to_file()
                # Same output under a better name: the conf on disk is still
                # right, so do not have it rebuilt (and the chain restarted).
                if (changes.get('external_output_device') == built_target
                        and values.get('external_output_device') == built_for):
                    _sync_output_setting_snapshot()
            # While its sink is here, note the node.name the disconnect device
            # resolves to: its nick may not match it tomorrow (an HDMI nick
            # follows the TV being on when the node was created).
            self.remember_disconnect_node(sinks)
        except Exception as exc:  # noqa: BLE001 — the old value still resolves as before
            self.logger.debug("output id migration skipped: %r", exc)

    def configure_virtual_sinks(self, only_if_not_ready: bool = False) -> None:
        self._migrate_unstable_output_ids()
        self._detect_lock.acquire()
        if only_if_not_ready and self._device_ready:
            # A retry that lost the race to a detection which acquired the
            # device while this one waited for the lock: nothing left to do,
            # and going on would release the handle it just claimed (#479).
            self._detect_lock.release()
            return
        self._device_configured_event.clear()
        deferred = False
        try:
            usb_device: Device | Any | None = None
            device_config: DeviceConfiguration | None = None
            used_preferred_device = False

            # preferred_device (issue #199): try the unit the user picked in
            # Settings before falling back to the plain first-match scan. The
            # settings object may be absent (bare test stubs) or its attribute
            # may not be a real string (a MagicMock stub without the field
            # set), so the isinstance check also doubles as "no opinion".
            preferred_id = getattr(getattr(self, 'general_settings', None), 'preferred_device', None)
            if isinstance(preferred_id, str) and preferred_id:
                device_config, usb_device = self._find_preferred_device(preferred_id)
                if usb_device is not None:
                    used_preferred_device = True
                else:
                    self.logger.info(
                        "Preferred device %r is not currently connected — "
                        "falling back to the default detection order.",
                        preferred_id,
                    )

            if usb_device is None:
                for attempt in range(2):
                    for device_config in self.device_configurations:
                        usb_device = self._find_hid_device(device_config.vendor_id, device_config.product_ids)
                        if usb_device is not None:
                            break
                    if usb_device is not None or attempt or not self._libusb_list_is_stale():
                        break

            if not device_config or not usb_device:
                # No Arctis — but the audio half of ASM does not need one. The
                # channels, the Sonar EQ, HeSuVi, the router and Clips only ever
                # manipulate PipeWire sink names; it is the HID conversation
                # (battery, ANC, sidetone, ChatMix, OLED) that needs the device.
                # Generic mode does without it, on a sink the user names (#189).
                if self._setup_generic_device():
                    return
                # Log only on the first miss to avoid spamming every re-scan cycle.
                if not self._logged_no_device:
                    self.logger.warning("No supported device connected, skipping virtual sink setup")
                    self._logged_no_device = True
                return

            # Device found — reset the log-throttle flag so a future disconnect logs again.
            self._logged_no_device = False

            if self.device_config is not None and self.device_config != device_config:
                # Different device — full teardown of the previous one.
                self.teardown()
            elif self.usb_device is not None:
                # Same device re-enumerated (the Nova Pro Wireless does this on boot,
                # wake and replug). Release the stale libusb handle before claiming a
                # fresh one — otherwise the old handle keeps the interface claimed and
                # every later transfer fails with EBUSY (Resource busy), killing the
                # OLED display and all device commands.
                self._release_usb_handle()

            with self._device_lock:
                self.usb_device = cast(TypedDevice, usb_device)
                self.device_config = device_config
                self.device_status = self.new_device_status()
                self.device_settings = DeviceSettings(self.usb_device.idVendor, self.usb_device.idProduct)
                # Before anything is claimed or written: the profile's
                # interface number is the one value SteelSeries' specs never
                # carry, so ask the hardware which interface is the vendor one
                # rather than trusting a number typed by hand (#213).
                self._command_iface_override = None
                self.resolve_command_interface()

            # Apply (or clean up) per-device WirePlumber quirks now that the config
            # is resolved — e.g. the ALSA headroom fix for the Nova Pro Wireless USB
            # SYNC endpoint crackle (issue #105). No-op if the device YAML doesn't
            # declare alsa_headroom, or if the fragment on disk is already correct.
            try:
                from arctis_sound_manager.pw_quirks import apply_alsa_headroom_quirk
                apply_alsa_headroom_quirk(self.device_config)
            except Exception as e:
                self.logger.warning(f"Failed to apply WirePlumber ALSA headroom quirk: {e!r}")

            # No-suspend quirk (#223/#230 class): stop the physical ALSA sink
            # shared by every channel from suspending on its own, so one
            # channel's idle timeout cannot glitch/silence another channel
            # that never went idle. See pw_quirks.apply_no_suspend_quirk.
            try:
                from arctis_sound_manager.pw_quirks import apply_no_suspend_quirk
                apply_no_suspend_quirk()
            except Exception as e:
                self.logger.warning(f"Failed to apply WirePlumber no-suspend quirk: {e!r}")

            # Load defaults
            for _, section in self.device_config.settings.items():
                for setting in section:
                    setattr(self.device_settings, setting.name, setting.default_value)
            # Load user settings
            self.device_settings.read_from_file()

            # Setup settings observer
            self.device_settings.settings.add_observer(self.on_setting_changed)

            # Compute which extra (non-status) interfaces to listen on for the dial
            self._update_active_dial_interfaces()

            if self.usb_device is not None:
                # Says *why* this unit was picked (issue #199) at a level any
                # bug report will show — the whole complaint was that this
                # choice used to be invisible.
                selection_reason = (
                    "matches the preferred_device setting" if used_preferred_device
                    else "default detection order (first match)"
                )
                self.logger.info(
                    f"Found device {self.usb_device.idProduct:04x}:{self.usb_device.idVendor:04x} "
                    f"({self.device_config.name}) — {selection_reason}"
                )
                if not self.kernel_detach(self.usb_device, self.device_config):
                    # USB permission error — message already logged with remediation
                    # steps. Bail out so the daemon stays alive instead of crashing,
                    # but give udev a chance to catch up first: at boot the device is
                    # routinely enumerated before its access rights land.
                    self._schedule_usb_permission_retry()
                    return
                # Acquired: stand the whole retry machinery down, including a
                # slow watch that may have been running for hours.
                self._usb_permission_attempt = 0
                self._usb_permission_watching = False

            # Discover ALSA nodes for this device and update shared device state
            physical_out_game, physical_out_chat, physical_in = self._discover_physical_nodes(
                device_config.vendor_id,
                self.usb_device.idProduct if self.usb_device else None,
            )

            if physical_out_game is None and physical_out_chat is None:
                self.logger.error(
                    "No physical ALSA sink found for %s (0x%04x:0x%04x) after retries. "
                    "Virtual sinks will NOT be configured — audio routing skipped. "
                    "Check that PipeWire exposes the device: "
                    "`pactl list sinks short | grep -i arctis`. "
                    "If missing, replug the dongle and restart asm-daemon.",
                    device_config.name,
                    device_config.vendor_id,
                    self.usb_device.idProduct if self.usb_device else 0,
                )
                return

            fallback = physical_out_game or physical_out_chat or ""
            # The input deliberately does NOT share the output's fallback.
            # A headset with no capture node of its own — a Nova 7 sitting on
            # an iec958-stereo profile, a wireless dongle whose mic has not
            # enumerated yet — used to have its *sink* name stored as the mic,
            # and ensure_micro_capture_link then wired that sink's monitor into
            # effect_input.sonar-micro-eq. Everything the user could hear was
            # transmitted as their microphone: a browser tab went out over
            # Discord as if they were speaking it. Empty is the honest answer;
            # the watchdog links the mic once a real source appears.
            device_state.set_current_device(
                physical_out_game=physical_out_game or fallback,
                physical_out_chat=physical_out_chat or fallback,
                physical_in=physical_in or "",
                spatial_engine=device_config.spatial_engine,
                device_name=device_config.name,
                channel_label=device_config.channel_label,
            )

            self._run_settings_sanity(device_config, physical_out_game, physical_out_chat)

            # Repair stale PipeWire configs at daemon startup (issue #23).
            #
            # Without this call, the static `10-arctis-virtual-sinks.conf` shipped
            # by `asm-setup` lacks a `node.target` for the Game/Chat sinks, so
            # WirePlumber connects them straight to the physical output and audio
            # bypasses the Sonar EQ + HeSuVi surround chain entirely. The check
            # was previously only run when the user opened the Sonar page in the
            # GUI — users running headless (or never opening that page) saw the
            # bug forever.
            #
            # As of the dynamic-loopbacks migration: check_and_fix_stale_configs
            # now removes the legacy 10-arctis-virtual-sinks.conf and signals a
            # one-shot PipeWire restart.  After the restart the daemon creates the
            # loopbacks dynamically via setup_loopbacks() below.
            # Correctif 1 (issue #88): detect a pre-existing filter-chain crash-loop
            # BEFORE touching configs.  If the service was already crash-looping at
            # session start (e.g. a missing LADSPA .so causes a SEGV), entering
            # safe mode here prevents check_and_fix_stale_configs from regenerating
            # the crashing configs and re-arming the crash.  Safe mode writes a
            # disk marker (Correctif 2) so the flag survives daemon restarts.
            # Correctif 3 (issue #88): if safe mode is still armed from a prior
            # crash-loop but the ASM/PipeWire version has changed since (i.e. the
            # crash may now be fixed), auto-clear the latch and restore the EQ
            # configs so the normal path below re-tests them. If it still
            # crashes, ensure_filter_chain_healthy() / the watchdog re-arm.
            try:
                from arctis_sound_manager.sonar_to_pipewire import maybe_recover_from_safe_mode
                maybe_recover_from_safe_mode()
            except Exception as exc:
                self.logger.warning("maybe_recover_from_safe_mode failed: %r", exc)

            try:
                from arctis_sound_manager.sonar_to_pipewire import ensure_filter_chain_healthy
                ensure_filter_chain_healthy()
            except Exception as exc:
                self.logger.warning("ensure_filter_chain_healthy failed: %r", exc)

            try:
                from arctis_sound_manager.sonar_to_pipewire import check_and_fix_stale_configs
                fixed, needs_pw_restart = check_and_fix_stale_configs()
                if fixed:
                    from arctis_sound_manager import service_control as sc
                    if needs_pw_restart:
                        self.logger.info("Stale PipeWire configs migrated — restarting PipeWire")
                        sc.restart("pipewire", "wireplumber", "pipewire-pulse", timeout=20)
                        sc.restart("filter-chain", timeout=20)
                    else:
                        self.logger.info("Stale Sonar configs fixed — restarting filter-chain")
                        sc.restart("filter-chain", timeout=15)
            except Exception as exc:
                # Never let a config-repair failure block device init.
                self.logger.warning(f"check_and_fix_stale_configs failed: {exc!r}")

            # Create dynamic loopbacks (Arctis_Game / Arctis_Chat / Arctis_Media).
            # device_state is already populated above, so make_specs can resolve
            # targets.  The EQ nodes (effect_input.sonar-*-eq) are created by
            # filter-chain; node.target by name binds when the node appears, so
            # the ordering here is tolerant of filter-chain not being up yet.
            self.setup_loopbacks()
            self._claim_default_source()

            # SteelSeries' own GG engine waits this long after the USB
            # transmitter (base station/dongle) enumerates before sending it
            # any command at all — its `init-sleep-length`, up to 5s for the
            # Nova Pro Omni/Elite/Wireless family, because the firmware is
            # still booting. configure_virtual_sinks() runs on the pyudev
            # observer thread (register_on_connect), which must not block —
            # it is the single path for every USB hotplug event, not just
            # this device's — so the wait is served by a timer instead of a
            # plain time.sleep() here. _finish_configure_virtual_sinks() owns
            # releasing _detect_lock and setting _device_configured_event
            # once it runs; this method must not touch either on this path.
            init_sleep = (device_config.init_sleep_length_ms or 0) / 1000
            if init_sleep:
                self.logger.info(
                    "configure_virtual_sinks: waiting %.1fs for the transmitter "
                    "to finish booting before init_device (init_sleep_length_ms)",
                    init_sleep,
                )
                timer = threading.Timer(
                    init_sleep, self._finish_configure_virtual_sinks, args=(device_config,))
                timer.daemon = True
                self._pending_init_timer = timer
                deferred = True
                timer.start()
                return

            self._finish_configure_virtual_sinks_body(device_config)
        finally:
            if not deferred:
                self._device_configured_event.set()
                self._detect_lock.release()

    def _finish_configure_virtual_sinks(self, device_config: DeviceConfiguration) -> None:
        """Timer callback for the init_sleep_length_ms deferral above.

        The synchronous half of configure_virtual_sinks() handed off
        _detect_lock without releasing it — owning that release (and marking
        _device_configured_event) is this callback's job now.
        """
        try:
            self._finish_configure_virtual_sinks_body(device_config)
        finally:
            self._device_configured_event.set()
            self._detect_lock.release()

    def _finish_configure_virtual_sinks_body(self, device_config: DeviceConfiguration) -> None:
        """Everything configure_virtual_sinks() does once it is safe to talk
        to the device: send device_init, bring up the OLED, mark it ready.

        Never fatal: init_device() retries USB errors per command and
        carries on, but anything else it raises — a profile whose
        device_init references a setting that is not there, a readback that
        throws, a hardware-EQ reconcile failing — used to escape here,
        before _device_ready is set at the end of this method. The daemon
        then had a working audio path and a responsive headset while every
        GUI surface said "No device detected", because the status sentinel
        is gated on _device_ready (#202: GameBuds X, whose profile documents
        its protocol as assumed rather than captured). A partly configured
        headset is still a present headset, and saying otherwise sends the
        user hunting for a connection problem they do not have.
        """
        try:
            self.init_device()
        except Exception as exc:
            self.logger.error(
                "init_device failed for %s: %r — continuing with a "
                "partially configured device rather than reporting it "
                "absent. Some controls may not have been applied.",
                device_config.name, exc,
            )

        if self.oled_manager is not None:
            self.oled_manager.stop()
            self.oled_manager = None
        has_oled = (
            device_config.status is not None
            and 'gamedac' in device_config.status.representation
            and device_config.oled is not None
            and device_config.oled.verified
        )
        if has_oled:
            # The OLED is decoration: never let it take the daemon down with
            # it.  A missing font, an unexpected Pillow version (#154) or a
            # refused USB interface used to abort startup entirely, leaving
            # the user with no audio routing at all.
            try:
                self.oled_manager = OledManager(self)
                self.oled_manager.start()
            except Exception as exc:
                self.logger.error("OLED display disabled, initialisation failed: %r", exc)
                self.oled_manager = None

        self.redirect_to_media_sink()
        # Reached only when the full pipeline was configured without an early
        # return; mark the device as ready so loop() stops re-scanning.
        self._device_ready = True

    def _discover_physical_nodes(
        self,
        vendor_id: int,
        product_id: int | None,
        attempts: int = 8,
        delay: float = 0.5,
    ) -> tuple[str | None, str | None, str | None]:
        """Resolve the physical ALSA sink/source names for the attached device.

        PipeWire can take a couple of seconds to enumerate a freshly-attached USB
        audio card, so the lookup is retried. On some PipeWire builds the ALSA
        proxy nodes don't expose `device.product.id`; in that case we fall back
        to matching on vendor_id alone (any Arctis sink).

        Devices with two ALSA PCMs (e.g. Arctis 7 Pro Audio firmware) expose
        pro-output-0 (mono, chat/sidetone) and pro-output-1 (stereo, game).
        `get_arctis_sinks_classified()` separates them; single-output devices
        return the same sink for both roles.

        Returns (game_sink_name, chat_sink_name, source_name) — any can be None.

        `attempts` is a budget for finding a **sink**, not a source: the loop
        returns on the first pass where a sink matches, and reports whatever the
        source lookup happened to yield on that same pass. When the sink is
        there immediately, which is the usual case, the microphone gets exactly
        one look and None is a perfectly ordinary answer for it. Raising
        `attempts` does not widen anything for the mic.

        That is deliberate rather than an oversight: audio routing should not
        wait on a capture node, and the mic is picked up afterwards by
        `_rediscover_physical_input_if_missing()` on the watchdog tick, which
        also covers the mic appearing minutes later (#206). Callers must treat a
        None source as "not known yet", never as "this device has no mic".
        """
        # Try all PIDs from the device config — HID and audio PIDs often differ
        # (e.g. Arctis Pro Wireless: HID=0x1290, audio=0x1294).
        all_pids: list[int] | None = (
            [*self.device_config.product_ids,
             *getattr(self.device_config, 'audio_product_ids', [])]
            if self.device_config else None
        )
        for attempt in range(attempts):
            game_sink, chat_sink = self.pa_audio_manager.get_arctis_sinks_classified(
                vendor_id=vendor_id, product_id=all_pids or product_id,
            )
            source = self.pa_audio_manager.get_physical_source(
                vendor_id=vendor_id, product_id=all_pids or product_id,
            )
            if game_sink or chat_sink:
                return (
                    game_sink.name if game_sink else None,
                    chat_sink.name if chat_sink else None,
                    source.name if source else None,
                )
            if attempt < attempts - 1:
                time.sleep(delay)

        # Vendor-only fallback: some PipeWire builds don't populate device.product.id
        # on ALSA proxy nodes. Matching any SteelSeries sink is better than a
        # hardcoded wrong default.
        game_sink, chat_sink = self.pa_audio_manager.get_arctis_sinks_classified(
            vendor_id=vendor_id, product_id=None,
        )
        if game_sink or chat_sink:
            self.logger.warning(
                "No sink matched PID 0x%04x exactly — falling back to "
                "vendor-only match: game=%s chat=%s",
                product_id or 0,
                game_sink.name if game_sink else None,
                chat_sink.name if chat_sink else None,
            )
            source = self.pa_audio_manager.get_physical_source(
                vendor_id=vendor_id, product_id=None,
            )
            return (
                game_sink.name if game_sink else None,
                chat_sink.name if chat_sink else None,
                source.name if source else None,
            )

        return None, None, None

    def init_device(self):
        self.logger.info("Initializing device...")
        # Ask the headset what it currently has, before pushing anything. The
        # replies land on the listen loop and only fill in settings the user
        # never chose here — see _absorb_settings_readback().
        device_wins = getattr(self.device_config, 'settings_readback_wins', False) is True
        wait = _READBACK_WINS_WAIT_S if device_wins else _READBACK_WAIT_S
        keep_device_values: set[str] = set()
        self._readback_wins_window = True
        try:
            replies = self._request_settings_readback()
            # device_init resolves `settings.*` when it sends them, so give the
            # replies a moment to land first; past that, defaults go out as
            # they always did.
            if replies is not None and not replies.wait(wait):
                # INFO, not debug: a bug report must show which values were
                # pushed without the device's answer (#376).
                readbacks = self.device_config.settings_readback
                pending = sorted(i for i in self._readback_pending if i < len(readbacks))
                unanswered = [bytes(readbacks[i].request).hex(' ') for i in pending]
                if device_wins:
                    # A base station keeps its settings and has its own menu:
                    # pushing the saved values here would undo whatever was
                    # set there, with the reply only a second away. Leave
                    # them, and let the reply win when it lands.
                    self._readback_late_wins = set(pending)
                    keep_device_values = {
                        name for i in pending for name in readbacks[i].mapping}
                    self.logger.info("Settings readback: no reply to %s within %.1fs; "
                                     "device_init leaves %s to the base station",
                                     ', '.join(unanswered) or 'a query', wait,
                                     ', '.join(sorted(keep_device_values)))
                else:
                    self.logger.info("Settings readback: no reply to %s within %.1fs; "
                                     "device_init sends the saved values",
                                     ', '.join(unanswered) or 'a query', wait)
        finally:
            self._readback_wins_window = False
        failed, attempted = self._send_device_init_sequence(
            context="init_device", keep_device_values=keep_device_values)

        # Not _apply_stored_eq() directly: in Sonar mode the stored curve must
        # not be reinstated at all, or the headset would colour the sound
        # underneath the software EQ on every start.
        self._applied_eq_mode = None
        self.reconcile_hardware_eq_mode()

        # One or two stray opcode failures happen for legitimate reasons (a
        # declared interface absent on this unit, #100) and are not worth
        # disrupting the connection over. A majority of the sequence timing
        # out is a different animal: every write to this device is failing,
        # not just one it dislikes — a wedged handle/port that a plain reopen
        # never clears (#272: reinstall, purge, replay udev rules, restart
        # the daemon, still every command times out). That is exactly what
        # resume_from_sleep's USB reset (#238) already recovers from, so
        # reuse it here instead of leaving the device dead until a sleep/wake
        # cycle or a physical replug happens to fix it.
        if attempted and failed / attempted > 0.5:
            self.logger.error(
                "init_device: %d/%d commands failed — device looks wedged, "
                "escalating to a USB reset", failed, attempted)
            self._schedule_wedged_device_reset("init_device transport failures")
        else:
            self._wedged_reset_spent = False

    def _on_listen_overflow(self, interface_id: int, err: Exception) -> None:
        """An interrupt read failed with EOVERFLOW (errno 75).

        The device answered with more bytes than its endpoint's
        wMaxPacketSize, so the frame is lost. An Arctis 7 dongle got stuck
        doing this on every read, twice a second for hours — the headset went
        silent until ASM was quit and the interface handed back (#317). It
        used to fall through to the generic branch: one warning per read
        (14 000 lines in two hours) and nothing else. A short streak is
        logged and waited out; a persistent one gets the USB reset a wedged
        device already gets, once: if the overflow is back right after it,
        resetting again would only cut the audio over and over.
        """
        count = self._overflow_counts.get(interface_id, 0) + 1
        self._overflow_counts[interface_id] = count
        if count == 1 or count % 100 == 0:
            self.logger.warning(
                'USB overflow on interface %d (errno 75 ×%d): the device sends '
                'frames larger than its endpoint allows: %s', interface_id, count, err)
        if count == _OVERFLOW_BACKOFF_STREAK:
            self.logger.warning(
                'Interface %d still overflows after %d reads: reading and polling it '
                'every %.0f s only, until a read succeeds. Replugging the dongle '
                'clears it.', interface_id, count, _OVERFLOW_BACKOFF_S)
        if count == _OVERFLOW_RESET_STREAK and not self._overflow_reset_spent:
            self._overflow_reset_spent = True
            self._schedule_wedged_device_reset(
                f"listen overflow on interface {interface_id}")

    def _schedule_wedged_device_reset(self, reason: str) -> None:
        """Fire-and-forget a USB reset from sync code.

        init_device() runs on the pyudev observer thread (or its
        init_sleep_length_ms timer); _escalate_to_usb_reset() is async — same
        run_coroutine_threadsafe handoff _schedule_settings_replay() already
        uses for _probe_status_once(). Shares _last_usb_reset_monotonic with
        resume_from_sleep()'s escalation so the two triggers cannot fire
        resets back-to-back on top of each other.
        """
        loop = self._main_event_loop
        if loop is None or not loop.is_running():
            return
        if self._wedged_reset_spent:
            self.logger.warning(
                "%s: a USB reset already failed to clear this — not "
                "resetting again; replug the device or power-cycle it", reason)
            return
        now = time.monotonic()
        since_last = now - self._last_usb_reset_monotonic
        if since_last < _USB_RESET_MIN_INTERVAL_S:
            self.logger.info(
                "%s: skipping reset (last one %.0fs ago, minimum %.0fs)",
                reason, since_last, _USB_RESET_MIN_INTERVAL_S)
            return
        # Another program holding the device answers EBUSY to everything,
        # which looks wedged but is not: a reset cannot take its claim away,
        # and resetting under it is what crashed the daemon in #374. Name it.
        holders = usbfs_holders(getattr(self.usb_device, 'bus', None),
                                getattr(self.usb_device, 'address', None))
        if holders:
            self.logger.warning(
                "%s: not resetting — another program has the headset open: %s. "
                "Close it (it is competing with ASM for the device), then replug "
                "the headset or restart ASM.", reason,
                ", ".join(f"{name} (pid {pid})" for pid, name in holders))
            return
        self._wedged_reset_spent = True
        self._last_usb_reset_monotonic = now
        asyncio.run_coroutine_threadsafe(self._escalate_to_usb_reset(reason), loop)
    
    def is_device_online(self) -> bool:
        # Generic mode has no device to be online or offline (#189). "Online"
        # is the honest answer: the channels point at a sink that is in the
        # graph — _setup_generic_device refuses to build them otherwise — so
        # the routing that keys off this (adopting the default on connect,
        # handing it back on disconnect) behaves as it does with a headset on.
        if (getattr(getattr(self, "general_settings", None), "generic_device_mode", False)
                and self.usb_device is None):
            return bool(device_state.get_physical_out_game())
        if self.device_status is None or self.device_config is None:
            return False

        if (online_status_config := self.device_config.online_status) is None:
            return True

        parsed = parsed_status(self.device_status, self.device_config)
        actual = parsed.get(online_status_config.status_variable)
        expected = online_status_config.online_value

        # The `on_off` parser returns 'on'/'off' but 8 device YAMLs declare
        # online_value: 'online'. Without this aliasing Nova 5, Nova 7,
        # Arctis 7+, Arctis 9 and Arctis 1 Wireless always report offline.
        _ON = {'on', 'online'}
        _OFF = {'off', 'offline'}
        if isinstance(actual, str) and isinstance(expected, str):
            al, el = actual.lower(), expected.lower()
            if el in _ON:
                return al in _ON
            if el in _OFF:
                return al in _OFF

        return actual == expected
    
    def on_device_status_changed(self, key: str, value: int):
        if self.device_config and self.device_config.online_status and key == self.device_config.online_status.status_variable:
            if self.is_device_online():
                self._cancel_offline_redirect()
                self._offline_redirect_at_start = False
                # Relink the last hop first if the idle cut had released it
                # (#445): redirecting the default and moving streams onto
                # channels whose output was cut is what hung PipeWire.
                self._wake_from_idle_cut()
                self.redirect_to_media_sink()
                # The headset just came up on its firmware defaults — give it
                # back what the user chose (#221).
                self._schedule_settings_replay()
            else:
                self._schedule_offline_redirect()

        if key == 'eq_band_value' and self.device_status is not None:
            band_index = self.device_status.get('eq_band_index')
            if band_index is not None:
                self._update_eq_band_file(band_index - 1, value)  # device uses 1-based index

        self._auto_switch_mic(key)

        if self.oled_manager is not None:
            self.oled_manager.on_status_changed(key, value)

    def _auto_switch_mic(self, key: str) -> None:
        """Flip the Sonar Micro EQ input between the headset mic and a configured
        alternate mic when the armed trigger fires (community request).

        Works on every headset: the manual selector (``micro_input_source``)
        always applies, and the automatic triggers act only on status keys the
        device actually sends, so a headset that never reports mute (or that is
        always-on and never "disconnects") simply doesn't auto-switch — it never
        errors. Apps stay on ``effect_output.sonar-micro-eq`` throughout, so the
        change is inaudible to a call in progress.
        """
        gs = getattr(self, 'general_settings', None)
        if gs is None:
            return
        mode = _MIC_AUTOSWITCH_MODES.get(int(getattr(gs, 'micro_autoswitch', 0) or 0), 'off')
        alt = getattr(gs, 'micro_alt_source', '') or ''
        if mode == 'off' or not alt:
            return

        online_var = None
        if self.device_config and self.device_config.online_status:
            online_var = self.device_config.online_status.status_variable

        mic_muted = False
        if self.device_status is not None:
            parsed = parsed_status({'mic_status': self.device_status.get('mic_status')},
                                   self.device_config)
            mic_muted = parsed.get('mic_status') == 'muted'

        target = resolve_mic_autoswitch_target(
            mode, key, online_var, self.is_device_online(), mic_muted, alt)
        if target is None:
            return

        current = getattr(gs, 'micro_input_source', '__auto__') or '__auto__'
        if current == target:
            return  # already there — natural debounce, no relink churn

        gs.micro_input_source = target
        try:
            gs.write_to_file()
        except Exception as exc:  # noqa: BLE001 — never let a settings write break status handling
            self.logger.warning("Auto mic-switch: could not persist source: %s", exc)
            return
        self.logger.info(
            "Auto mic-switch (%s): Sonar Micro EQ input → %s",
            mode, "alternate mic" if target != '__auto__' else "headset mic")
        try:
            from arctis_sound_manager.sonar_to_pipewire import ensure_micro_capture_link
            ensure_micro_capture_link()
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("Auto mic-switch: relink failed: %s", exc)

    def _setting_accepts(self, name: str, value) -> bool:
        """Whether the profile's declaration of *name* allows *value*.

        A name the profile doesn't declare as a setting accepts anything.
        """
        if self.device_config is None:
            return True
        for section in self.device_config.settings.values():
            for setting in section:
                if setting.name == name:
                    accepts = getattr(setting, 'accepts', None)
                    return accepts(value) if callable(accepts) else True
        return True

    def _setting_default(self, name: str) -> int:
        """Profile-declared default for a setting, or 0 if none is an int.

        Used as the fallback when a saved setting value is missing, so device
        init never pushes a stray 0 that would mute/min-cap a control.
        """
        if self.device_config is not None:
            for section in self.device_config.settings.values():
                for setting in section:
                    if setting.name == name and isinstance(setting.default_value, int):
                        return setting.default_value
        return 0

    def translate_init_bytes(self, data: list[int|str]) -> list[int]:
        result: list[int] = []

        for byte in data:
            if isinstance(byte, int):
                result.append(byte)
            elif isinstance(byte, str):
                uri = byte.split('.')
                if uri[0] == 'settings':
                    # Fall back to the profile default (not 0) when the saved
                    # value is missing. A stray 0 here gets pushed to the device
                    # and min-caps the control — e.g. mic_volume dropping to 1/10
                    # after a reconnect/update instead of the user's saved level.
                    resolved = self.device_settings.get(uri[1], self._setting_default(uri[1]))
                    # Optional derived form, e.g. 'settings.mic_side_tone.enabled':
                    # apply the same value.* transforms _resolve_update_sequence
                    # uses, so init can split a setting into a state byte + a
                    # level byte rather than hardcoding the state on (#161 — the
                    # Nova Pro Omni sidetone could never be turned off because
                    # the init always forced its state byte to 1).
                    if len(uri) > 2:
                        token = f'value.{uri[2]}'
                        if token not in _DERIVED_TOKENS:
                            raise Exception(f'Unknown derived token in init byte: {byte}')
                        resolved = _DERIVED_TOKENS[token](resolved)
                    result.append(resolved)
                elif byte == 'status.request':
                    if self.device_config is None:
                        raise Exception(f'Device configuration is not available, skipping {byte}')
                    if self.device_config.status is None:
                        self.logger.warning(f'Device status configuration is not available, skipping {byte}')
                    else:
                        result.append(self.device_config.status.request)

        return result
    
    def _command_interface_number(self) -> int:
        """The interface commands go to — resolved from the hardware if it can be."""
        override = getattr(self, "_command_iface_override", None)
        if override is not None:
            return override
        return self.device_config.command_interface_index[0]

    # One implementation, shared with the bug report, which lists the same
    # pages per interface so a report says what this resolver saw.
    _usage_page_of_descriptor = staticmethod(usage_page_of_descriptor)

    def _hid_usage_page(
        self, interface_number: int,
        sys_root: Path = Path('/sys/bus/usb/devices'),
    ) -> int | None:
        """The HID usage page an interface declares, or None if unreadable.

        Read from sysfs, where the kernel already publishes the descriptor it
        parsed. 1.4.10 asked the device instead, over a control transfer, and
        that read fails with EBUSY while usbhid holds the interface - so it
        detached usbhid first and re-attached afterwards, on every HID
        interface of the device, on the discovery path, before anything was
        claimed. That is a lot of driver churn to answer a question the kernel
        had already answered, and re-attach failures were swallowed, which
        leaves an interface no driver drives.

        Nothing here touches the device. An unreadable descriptor returns
        None, and None means "not known" - never "not the vendor interface".
        """
        try:
            bus = self.usb_device.bus
            ports = getattr(self.usb_device, 'port_numbers', None)
        except Exception:  # noqa: BLE001
            return None
        device_dir = sysfs_device_dir(bus, ports, sys_root)
        if device_dir is None:
            return None
        try:
            iface_dir = find_interface_sysfs_dir(
                sys_root, device_dir.name, interface_number)
            if iface_dir is None:
                return None
            # The HID device sits one level under the interface, in a
            # directory named for the bus/vendor/product triple.
            return usage_page_for_interface(iface_dir)
        except OSError:
            return None

    def resolve_command_interface(self) -> None:
        """Correct a profile that names an interface which cannot be the vendor one.

        SteelSeries' specifications address an interface the way hidapi does on
        Windows — by HID usage page, in `(sync-interface 0xff00 0x0001 …)`.
        They never carry a bInterfaceNumber, which is why every profile's was
        written by hand and why some were wrong: the Arctis Pro GameDAC was
        given the Arctis 7 dongle's interface 5 on a device exposing 0, 1 and
        2 (#213).

        This moves a device only on proof that the interface it names cannot
        be the control channel - the interface is absent from the device, or
        it is present and declares a page that is not vendor-defined. A page
        that simply cannot be read is not proof of anything, and leaves the
        profile in charge.

        The published page is evidence about the specification, not about the
        interface: SteelSeries write 0xff00 for products whose hardware
        answers 0xffc0. It is used to pick between vendor interfaces, never to
        rule one out. 1.4.10 ruled them out on it and moved headsets that
        worked, which is what left an Arctis 7+ and a set of GameBuds with no
        battery and no status at all (#216, #217).
        """
        declared = self.device_config.command_interface_index[0]
        if declared < 0:
            # Not a mistaken interface number to correct — a profile with no
            # vendor command channel at all (#266), declared that way on
            # purpose. Nothing to resolve, and the "cannot be this device's
            # control channel" warning below would misreport an intentional
            # absence as an unrecognised interface.
            return
        wanted = getattr(self.device_config, "hid_usage_page", None)
        try:
            cfg = self.usb_device.get_active_configuration()
        except Exception:  # noqa: BLE001
            return

        present = {intf.bInterfaceNumber: intf for intf in cfg}
        declared_intf = present.get(declared)
        if declared_intf is not None and declared_intf.bInterfaceClass == 3:
            page = self._hid_usage_page(declared)
            if page is None or page >= 0xFF00:
                # Either it is the control channel, whatever page the
                # specification claims for it, or there is no telling. Both
                # leave the profile alone.
                return

        vendor: list[int] = []
        exact: list[int] = []
        for number, intf in present.items():
            if intf.bInterfaceClass != 3 or number == declared:
                continue
            page = self._hid_usage_page(number)
            if page is None or page < 0xFF00:
                continue
            vendor.append(number)
            if wanted is not None and page == wanted:
                exact.append(number)

        chosen = exact[0] if len(exact) == 1 else (
            vendor[0] if len(vendor) == 1 else None)
        if chosen is None:
            self.logger.warning(
                "Interface %d cannot be this device's control channel, and %d "
                "of its interfaces declare a vendor page - leaving the profile "
                "alone rather than guessing. Please report this with the "
                "device's product id.", declared, len(vendor))
            return

        self._command_iface_override = chosen
        self.logger.info(
            "Command interface resolved to %d from its HID usage page "
            "(the profile says %d, which %s)", chosen, declared,
            "this device does not have" if declared_intf is None
            else "is not a HID interface" if declared_intf.bInterfaceClass != 3
            else "is not a vendor interface")

    def _retarget_command_interface(self) -> None:
        """Move to another HID interface after the declared one answered ENOENT.

        Only interfaces whose IN endpoint carries a full-size report are
        considered: a device's small-packet interface is its volume or dial
        control, not the vendor channel commands go to, and writing there
        achieves nothing while looking like it worked.

        One move, logged loudly. Cycling would turn a wrong profile into a
        quiet loop across every interface, which is harder to diagnose than
        the failure it replaces.
        """
        if getattr(self, "_command_iface_override", None) is not None:
            return
        declared = self.device_config.command_interface_index[0]
        try:
            cfg = self.usb_device.get_active_configuration()
        except Exception:  # noqa: BLE001
            return
        candidates: list[int] = []
        for intf in cfg:
            if intf.bInterfaceClass != 3 or intf.bInterfaceNumber == declared:
                continue
            if any(ep.wMaxPacketSize >= 64 for ep in intf):
                candidates.append(intf.bInterfaceNumber)
        if not candidates:
            return
        chosen = max(candidates)
        self._command_iface_override = chosen
        self.logger.warning(
            "Interface %d does not exist on this device (errno 2) — the profile "
            "does not match the hardware. Falling back to interface %d. "
            "Please report this with the device's product id.",
            declared, chosen)
        # The claim happened at discovery, against the profile's number, and
        # this moves off it: usbhid still holds the interface just chosen, so
        # without this every command trades ENOENT for a silent EBUSY. Best
        # effort - this runs from the command path, and failing to claim is a
        # reason to log, never a reason to take the daemon down with it.
        try:
            self.kernel_detach(self.usb_device, self.device_config)
        except Exception as exc:  # noqa: BLE001
            self.logger.warning(
                "Could not claim interface %d after moving to it: %r",
                chosen, exc)

    def _get_command_interface(self, config: DeviceConfiguration) -> int:
        """Returns the USB interface number used for commands."""
        return config.command_interface_index[0]

    def get_command_endpoint_address(self):
        if self.device_config is None:
            raise Exception('Device configuration is not available')
        if self.usb_device is None:
            raise Exception('USB device is not available')

        # ctrl_output and ctrl_feature use HID SET_REPORT via ctrl_transfer (no interrupt OUT)
        if self.device_config.command_transport != CommandTransport.INTERRUPT:
            return 0

        try:
            endpoint, _ = self.guess_interface_endpoint('out', self.device_config.command_interface_index[0], self.device_config.command_interface_index[1])
        except Exception as exc:
            # The declared command interface does not exist on this hardware unit
            # (e.g. wrong interface/alt-setting in the YAML, issue #100 Nova Elite).
            # Treat identically to the "no OUT endpoint" case: fall back to
            # HID SET_REPORT over the control endpoint so the daemon keeps running.
            if not self._warned_no_out_endpoint:
                self._warned_no_out_endpoint = True
                self.logger.warning(
                    f"Command interface not found on "
                    f"{self.usb_device.idVendor:04x}:{self.usb_device.idProduct:04x} "
                    f"({exc}); falling back to HID SET_REPORT (control transfer)."
                )
            else:
                self.logger.debug(
                    "Command interface not found on %04x:%04x (SET_REPORT fallback active).",
                    self.usb_device.idVendor, self.usb_device.idProduct,
                )
            return 0
        if endpoint is None:
            # Some units (e.g. certain Arctis 7X firmwares, issue #59) expose the
            # command interface with an interrupt IN endpoint only — no OUT. The
            # correct path then is HID SET_REPORT over the control endpoint, which
            # send_command() already handles for endpoint 0 (wValue 0x0200, output).
            # Fall back instead of crashing the whole daemon.
            if not self._warned_no_out_endpoint:
                self._warned_no_out_endpoint = True
                self.logger.warning(
                    f"No interrupt OUT endpoint on command interface "
                    f"{self.device_config.command_interface_index[0]} for "
                    f"{self.usb_device.idVendor:04x}:{self.usb_device.idProduct:04x}; "
                    f"falling back to HID SET_REPORT (control transfer)."
                )
            else:
                self.logger.debug(
                    "No interrupt OUT endpoint on command interface %d for %04x:%04x (SET_REPORT fallback active).",
                    self.device_config.command_interface_index[0],
                    self.usb_device.idVendor, self.usb_device.idProduct,
                )
            return 0

        return endpoint
    
    def on_setting_changed(self, setting: str, value: int) -> None:
        if self.device_config is None:
            self.logger.warning('Attempted to change setting without a device configuration')
            return

        config = next((
            config
            for section in self.device_config.settings.keys()
            for config in self.device_config.settings[section] if config.name == setting
        ), None)

        if not config:
            self.logger.warning(f'Unknown setting: {setting}')
            return

        if not config.update_sequence and getattr(config, 'ten_band_eq', None) is None:
            # A value kept only to be sent inside another setting's frame.
            return

        if self._send_setting(config, value):
            self._schedule_save()

    # A run of changes (a slider drag) is saved once, after it settles: the
    # firmware blocks every command for 1.5 s after a save.
    _SAVE_DELAY_S = 2.0

    def _schedule_save(self) -> None:
        save = getattr(self.device_config, 'save_command', None)
        if not save:
            return
        lock = self.__dict__.setdefault('_save_lock', threading.Lock())
        with lock:
            old = getattr(self, '_save_timer', None)
            if old is not None:
                old.cancel()
            timer = threading.Timer(self._SAVE_DELAY_S, self._save_to_flash, args=(list(save),))
            timer.daemon = True
            self._save_timer = timer
            timer.start()

    def _save_to_flash(self, save: list[int]) -> None:
        if self.device_config is None or self.usb_device is None:
            return
        self.logger.info("Saving the headset's settings to its flash (%s)",
                         ' '.join(f'{b:02x}' for b in save))
        try:
            self.send_command(save, self.get_command_endpoint_address())
        except Exception as e:
            self.logger.warning('Saving the settings to flash failed: %s', e)

    def _send_setting(self, config, value: int) -> bool:
        """Write one setting the way its profile entry says: a plain command
        built from update_sequence, or a ten-band EQ preset frame."""
        if (ten_band := getattr(config, 'ten_band_eq', None)) is not None:
            return self._send_ten_band_preset(config.name, ten_band, value)
        endpoint = self.get_command_endpoint_address()
        seq = self._resolve_update_sequence(config, value)
        self.logger.info(f'send_command: {config.name}={value} → {[hex(b) for b in seq]} on endpoint {endpoint}')
        return self.send_command(seq, endpoint)

    def _send_ten_band_preset(self, name: str, ten_band: dict, value: int) -> bool:
        """Select an onboard microphone or Bluetooth EQ preset (Nova Elite /
        Pro Omni). The firmware has no select command for these: GG writes
        ten_band_eq_mic (0x1D) / ten_band_eq_bt (0x1F) with the preset's slot,
        name and gains, and so does this."""
        from arctis_sound_manager.hardware_eq import ONBOARD_PRESETS, encode_ten_band_eq

        preset = next((p for p in ONBOARD_PRESETS[ten_band['presets']] if p.slot == value), None)
        if preset is None:
            self.logger.warning('%s: no onboard preset in slot %s', name, value)
            return False
        frame = encode_ten_band_eq(int(ten_band['command']), preset,
                                   int(ten_band.get('report_id', 0x01)))
        self.logger.info('send_feature_report: %s=%s (%s)', name, value, preset.name)
        return self.send_feature_report(frame, int(ten_band.get('size', 1036)))

    def _resolve_update_sequence(self, config, value: int) -> list[int]:
        result = []
        for b in config.update_sequence:
            if isinstance(b, int):
                result.append(b)
            elif b == 'value':
                result.append(value)
            elif b in _DERIVED_TOKENS:
                result.append(_DERIVED_TOKENS[b](value))
            elif isinstance(b, str) and b.startswith('settings.'):
                setting_name = b.split('.', 1)[1]
                result.append(self.device_settings.get(setting_name, 0))
            else:
                raise Exception(f"Invalid update sequence value: {b}")
        return result

    def send_command(self, command: list[int], endpoint: int) -> bool:
        """Write one command frame. Returns False when the USB write failed
        (the error is logged here, not raised), True otherwise."""
        if self.device_config is None:
            raise Exception('Device configuration is not available')
    
        if self.usb_device is None:
            raise Exception('USB device is not available')

        if len(command) == 1 and self._status_left_to_kernel(command[0]) is True:
            return True

        command_str = ''.join(f'{byte:02x}' for byte in command)
        if len(command_str) % 2 != 0:
            command_str = f'0{command_str}'

        filler = f'{self.device_config.command_padding.filler:02x}'
        if len(filler) % 2 != 0:
            filler = f'0{filler}'
        
        status = self.device_config.status
        untagged_request = int(command_str, 16) if command_str else None
        if status is None or untagged_request not in status.untagged_requests:
            untagged_request = None

        if len(command_str) < self.device_config.command_padding.length * 2:
            command_str = f'{command_str}{filler * (self.device_config.command_padding.length - len(command_str) // 2)}'

        command_lst = [int.from_bytes([int(command_str[i:i+2], 16)], 'big') for i in range(0, len(command_str), 2)]

        # GG's time-between-commands is a floor between *any* two frames, not
        # just device_init's. The status poll sends its main request and each
        # extra_requests entry back to back; on the Arctis 7 2019 dongle that
        # pair (battery + ChatMix, since #220) landing with no gap every 2s
        # while the headset is off matches the firmware dropping off the bus
        # about once a minute, with ASM running only (#271).
        pace = (self.device_config.time_between_commands_ms or 0) / 1000

        try:
            with self._usb_write_lock:
                if pace:
                    wait = self._last_usb_write_monotonic + pace - time.monotonic()
                    if wait > 0:
                        time.sleep(wait)
                self._last_usb_write_monotonic = time.monotonic()
                # Queued before the write: the reply can be read on the
                # listen thread before write() even returns.
                if untagged_request is not None:
                    self._untagged_requests_pending.append(untagged_request)
                hidraw = _active_hidraw(self)
                if hidraw is not None:
                    # The kernel picks the interrupt OUT endpoint or the
                    # control pipe, as the descriptor says.
                    if self.device_config.command_transport == CommandTransport.CTRL_FEATURE:
                        hidraw.send_feature(self._command_interface_number(), command_lst)
                    else:
                        hidraw.write_output(self._command_interface_number(), command_lst)
                elif endpoint != 0:
                    self.usb_device.write(endpoint, command_lst)
                else:
                    bmRequestType = usb.util.build_request_type(
                        direction=usb.util.CTRL_OUT,
                        type=usb.util.CTRL_TYPE_CLASS,
                        recipient=usb.util.CTRL_RECIPIENT_INTERFACE
                    )
                    # wValue = (report_type << 8) | report_id, per HID SET_REPORT.
                    # report_id defaults to 0 (unnumbered reports — unchanged for the
                    # Nova 7 family etc.); devices with a real report-id prefix declare
                    # command_report_id so the wValue low byte matches. The Nova Pro
                    # Wired GameDAC rejects a mismatched wValue → commands silently
                    # fail (e.g. high-gain never applied, hence near-inaudible output
                    # until cranked to ~95%). (issue #76)
                    report_type = 0x03 if self.device_config.command_transport == CommandTransport.CTRL_FEATURE else 0x02
                    report_id = self.device_config.command_report_id or 0
                    wValue = (report_type << 8) | (report_id & 0xFF)
                    wIndex = self._command_interface_number()
                    self.usb_device.ctrl_transfer(bmRequestType, 0x09, wValue, wIndex, command_lst)
        except usb.core.USBError as e:
            # ENOENT means the interface this profile names does not exist on
            # this device, and no retry on the same number will ever work. The
            # USB layout is in no SteelSeries specification — the sync-interface
            # they publish is not the bInterfaceNumber — so a profile shared by
            # several products can name an interface only some of them have.
            # The GameDAC (#213) is the case: arctis_7.yaml says 5, taken from
            # the Arctis 7 dongle, and the GameDAC exposes 0, 1 and 2. Every
            # command failed, twice a second, for as long as it was plugged in.
            if getattr(e, "errno", None) == 2:
                self._retarget_command_interface()
            elif getattr(e, "errno", None) == 16:  # EBUSY — throttle log
                self._usb_busy_count = getattr(self, "_usb_busy_count", 0) + 1
                if self._usb_busy_count == 1 or self._usb_busy_count % 10 == 0:
                    self.logger.warning("Error sending command (EBUSY ×%d): %s",
                                        self._usb_busy_count, e)
            else:
                self._usb_busy_count = 0
                self.logger.warning(f"Error sending command: {e}")
            return False
        return True

    def send_feature_report(self, frame: list[int], size: int) -> bool:
        """SET_REPORT a whole HIDFEATURE chunk on the command interface.

        For what GG sends as `(chunk HIDFEATURE <size> ...)` rather than as
        command frames — the Nova Elite's EQ goes out as one 1036-byte chunk.
        frame[0] is the report id: a numbered feature report carries it as
        its first data byte and in the wValue low byte. Paced and locked like
        send_command(). Returns False when the write failed.
        """
        if self.usb_device is None or self.device_config is None:
            return False
        data = (list(frame) + [0] * size)[:size]
        bmRequestType = usb.util.build_request_type(
            direction=usb.util.CTRL_OUT,
            type=usb.util.CTRL_TYPE_CLASS,
            recipient=usb.util.CTRL_RECIPIENT_INTERFACE)
        pace = (self.device_config.time_between_commands_ms or 0) / 1000
        try:
            with self._usb_write_lock:
                if pace:
                    wait = self._last_usb_write_monotonic + pace - time.monotonic()
                    if wait > 0:
                        time.sleep(wait)
                self._last_usb_write_monotonic = time.monotonic()
                hidraw = _active_hidraw(self)
                if hidraw is not None:
                    hidraw.send_feature(self._command_interface_number(), data)
                else:
                    self.usb_device.ctrl_transfer(
                        bmRequestType, 0x09, (0x03 << 8) | (data[0] & 0xFF),
                        self._command_interface_number(), data)
        except usb.core.USBError as e:
            self.logger.warning("Error sending feature report 0x%02x: %s",
                                data[1] if len(data) > 1 else 0, e)
            return False
        return True

    def get_feature_report(self, report_id: int, size: int) -> list[int] | None:
        """GET_REPORT a feature report from the command interface, or None."""
        if self.usb_device is None:
            return None
        bmRequestType = usb.util.build_request_type(
            direction=usb.util.CTRL_IN,
            type=usb.util.CTRL_TYPE_CLASS,
            recipient=usb.util.CTRL_RECIPIENT_INTERFACE)
        try:
            with self._usb_write_lock:
                hidraw = _active_hidraw(self)
                if hidraw is not None:
                    return hidraw.get_feature(
                        self._command_interface_number(), report_id, size)
                return list(self.usb_device.ctrl_transfer(
                    bmRequestType, 0x01, (0x03 << 8) | (report_id & 0xFF),
                    self._command_interface_number(), size, timeout=1000))
        except usb.core.USBError as e:
            self.logger.warning("Error reading feature report 0x%02x: %s", report_id, e)
            return None

    def _libusb_list_is_stale(self) -> bool:
        """When no headset was found but the kernel lists one: open a fresh
        libusb context and say so, so the caller looks again (#325).

        libusb's device list only follows hotplug events, and a dongle that
        re-enumerated on resume can be missed from inside a container. At
        most every 30 s, so a device the kernel lists for another reason
        cannot make every 3-second rescan rebuild the context.
        """
        if not any(sysfs_has_device(c.vendor_id, c.product_ids)
                   for c in self.device_configurations):
            return False
        now = time.monotonic()
        if now - getattr(self, '_last_libusb_refresh', -_LIBUSB_REFRESH_MIN_S) < _LIBUSB_REFRESH_MIN_S:
            return False
        if not refresh_libusb_context(self.logger):
            return False
        self._last_libusb_refresh = now
        return True

    def _find_hid_device(self, vendor_id: int, product_ids: list[int]) -> 'TypedDevice | None':
        """Find the first USB device matching vendor_id/product_ids that exposes an HID interface."""
        USB_CLASS_HID = 3
        for product_id in product_ids:
            device = usb.core.find(idVendor=vendor_id, idProduct=product_id)
            if device is None:
                continue
            devices = [device] if isinstance(device, Device) else list(device)
            for dev in devices:
                try:
                    for cfg in dev:
                        for intf in cfg:
                            if intf.bInterfaceClass == USB_CLASS_HID:
                                return cast(TypedDevice, dev)
                except Exception:
                    continue
        return None

    def _find_all_hid_devices(self, vendor_id: int, product_ids: list[int]) -> list['TypedDevice']:
        """Every currently-connected device matching vendor_id/product_ids that
        exposes an HID interface — unlike _find_hid_device, which stops at the
        first one.

        Used only by the preferred_device machinery (issue #199): building the
        option list needs every unit, and resolving a preference needs to
        search past whichever device _find_hid_device would have stopped at.
        The ordinary detection path (_find_hid_device, including the liveness
        re-check on disconnect) is left untouched on purpose so its behaviour
        never changes.
        """
        USB_CLASS_HID = 3
        result: list['TypedDevice'] = []
        for product_id in product_ids:
            device = usb.core.find(idVendor=vendor_id, idProduct=product_id, find_all=True)
            if device is None:
                continue
            devices = [device] if isinstance(device, Device) else list(device)
            for dev in devices:
                try:
                    for cfg in dev:
                        for intf in cfg:
                            if intf.bInterfaceClass == USB_CLASS_HID:
                                result.append(cast(TypedDevice, dev))
                                break
                        else:
                            continue
                        break
                except Exception:
                    continue
        return result

    def _find_preferred_device(
        self, preferred_id: str,
    ) -> 'tuple[DeviceConfiguration | None, TypedDevice | None]':
        """Look for the exact physical unit named by the preferred_device setting.

        Searches every loaded profile, not just the first one that matches —
        the whole point of issue #199 is to stop profile load order from
        deciding this. Returns (None, None) when nothing currently connected
        matches the stored id (that unit was unplugged, or moved to a
        different USB port — see _device_identity); the caller falls back to
        the ordinary first-match scan in that case rather than leaving the
        daemon without a headset.
        """
        found: dict[str, tuple] = {}
        for device_config in self.device_configurations:
            if getattr(device_config, 'generic', False):
                continue
            for dev in self._find_all_hid_devices(device_config.vendor_id, device_config.product_ids):
                ident = _device_identity(dev)
                if ident == preferred_id:
                    return device_config, dev
                found.setdefault(ident, (device_config, dev))
        # Same headset on another USB port: the id's port suffix changed, the
        # unit did not. Only when that model is plugged in once.
        from arctis_sound_manager.settings_sanity import same_model_unit
        moved = same_model_unit(preferred_id, found)
        if moved is not None:
            self.logger.info("Preferred device %r found on another USB port (%s)",
                             preferred_id, moved)
            return found[moved]
        return None, None

    def _run_settings_sanity(self, device_config, *sink_names) -> None:
        """Check GeneralSettings for self-contradictions once per device session (#444).

        Never raises: a failure here must not block device setup.
        """
        try:
            from arctis_sound_manager import settings_sanity
            key = f"{device_config.vendor_id}:{device_config.name}"
            if self._settings_sanity_key == key:
                return
            self._settings_sanity_key = key

            headset_names = {device_config.name, *(n for n in sink_names if n)}
            try:
                sinks = self.pa_audio_manager.sink_list_wrapper()
            except Exception as exc:
                self.logger.warning("settings sanity: could not list sinks: %r", exc)
                sinks = []
            available_sinks = set()
            for sink in sinks:
                name = getattr(sink, 'name', None)
                if isinstance(name, str):
                    available_sinks.add(name)
                desc = getattr(sink, 'description', None)
                if isinstance(desc, str) and desc and name in sink_names:
                    headset_names.add(desc)

            connected_ids: set[str] = set()
            for cfg in self.device_configurations:
                if getattr(cfg, 'generic', False):
                    continue
                for dev in self._find_all_hid_devices(cfg.vendor_id, cfg.product_ids):
                    connected_ids.add(_device_identity(dev))

            findings = settings_sanity.check(
                self.general_settings,
                headset_names=headset_names,
                connected_device_ids=connected_ids,
                available_sinks=available_sinks,
                sink_ids=[(getattr(s, 'name', '') or '',
                           (getattr(s, 'proplist', None) or {}).get('node.nick', '') or '')
                          for s in sinks if isinstance(getattr(s, 'name', None), str)],
            )
            if settings_sanity.apply(self.general_settings, findings):
                self.general_settings.write_to_file()
            self._settings_findings = [f.message for f in findings if f.action != 'kept']
            self._settings_findings_seen_at = None
            self._settings_live_findings = [f.message for f in findings if f.action == 'kept']
            for f in findings:
                self.logger.warning("settings sanity: %s", f.message)
        except Exception as exc:
            self.logger.warning("settings sanity check failed: %r", exc)

    def _settings_live_inputs(self) -> tuple[set[str], list[tuple[str, str]]]:
        """What settings_sanity.live_findings needs: the connected Arctis ids
        and the ``(node.name, node.nick)`` of the sinks, read now."""
        from arctis_sound_manager.pw_utils import sink_candidates
        connected_ids: set[str] = set()
        for cfg in self.device_configurations:
            if getattr(cfg, 'generic', False):
                continue
            for dev in self._find_all_hid_devices(cfg.vendor_id, cfg.product_ids):
                connected_ids.add(_device_identity(dev))
        try:
            sinks = self.pa_audio_manager.sink_list_wrapper()
        except Exception as exc:
            self.logger.debug("settings sanity: could not list sinks: %r", exc)
            sinks = []
        return connected_ids, sink_candidates(
            [s for s in sinks if isinstance(getattr(s, 'name', None), str)])

    def list_connected_devices(self) -> list[dict[str, str]]:
        """Every Arctis unit plugged in right now, for the preferred_device picker.

        One entry per physical device (not per profile), so a headset family
        nobody owns never shows up. The label is always the matched profile's
        own ``name`` — the YAML profile is the single authority on device
        names, never a hardcoded string here.
        """
        result: list[dict[str, str]] = []
        seen: set[str] = set()
        for device_config in self.device_configurations:
            if getattr(device_config, 'generic', False):
                continue
            for dev in self._find_all_hid_devices(device_config.vendor_id, device_config.product_ids):
                dev_id = _device_identity(dev)
                if dev_id in seen:
                    continue
                seen.add(dev_id)
                result.append({'id': dev_id, 'name': device_config.name})
        return result

    def _all_used_interfaces(self, config: DeviceConfiguration) -> list[int]:
        """Every USB interface ASM may touch: command, status listeners, dial candidates.

        The command interface appears twice over - the number the profile
        declares *and* whatever the resolver settled on, when they differ
        (#213). An interface commands are written to but never claimed is one
        usbhid still holds, and every transfer to it fails with EBUSY. That is
        how 1.4.10 could leave a headset with no battery and no status while
        looking, in the log, like it was talking to it (#216, #217): the
        resolver moved the address commands go to, and this list - which
        decides what gets detached and claimed - did not follow.

        The union rather than the resolved number alone, so that claim,
        release and re-attach keep covering the same set even when the
        resolver moves after the claim has already happened.
        """
        interfaces = set([
            self._get_command_interface(config),
            *config.listen_interface_indexes,
            config.dial_interface_index,
            *config.dial_interface_candidates,
        ])
        if config == getattr(self, 'device_config', None):
            override = getattr(self, '_command_iface_override', None)
            if override is not None:
                interfaces.add(override)
        # -1 means "no such interface" (a profile with no vendor command
        # channel at all, e.g. a plain USB Audio Class headset — #266): not a
        # real interface number, so detaching/claiming/releasing it is
        # meaningless work that only produces misleading USB-error log noise
        # on every connect and reconnect.
        return [i for i in interfaces if i >= 0]

    def _interface_kernel_driver(
        self, usb_device: TypedDevice, interface: int,
        sys_root: Path = Path('/sys/bus/usb/devices'),
    ) -> str:
        """Best-effort name of whatever kernel driver currently holds *interface*.

        Diagnostic only — this never decides ASM's behaviour, only what gets
        logged. `usb_device.is_kernel_driver_active()` (libusb) can only say
        yes/no; it cannot say *which* driver, which is exactly the question
        that matters once hid-steelseries exists (Linux 7.3+): "usbhid /
        hid-generic got there first" and "hid-steelseries got there first"
        call for different remediation, and today's EACCES/EIO log lines
        cannot tell a bug reporter which one they are looking at. See INT-1
        in docs/HARDWARE-QUESTIONS.md.

        A plain sysfs read, so it works even when the USB permission problem
        being diagnosed would make any pyusb call unreliable. Returns
        "unknown" rather than raising — this must never be why a detach or
        EIO-recovery log line goes missing. *sys_root* exists so tests can
        point this at a fixture tree; nothing else should pass it.
        """
        try:
            bus = usb_device.bus
            ports = getattr(usb_device, 'port_numbers', None)
        except Exception:
            return "unknown"
        if not bus or not ports:
            return "unknown"
        device_dir_name = f"{bus}-" + ".".join(str(p) for p in ports)
        try:
            iface_dir = find_interface_sysfs_dir(sys_root, device_dir_name, interface)
            if iface_dir is None:
                return "unknown"
            return kernel_driver_for_interface(iface_dir) or "none (unclaimed)"
        except Exception:
            return "unknown"

    @staticmethod
    def _non_hid_interfaces(usb_device: TypedDevice) -> dict[int, int]:
        """bInterfaceNumber → bInterfaceClass of every interface that is not HID.

        Empty when the descriptors cannot be read: no proof, nothing excluded.
        """
        try:
            cfg = usb_device.get_active_configuration()
            return {intf.bInterfaceNumber: intf.bInterfaceClass
                    for intf in cfg if intf.bInterfaceClass != 3}
        except Exception:  # noqa: BLE001 — mocks, a device gone mid-call
            return {}

    def kernel_detach(self, usb_device: TypedDevice, config: DeviceConfiguration) -> bool:
        """Detach the kernel driver from every interface ASM uses, then claim it.

        Detaching without claiming leaves the interface free: the kernel is
        liable to rebind usbhid to it behind our back, at which point every
        transfer ASM issues fails with EIO (errno 5). Claiming is idempotent
        (pyusb/libusb no-ops a claim on an interface this process already
        holds), so calling this repeatedly — e.g. from the EIO recovery path
        below — is safe.

        Returns True on success, False on USB permission/access errors so the
        caller can bail out cleanly instead of letting the daemon crash.

        With the hidraw transport chosen in Settings, nothing is detached:
        the kernel keeps the interfaces and ASM opens their /dev/hidraw*
        nodes instead (_open_hidraw). If that fails, this falls through to
        the libusb claim below, so the headset still works.
        """
        if _wants_hidraw(self) and not _hidraw_rules_allow(self, usb_device):
            # Rules from before 1.7.0: the node would stay root 0600. Trying
            # anyway hands the interface to the kernel driver and takes it back
            # two seconds later, on every connect (#342).
            self.logger.warning(
                "hidraw transport skipped for %s: the udev rules have no hidraw "
                "line for it — run `asm-cli udev write-rules --force --reload` as "
                "root, then replug. Using libusb.", config.name)
            fallback_reason = 'udev rules have no hidraw entry (written before 1.7.0)'
        elif _wants_hidraw(self):
            if self._open_hidraw(usb_device, config):
                self.permission_error = False
                self._record_usb_transport('hidraw', None)
                return True
            self.logger.warning("hidraw transport unavailable for %s — using libusb instead",
                                config.name)
            fallback_reason = getattr(self, '_hidraw_failure', None) or 'hidraw could not be opened'
        else:
            fallback_reason = None
        self._close_hidraw()
        self.usb_transport_active = 'libusb'
        self._record_usb_transport('libusb', fallback_reason)
        self.logger.info(f"Detaching kernel driver for device: {usb_device.idVendor:04x}:{usb_device.idProduct:04x} ({config.name})")

        had_eacces = False
        not_hid = self._non_hid_interfaces(usb_device)
        for interface in self._all_used_interfaces(config):
            if interface in not_hid:
                # Never take a non-HID interface from its driver: on an audio
                # device that is snd-usb-audio, and losing the AudioControl
                # interface removes the whole sound card (#365).
                self.logger.warning(
                    "Not detaching interface %d of %04x:%04x (%s): it is not a HID "
                    "interface (class 0x%02x), so it cannot be the vendor channel.",
                    interface, usb_device.idVendor, usb_device.idProduct, config.name,
                    not_hid[interface])
                continue
            try:
                if usb_device.is_kernel_driver_active(interface):
                    self.logger.info(f"Kernel driver active on interface {interface}, detaching...")
                    usb_device.detach_kernel_driver(interface)
            except usb.core.USBError as e:
                # Per-interface failure: device disconnected mid-detach, EACCES
                # (udev rules not applied to this device), or already claimed.
                # Log with remediation steps for EACCES, continue the loop so
                # the rest of the device still claims.
                if getattr(e, "errno", None) == 13:
                    had_eacces = True
                    self.logger.error(
                        "USB access denied while detaching the kernel driver for %s "
                        "(0x%04x:0x%04x) on interface %d (currently held by driver=%s). "
                        "%s The daemon will keep running.",
                        config.name, usb_device.idVendor, usb_device.idProduct, interface,
                        self._interface_kernel_driver(usb_device, interface),
                        _eacces_cause_hint(
                            "Try one of: 1) replug the dongle, "
                            "2) `sudo asm-cli udev reload-rules`, "
                            "3) reinstall ASM via your distro package so the rules go "
                            "to /etc/udev/rules.d/. The GUI will offer a one-click fix "
                            "if it's open."),
                    )
                    continue
                else:
                    self.logger.warning(
                        f"Could not detach kernel driver on interface {interface} "
                        f"(currently held by driver={self._interface_kernel_driver(usb_device, interface)}): "
                        f"{e!r}. Continuing with remaining interfaces."
                    )

            # Claim the interface for this process regardless of whether the
            # kernel driver was active: without this, nothing actually owns
            # the interface and the kernel is free to rebind usbhid to it.
            try:
                usb.util.claim_interface(usb_device, interface)
            except usb.core.USBError as e:
                self.logger.warning(
                    f"Could not claim interface {interface}: {e!r}. "
                    "Continuing with remaining interfaces."
                )
        # Surface the EACCES state to the GUI; clear it once a clean pass happens.
        self.permission_error = had_eacces
        return not had_eacces

    def _schedule_usb_permission_retry(self) -> None:
        """Retry acquiring the device before blaming the udev rules.

        A dongle that never leaves its port is enumerated during boot, and the
        daemon starts right behind it — early enough that the access rights are
        not always in place yet on the freshly created device node. The first
        acquisition of the session then fails with EACCES while every later one
        succeeds, which is why quitting ASM and reopening it "fixed" it and why
        the permissions dialog came back on every single boot even though the
        rules on disk were perfectly valid.

        Bailing out on that first failure also left the headset unmanaged until
        the user clicked something, since nothing retried on its own.

        Retries are scheduled off-thread (configure_virtual_sinks holds
        _detect_lock and runs on the USB event path — it must not sleep). The
        permission flag stays down while attempts remain, so the GUI is only
        told about a genuine, lasting permission problem.
        """
        if _usb_permission_retry_pending(self):
            # A retry is already scheduled. Every failed acquisition comes
            # here — the periodic rescan, each udev event — and each used to
            # arm another timer chain of its own, so the back-off below never
            # held: a hung dongle was re-opened every couple of seconds (#435).
            self.logger.debug("USB access denied — a retry is already scheduled")
            return
        budget = len(_USB_PERMISSION_RETRY_DELAYS)
        if self._usb_permission_attempt >= budget:
            # Out of fast retries: tell the user, and keep trying anyway. The
            # dialog is a way out, not the only one — see the note on
            # _USB_PERMISSION_WATCH_INTERVAL.
            delay = _USB_PERMISSION_WATCH_INTERVAL
            self.permission_error = True
            if not self._usb_permission_watching:
                self._usb_permission_watching = True
                self.logger.error(
                    "USB access still denied after %d retries — surfacing the "
                    "permissions dialog, and re-checking every %.0fs in case "
                    "the rules land later.", budget, delay,
                )
            else:
                self.logger.debug(
                    "USB access still denied — next check in %.0fs", delay,
                )
        else:
            delay = _USB_PERMISSION_RETRY_DELAYS[self._usb_permission_attempt]
            self._usb_permission_attempt += 1
            # Not a confirmed permission problem yet — don't prompt the user.
            self.permission_error = False
            self.logger.info(
                "USB access denied on acquisition, retrying in %.1fs (attempt %d/%d)",
                delay, self._usb_permission_attempt, budget,
            )

        def _retry() -> None:
            self._usb_permission_retry_due = 0.0
            if getattr(self, '_device_ready', False) is True:
                # Acquired in the meantime (udev event, rescan): re-running
                # detection would only release and re-claim a working handle.
                return
            try:
                self.configure_virtual_sinks()
            except Exception as e:  # never kill the timer thread
                self.logger.warning("USB permission retry failed: %r", e)

        self._usb_permission_retry_due = time.monotonic() + delay
        timer = threading.Timer(delay, _retry)
        timer.daemon = True
        timer.start()

    def _hidraw_interfaces(self, config: DeviceConfiguration) -> set[int]:
        interfaces = {i for i in self._all_used_interfaces(config) if i >= 0}
        if config.oled is not None:
            interfaces.add(config.oled.interface)
        return interfaces

    def _open_hidraw(self, usb_device: TypedDevice, config: DeviceConfiguration) -> bool:
        """Open the headset's hidraw nodes instead of claiming it.

        A libusb session before this one (or an older ASM) may have left the
        kernel driver detached, and without it there is no hidraw node: give
        each interface back to the kernel first, then wait briefly for the
        nodes to appear. The command interface is the one that must be there.
        """
        self._close_hidraw()
        self._hidraw_failure = None
        interfaces = self._hidraw_interfaces(config)
        for interface in interfaces:
            try:
                if not usb_device.is_kernel_driver_active(interface):
                    usb_device.attach_kernel_driver(interface)
            except (usb.core.USBError, NotImplementedError) as e:
                self.logger.debug("hidraw: interface %d not handed back to the kernel: %r",
                                  interface, e)
        command = self._command_interface_number()
        nodes: dict = {}
        deadline = time.monotonic() + _HIDRAW_NODE_WAIT_S
        # Wait for the nodes, then for their permissions: the kernel creates a
        # hidraw node as root 0600 and udev applies the rules' MODE a moment
        # later, so a node that has just appeared refuses the first open.
        while True:
            nodes = find_hidraw_nodes(getattr(usb_device, 'bus', None),
                                      getattr(usb_device, 'port_numbers', None), interfaces)
            error: OSError | None = None
            if command in nodes:
                try:
                    bus = getattr(usb_device, 'bus', None)
                    ports = getattr(usb_device, 'port_numbers', None)
                    self._hidraw = HidrawTransport(
                        nodes, locate=lambda i: find_hidraw_nodes(bus, ports, [i]).get(i))
                    break
                except OSError as e:
                    error = e
                    if e.errno not in (errno.EACCES, errno.EPERM, errno.ENOENT):
                        break
            if time.monotonic() >= deadline:
                break
            time.sleep(0.1)
        if command not in nodes:
            self._hidraw_failure = f"no hidraw node for command interface {command}"
            where = (getattr(usb_device, 'bus', None), getattr(usb_device, 'port_numbers', None), command)
            self.logger.warning("hidraw: no node for command interface %d (found: %s; %s)",
                                command, ", ".join(f"{i}→{n}" for i, n in sorted(nodes.items())) or "none",
                                describe_interface_binding(*where))
            if kernel_driver_blocked(*where):
                self._hidraw_failure += f" ({KERNEL_DRIVER_BLOCKED})"
                self.logger.warning("hidraw: %s", KERNEL_DRIVER_BLOCKED)
            return False
        if self._hidraw is None:
            self._hidraw_failure = f"cannot open {error.filename}: {error.strerror}"
            self.logger.warning(
                "hidraw: cannot open %s (%s). The udev rules may predate hidraw "
                "support: run `asm-cli udev write-rules --force --reload` as root, then replug.",
                error.filename, error)
            return False
        self.usb_transport_active = 'hidraw'
        self.logger.info("Using the hidraw transport for %s: %s", config.name, self._hidraw.describe())
        return True

    def _record_usb_transport(self, active: str, fallback_reason: str | None) -> None:
        """Write which transport is talking to the headset, for the bug report.

        The setting says what the user asked for; this says what happened,
        including a hidraw request that fell back to libusb and why. Best
        effort: a report missing it is still a report.
        """
        hidraw = _active_hidraw(self)
        state = {
            'chosen': 'hidraw' if _wants_hidraw(self) else 'libusb',
            'active': active,
            'fallback_reason': fallback_reason,
            'device': self.device_config.name if self.device_config else None,
            'nodes': ({str(i): str(n) for i, n in sorted(hidraw.nodes.items())}
                      if hidraw is not None else {}),
            'numbered_reports': ({str(i): hidraw.uses_report_ids(i) for i in sorted(hidraw.nodes)}
                                 if hidraw is not None else {}),
            'time': time.time(),
        }
        try:
            USB_TRANSPORT_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            USB_TRANSPORT_STATE_FILE.write_text(json.dumps(state, indent=1))
        except OSError as e:
            self.logger.debug("Could not record the USB transport state: %r", e)

    def _close_hidraw(self) -> None:
        transport = _active_hidraw(self)
        self._hidraw = None
        if transport is not None:
            transport.close()

    def release_all_interfaces(self, usb_device: TypedDevice, config: DeviceConfiguration) -> None:
        """Release every interface :meth:`kernel_detach` claimed.

        The claim/release pair must cover the same set. ``kernel_detach``
        claims *all* of :meth:`_all_used_interfaces` — command, status
        listeners and every dial candidate — because detaching without
        claiming lets the kernel rebind usbhid behind our back and every
        transfer then fails with EIO (see that method's docstring). Releasing
        only the command interface therefore leaves the rest claimed, and
        :meth:`kernel_attach` is asked to hand interfaces back to the kernel
        while this process still holds them.

        Best effort by design: an interface that was never successfully
        claimed raises, and that is not an error worth propagating on a
        teardown path — the goal is to give back whatever we hold before the
        kernel driver is re-attached.

        With hidraw nothing was claimed: closing the nodes is the release.
        """
        if _active_hidraw(self) is not None:
            self._close_hidraw()
            return
        if getattr(self, 'usb_transport_active', 'libusb') == 'hidraw':
            return
        for interface in self._all_used_interfaces(config):
            try:
                usb.util.release_interface(usb_device, interface)
            except (usb.core.USBError, ValueError, OSError) as e:
                # Not claimed, already gone, or device unplugged mid-teardown.
                self.logger.debug("Interface %s not released: %s", interface, e)

    def kernel_attach(self, usb_device: TypedDevice, config: DeviceConfiguration) -> bool:
        """Re-attach the kernel driver. Returns False on USB error (best effort)."""
        if getattr(self, 'usb_transport_active', 'libusb') == 'hidraw':
            # The kernel driver was never detached.
            return True
        self.logger.info(f"Re-attaching kernel driver for device: {usb_device.idProduct:04x}:{usb_device.idVendor:04x} ({config.name})")

        ok = True
        for interface in self._all_used_interfaces(config):
            try:
                if not usb_device.is_kernel_driver_active(interface):
                    self.logger.info(f"Kernel driver inactive on interface {interface}, re-attaching...")
                    usb_device.attach_kernel_driver(interface)
            except usb.core.USBError as e:
                self._log_usb_access_error(e, usb_device, config, interface, action="re-attaching")
                ok = False
        return ok

    def _log_usb_access_error(
        self,
        err: 'usb.core.USBError',
        usb_device: TypedDevice,
        config: DeviceConfiguration,
        interface: int,
        action: str,
    ) -> None:
        if getattr(err, "errno", None) == 13:  # EACCES
            self.permission_error = True
            self.logger.error(
                "USB access denied while %s the kernel driver for %s "
                "(0x%04x:0x%04x) on interface %d. %s "
                "Skipping this device — the daemon will keep running.",
                action, config.name, usb_device.idVendor, usb_device.idProduct, interface,
                _eacces_cause_hint(
                    "Try one of: 1) replug the dongle, "
                    "2) `sudo udevadm control --reload-rules && sudo udevadm trigger`, "
                    "3) reinstall ASM via your distro package (deb / rpm / AUR) so "
                    "the udev rules are written to /etc/udev/rules.d/."),
            )
        else:
            self.logger.error(
                "USB error %s the kernel driver for %s on interface %d: %s",
                action, config.name, interface, err,
            )
    
    def guess_interface_endpoint(self, direction: Literal['in', 'out'], interface_index: int, interface_alternate_setting: int = 0) -> tuple[int | None, int | None]:
        '''
        Returns the endpoint address and max packet size for the given interface index and alternate setting.
        '''
        if self.usb_device is None:
            return None, None

        directions = {'in': usb.util.ENDPOINT_IN, 'out': usb.util.ENDPOINT_OUT}

        interface: usb.core.Interface|None = next((
            config
            for config in self.usb_device.get_active_configuration()
            if config.bInterfaceNumber == interface_index and config.bAlternateSetting == interface_alternate_setting
        ), None)

        if interface is None:
            raise Exception(f"Failed to find interface for device: {self.usb_device.idProduct:04x}:{self.usb_device.idVendor:04x} (interface: {interface_index}, alternate setting: {interface_alternate_setting})")

        for endpoint in interface.endpoints():
            if usb.util.endpoint_direction(endpoint.bEndpointAddress) == directions[direction]:
                return endpoint.bEndpointAddress, endpoint.wMaxPacketSize

        return None, None

    def kernel_status_interface(self) -> int | None:
        """The interface hid-steelseries-arctis polls this headset's status
        on, when ASM can read those replies: hidraw transport (the libusb path
        detaches the driver) and an interface ASM listens on."""
        usb_device, config = self.usb_device, self.device_config
        if usb_device is None or config is None or _active_hidraw(self) is None:
            return None
        interface = kernel_status_poll.kernel_polling_interface(
            getattr(usb_device, 'idProduct', None))
        if interface is None or interface not in (config.listen_interface_indexes or []):
            return None
        return interface

    def _kernel_polls_status_now(self) -> bool:
        """True while the kernel driver's polls keep the status fresh."""
        shared = self.kernel_status_interface() is not None
        last = getattr(self, '_last_status_reply_monotonic', float('-inf'))
        fresh = time.monotonic() - last < kernel_status_poll.FALLBACK_S
        if shared != getattr(self, '_kernel_poll_shared', None):
            self._kernel_poll_shared = shared
            if shared:
                self.logger.info("hid-steelseries-arctis polls this headset's status: "
                                 "ASM reads its replies instead of asking too")
        return shared and fresh

    def _status_left_to_kernel(self, request: int) -> bool:
        """True for a status request ASM must not send: the kernel driver asks
        and this model cannot take both (kernel_status_poll.KERNEL_EXCLUSIVE).
        Its first replies are waited for as long as a lost one would be."""
        if self.usb_device is None or self.device_config is None:
            return False
        status = self.device_config.status
        if (self.usb_device.idProduct not in kernel_status_poll.KERNEL_EXCLUSIVE
                or status is None or request not in (status.request, *status.extra_requests)):
            return False
        now = time.monotonic()
        if self.kernel_status_interface() is None:
            self._kernel_poll_shared_since = float('-inf')
            return False
        if self._kernel_poll_shared_since == float('-inf'):
            self._kernel_poll_shared_since = now
        last = max(self._last_status_reply_monotonic, self._kernel_poll_shared_since)
        return now - last < kernel_status_poll.FALLBACK_S

    def request_device_status(self, main: bool = True):
        if not self.usb_device or not self.device_config or not self.device_config.status:
            return
        
        endpoint = self.get_command_endpoint_address()
        if main:
            # Every reply to the previous poll has landed long ago; anything
            # still queued was lost, and keeping it would shift every reply
            # from now on.
            self._untagged_requests_pending.clear()
            self.send_command([self.device_config.status.request], endpoint)
        # Whatever the main request does not answer. Each extra query is one
        # more reply on the listen loop, mapped by its own `starts_with`.
        # Failing one must not cost the others, nor the poll's success: the
        # battery reply already landed by the time we get here.
        for request in self.device_config.status.extra_requests:
            try:
                self.send_command([request], endpoint)
            except usb.core.USBError as e:
                self.logger.debug("Extra status request 0x%04x failed: %r", request, e)

    async def _status_poll_loop(self, period: float = 2.0):
        # Nova 5 and 7 firmwares only emit a status frame when the radio link
        # changes. If the user powers off the headset while the dongle stays
        # plugged in, no packet arrives and on_device_status_changed never
        # fires. Polling at a fixed cadence detects the power-off within
        # `period` seconds and triggers redirect_audio_on_disconnect().
        #
        # `period` is the tick; the status request itself goes out every
        # `status.poll_interval_s` of the profile. A family whose dongle pushes
        # its state (Nova 5: 0xb7/0xb9/0xbb) declares a long interval, because
        # every 0xb0 there risked a crackle (#348). The EQ reconcile below
        # still runs on every tick: it is local, and a long poll interval must
        # not delay a Sonar/custom EQ switch.
        last_request = float('-inf')
        try:
            while not self._stopping:
                await asyncio.sleep(period)
                with self._device_lock:
                    status = (self.device_config.status
                              if self.usb_device is not None and self.device_config is not None
                              else None)
                if status is not None:
                    interval = getattr(status, 'poll_interval_s', period)
                    if not isinstance(interval, (int, float)):
                        interval = period
                    if interval > 0 and _overflow_stuck(getattr(self, '_overflow_counts', None) or {}):
                        # No reply can be read: asking feeds the overflow (#479).
                        interval = max(interval, _OVERFLOW_BACKOFF_S)
                    now = time.monotonic()
                    if getattr(self, '_status_poll_paused', False) is True:
                        pass
                    elif interval <= 0:
                        # The device pushes every change (Nova 5, #364): it is
                        # asked once at connect, resume and power-on, never
                        # periodically.
                        pass
                    elif now - last_request >= interval:
                        last_request = now
                        try:
                            # The kernel driver already asks every 3 s: only
                            # the extra requests are still ASM's to send.
                            self.request_device_status(
                                main=not self._kernel_polls_status_now())
                            self._note_status_poll_ok()
                        except usb.core.USBError as e:
                            self._note_status_poll_error(e)
                        except Exception as e:
                            self.logger.warning(f"Status poll failed: {e!r}")
                    # Keep the on-device EQ exclusive with the Sonar one. A
                    # no-op unless the mode changed since the last pass.
                    try:
                        self.reconcile_hardware_eq_mode()
                    except Exception as e:
                        self.logger.warning(f"EQ mode reconcile failed: {e!r}")
        except asyncio.CancelledError:
            raise

    def prepare_for_sleep(self) -> None:
        """Called from PrepareForSleep(True), just before the system suspends.

        Only releases the USB handle. teardown() also tears down the audio
        graph (redirect_audio_on_disconnect() + loopback_manager.stop_all()),
        which would rebuild the whole PipeWire routing on every suspend for no
        reason — not what this is for (#238).
        """
        timer = self._settings_replay_timer
        if timer is not None:
            timer.cancel()
        # A pending init_sleep_length_ms timer (a resume immediately followed
        # by another suspend) would otherwise fire init_device() on a handle
        # this method is about to release — and leak _detect_lock, since
        # cancel() here races the timer already having started running. Not
        # fully closable without a lock around the cancel/release pair, but
        # _finish_configure_virtual_sinks_body()'s broad except turns that
        # race into a logged error rather than a crash either way.
        pending = self._pending_init_timer
        if pending is not None:
            pending.cancel()
        self._resume_reset_attempted = False
        self._wedged_reset_spent = False
        self._overflow_reset_spent = False
        self._overflow_counts = {}
        self.logger.info("prepare_for_sleep: releasing USB handle before system suspend")
        self._release_usb_handle()

    async def _configure_virtual_sinks_off_loop(self, context: str) -> None:
        """Run configure_virtual_sinks() without blocking the event loop.

        configure_virtual_sinks() starts with a blocking _detect_lock.acquire()
        and later takes _device_lock. Called synchronously from a coroutine,
        as resume_from_sleep() and _escalate_to_usb_reset() did, that acquire
        stalls the whole event loop whenever another thread is already
        detecting - which on wake from suspend is the normal case, since the
        pyudev observer sees the same re-enumeration a few milliseconds
        earlier. With the loop stalled, no coroutine holding _device_lock can
        ever release it, and the two threads deadlock (#238, 1.4.25).

        Two rules follow. A detection already in flight is left alone rather
        than queued behind - it is doing the work this call wanted done, and
        running a second one right after it would release the freshly claimed
        handle again (the EBUSY window on_device_connected() avoids the same
        way). Otherwise the call goes to the default executor, where blocking
        is harmless. Either way the caller then waits on
        _device_configured_event, which the running detection sets when done.
        """
        if self._detect_lock.locked():
            self.logger.info(
                "%s: a device detection is already running (udev saw the "
                "re-enumeration) - waiting for it instead of starting another",
                context)
            return
        await asyncio.get_running_loop().run_in_executor(
            None, self.configure_virtual_sinks)

    async def resume_from_sleep(self) -> None:
        """Called from PrepareForSleep(False) — the system just woke up.

        Replaces the previous bare init_device() (#238): that re-sent every
        device_init command over the SAME libusb handle that just survived
        suspend, which on the Nova Pro Omni left the ChatMix event stream dead
        until a physical replug even though ordinary commands kept working.
        configure_virtual_sinks() is the already-tested path that releases and
        re-acquires a same-device re-enumeration (boot, wake, replug all go
        through it) — use that instead of talking to the stale handle.
        """
        self.logger.info(
            "resume_from_sleep: re-acquiring device (was: init_device on the "
            "old handle, #238)")
        await self._configure_virtual_sinks_off_loop("resume_from_sleep")

        # configure_virtual_sinks() can return before it is actually done: a
        # profile with init_sleep_length_ms (#238/#245 family) defers the
        # rest of the work to a timer instead of blocking the pyudev thread.
        # Probing before that timer fires would race init_device() and read
        # a device that hasn't been told anything yet.
        await asyncio.get_running_loop().run_in_executor(
            None, self._device_configured_event.wait, _RESUME_CONFIGURE_WAIT_TIMEOUT_S)

        if self.usb_device is None or self.device_config is None:
            return

        probe_ok = await self._probe_device_awake()
        reset_on_resume = bool(self.device_config.reset_on_resume)
        if not (reset_on_resume or not probe_ok):
            return

        if self._resume_reset_attempted:
            return
        now = time.monotonic()
        since_last = now - self._last_usb_reset_monotonic
        if since_last < _USB_RESET_MIN_INTERVAL_S:
            self.logger.info(
                "resume_from_sleep: skipping reset (last one %.0fs ago, minimum %.0fs)",
                since_last, _USB_RESET_MIN_INTERVAL_S)
            return

        self._resume_reset_attempted = True
        self._last_usb_reset_monotonic = now
        await self._escalate_to_usb_reset(
            reason="reset_on_resume" if reset_on_resume else "status probe timeout")

    async def _probe_device_awake(self) -> bool:
        """True once the device answers a status request after resume.

        _await_raw_response() keys a pending reply on the single raw byte
        response[0] (see _resolve_raw_response_waiters) — that only lines up
        with device_config.status.request for families whose replies are not
        prefixed by a HID report id. The Nova Pro Omni's status.request
        (0x01b0) is such a report-id + opcode pair — every reply on that
        family starts with the report id byte (0x01), never with the request
        value itself — so a literal probe there would time out on every
        resume regardless of whether the device is actually fine. Rather than
        rig a probe that always "fails" and resets every headset in that
        group on every wake, those profiles skip the generic probe entirely
        and opt into the escalation explicitly via reset_on_resume instead.
        """
        status = self.device_config.status if self.device_config else None
        if status is None or status.request > 0xFF:
            return True

        started = time.monotonic()
        try:
            self.request_device_status()
        except usb.core.USBError as e:
            self.logger.warning("resume_from_sleep: status request failed: %r", e)
            return False

        response = await self._await_raw_response(
            status.request, timeout=_RESUME_STATUS_PROBE_TIMEOUT_S)
        if response is not None:
            self.logger.info(
                "resume_from_sleep: status probe OK in %.2fs", time.monotonic() - started)
            return True

        self.logger.warning(
            "resume_from_sleep: no status reply within %.1fs — device is not answering",
            _RESUME_STATUS_PROBE_TIMEOUT_S)
        return False

    async def _escalate_to_usb_reset(self, reason: str) -> None:
        if self.usb_device is None or self.device_config is None:
            return
        self.logger.info(
            "usb_reenumerate: resetting %04x:%04x at %s (reason=%s)",
            self.device_config.vendor_id,
            self.usb_device.idProduct,
            sysfs_device_dir(getattr(self.usb_device, 'bus', None),
                             getattr(self.usb_device, 'port_numbers', None)),
            reason,
        )
        with self._usb_reset_lock:
            device = self.usb_device
            if device is None:
                # Released by a re-detection in the meantime: nothing to reset.
                return
            success = reset_via_usbfs(device, self.logger)
            self._record_usb_reset_attempt(reason, success)
            if not success:
                return
            # reset() invalidates the libusb handle: dispose it and let
            # configure_virtual_sinks() re-detect the (possibly re-addressed)
            # device from scratch, same as any other same-device re-enumeration.
            # Under the lock, so a release on the pyudev thread cannot run
            # while the reset is still in flight on this handle (#374).
            usb.util.dispose_resources(device)
            retire_usb_device(device)
            if self.usb_device is device:
                self.usb_device = None
        await asyncio.sleep(_USB_RESET_SETTLE_S)
        # A reset re-enumerates the device, so the pyudev thread is very
        # likely already in configure_virtual_sinks() by now - same hazard as
        # on resume, same answer.
        await self._configure_virtual_sinks_off_loop("usb_reenumerate")

    def _record_usb_reset_attempt(self, reason: str, success: bool) -> None:
        """Breadcrumb for bug reports (#238).

        _resume_reset_attempted / _last_usb_reset_monotonic are in-memory
        guards that die with the process; without this, a bug report from a
        fresh daemon run can never show whether a resume-time reset ever
        fired, or when — which is exactly the fact a "still dead after
        resume" report needs. See bug_reporter.collect_system_info.
        """
        try:
            state: dict = {}
            if _RESUME_RESET_STATE_PATH.exists():
                state = json.loads(_RESUME_RESET_STATE_PATH.read_text())
            state['last_attempt_epoch'] = time.time()
            state['last_reason'] = reason
            state['last_success'] = success
            state['attempts'] = int(state.get('attempts', 0)) + 1
            _RESUME_RESET_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
            _RESUME_RESET_STATE_PATH.write_text(json.dumps(state))
        except Exception as e:  # noqa: BLE001 — diagnostics must never break resume
            self.logger.debug("Could not persist USB reset breadcrumb: %r", e)

    def _release_usb_handle(self) -> None:
        """Release the current libusb handle without performing a full teardown.

        Called when the same device re-enumerates on the USB bus (e.g. the
        Nova Pro Wireless DAC on boot, wake or replug). Without this, the
        stale handle keeps every interface claimed and subsequent transfers
        on the fresh handle fail with EBUSY (errno 16) indefinitely.
        """
        # Waits for a USB reset in flight on this handle to finish (#374);
        # the reset then leaves usb_device at None and this returns.
        with self._usb_reset_lock:
            self._release_usb_handle_locked()

    def _release_usb_handle_locked(self) -> None:
        if self.usb_device is None:
            return

        # Stop the OLED manager first: it runs background threads that write
        # to the handle and would race with dispose_resources().
        if self.oled_manager is not None:
            self.logger.info("Stopping OLED manager before releasing stale USB handle")
            self.oled_manager.stop()
            self.oled_manager = None

        if self.device_config is not None:
            self.release_all_interfaces(self.usb_device, self.device_config)

            # Return the kernel driver so the OS does not see a dangling claim.
            try:
                if usb.core.find(idVendor=self.device_config.vendor_id):
                    self.kernel_attach(self.usb_device, self.device_config)
            except usb.core.USBError as e:
                self.logger.warning(f"Could not re-attach kernel driver on handle release: {e}")

        # This is the critical call: it closes the underlying libusb file
        # descriptor and frees the interface claim so the next open succeeds.
        try:
            usb.util.dispose_resources(self.usb_device)
            self.logger.info("Stale USB handle released via dispose_resources")
        finally:
            retire_usb_device(self.usb_device)
            self.usb_device = None

    def _send_shutdown_commands(self) -> None:
        """Tell the device ASM is going away, before the interface is released.

        SteelSeries' own GG engine sends disable-chatmix/disable-sonar here
        for the "Sonar integrated device" family (its `(shutdown ...)` block)
        so the base station falls back to plain hardware volume instead of
        being left in software-ChatMix mode with nobody driving it — the
        knob would otherwise keep emitting mix-balance events into the void
        until ASM (or GG) restarts and re-enables it. Best-effort: a failed
        write here must never block the rest of teardown().
        """
        if not (self.device_config and self.device_config.shutdown_commands and self.usb_device):
            return
        endpoint = self.get_command_endpoint_address()
        for command in self.device_config.shutdown_commands:
            try:
                self.send_command(self.translate_init_bytes(command), endpoint)
            except usb.core.USBError as e:
                self.logger.warning(f"Shutdown command {command} failed: {e!r}")

    def teardown(self) -> None:
        # Before the interfaces are released: handing the screen back is a
        # control transfer to the OLED interface (#321).
        if self.oled_manager is not None:
            try:
                self.oled_manager.stop()
            except Exception as e:
                self.logger.warning(f"Error stopping OLED manager: {e}")
            self.oled_manager = None
        if self.usb_device:
            try:
                self._send_shutdown_commands()
            except Exception as e:
                self.logger.warning(f"Error sending shutdown commands: {e}")
            try:
                if self.device_config is not None:
                    # Release every interface kernel_detach claimed, not just
                    # the command one: kernel_attach below hands them all back
                    # to the kernel, and it cannot succeed on an interface this
                    # process is still holding.
                    self.release_all_interfaces(self.usb_device, self.device_config)
                if self.device_config and usb.core.find(idVendor=self.device_config.vendor_id):
                    self.kernel_attach(self.usb_device, self.device_config)
            except usb.core.USBError as e:
                self.logger.warning(f"Error re-attaching kernel driver: {e}")

        # Which app was on which channel, while the channels still exist: once
        # the loopbacks stop, every stream falls back to another output and
        # only the pinned ones used to come back on reconnect (#343).
        try:
            from arctis_sound_manager.pw_utils import snapshot_channel_streams
            snapshot = snapshot_channel_streams()
            if snapshot:
                self._channel_streams_before_teardown = snapshot
        except Exception as e:
            self.logger.warning(f"Error remembering channel streams: {e}")

        try:
            self.redirect_audio_on_disconnect()
        except Exception as e:
            self.logger.warning(f"Error redirecting audio on disconnect: {e}")

        # Stop all dynamic loopbacks before clearing device state so the
        # pw-loopback processes are cleanly terminated.
        try:
            self.loopback_manager.stop_all()
        except Exception as e:
            self.logger.warning(f"Error stopping loopbacks on teardown: {e}")

        device_state.clear()

        if self.oled_manager is not None:
            self.oled_manager.stop()
            self.oled_manager = None

        with self._device_lock:
            if self.usb_device is not None:
                try:
                    usb.util.dispose_resources(self.usb_device)
                except usb.core.USBError as e:
                    self.logger.warning(f"Error disposing USB resources on teardown: {e}")
                retire_usb_device(self.usb_device)
            self.usb_device = None
            self.device_config = None
            self.device_status = None
            self._active_extra_dial_interfaces = []
            # Tied to the device that just went away: the next one plugged in
            # may well expose the interfaces this one did not. Assigned rather
            # than cleared so teardown also works on an engine built without
            # __init__, which is how several tests construct theirs.
            self._endpointless_interfaces = set()
            self._overflow_counts = {}  # a new connection starts clean
        self._device_ready = False
        self._warned_no_out_endpoint = False
