# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import errno
import logging
import threading
import time
from datetime import datetime
from typing import TYPE_CHECKING

import usb.core
import usb.util

if TYPE_CHECKING:
    from arctis_sound_manager.core import CoreEngine

from pathlib import Path

from arctis_sound_manager.desktop_session import DesktopSession
from arctis_sound_manager.oled_protocol import OledProtocol, SiberiaOledProtocol
from arctis_sound_manager.power_status import (HeadsetPower,
                                               normalize_power_value)
from arctis_sound_manager.weather_service import WeatherData, WeatherService
from arctis_sound_manager.config import parsed_status
from arctis_sound_manager import profile_manager
from arctis_sound_manager.pw_utils import playing_channels

# Pillow is an optional runtime dependency: only headsets whose YAML profile
# declares an OLED screen ever need it. But core.py imports this module
# unconditionally at module scope regardless of which headset (if any) is
# connected, and OledRenderer pulls PIL in too — so a plain top-level
# `from PIL import Image` here used to kill the whole daemon with a bare
# `ModuleNotFoundError` on any Debian/Ubuntu install missing python3-pil,
# before system_deps_checker ever got a chance to report it as the
# DEGRADED, self-healable issue it already models (PKG-1). Guarding both
# imports lets `import arctis_sound_manager.core` — and therefore the
# daemon and `--verify-setup` — succeed either way; OledManager.__init__
# below turns a missing Pillow into a normal exception instead, which
# CoreEngine already catches and degrades from (OLED disabled, everything
# else keeps working).
try:
    from PIL import Image
    from arctis_sound_manager.oled_renderer import OledRenderer
    PIL_AVAILABLE = True
except ImportError:
    Image = None  # type: ignore[assignment]
    OledRenderer = None  # type: ignore[assignment]
    PIL_AVAILABLE = False

_CFG = Path.home() / ".config" / "arctis_manager"


def _active_eq_preset(channel: str) -> str:
    f = _CFG / f".sonar_preset_{channel}"
    return f.read_text().strip() if f.exists() else "Flat"


# Which channel's EQ the "eq" line shows when several are playing at once.
_EQ_CHANNEL_PRIORITY = ("game", "media", "aux", "output", "chat")

_REFRESH_INTERVAL_S = 5.0
_PLAYING_SNAPSHOT_MAX_AGE_S = 4.0
_SPLASH_DURATION_S = 3.0
# Fallback OLED transport parameters for devices that carry no ``oled:``
# section in their YAML.  These values match the Nova Pro Wireless defaults
# and keep backwards-compatibility for any device that previously relied on
# the former module-level constants.
_OLED_INTERFACE_DEFAULT = 4
_OLED_WVALUE_DEFAULT = 0x0300
_OLED_REPORT_ID_DEFAULT = 0x06
_OLED_WIDTH_DEFAULT = 128
_OLED_HEIGHT_DEFAULT = 64
# HID SET_REPORT type codes (USB spec 9.3.1 / HID 1.11 §7.2.2).
# Frame packets use Feature (0x03); brightness/return-to-ui use Output (0x02)
# because that is what ggoled does and the Wired GameDAC requires (issue #76).
_OLED_REPORT_TYPE_FEATURE = 0x03
_OLED_REPORT_TYPE_OUTPUT = 0x02
_SCROLL_PAUSE_TOP_S = 5.0       # seconds to pause at top before scrolling
_SCROLL_PAUSE_BOTTOM_S = 3.0    # seconds to pause at bottom before resetting
# Don't start the vertical marquee for a tiny overflow — a few px past the
# panel are bottom padding, not content. Avoids pointless jitter when the
# layout essentially fits.
_SCROLL_VERTICAL_DEADZONE_PX = 3
_EQ_SCROLL_PAUSE_START_S = 2.0  # pause before EQ marquee starts (readability)
_EQ_SCROLL_PAUSE_END_S = 2.0    # pause at end before snapping back

# Circuit breaker for the OLED USB transport (issue #100): when the
# interface stays EBUSY (errno 16 — e.g. distrobox/container USB
# passthrough holding the handle, or another process claiming it), retrying
# every packet of every frame floods the log with "Resource busy" warnings.
# After this many consecutive *frames* fail with EBUSY, stop hammering the
# device for a while and emit a single warning instead of one per packet.
_OLED_BUSY_FAIL_THRESHOLD = 3
_OLED_BUSY_SUSPEND_S = 60.0

# How long to wait for a SET_REPORT to be acknowledged (issue #197). pyusb's
# default is a full second, and the wired GameDAC never acknowledges its screen
# writes at all: five attempts at one second each spent five seconds per strip
# on a panel that had already drawn it. A report this panel accepts comes back
# in single-digit milliseconds; past this, waiting longer buys nothing.
_OLED_SEND_TIMEOUT_MS = 250

# What to wait once a panel has shown it does not acknowledge at all (#196).
# The 250 ms above is spent in full on every strip of every frame on such a
# device, and a 128 px panel goes out as two strips: the right half is drawn a
# quarter of a second after the left one. Nobody sees that on a static screen,
# but on anything scrolling the two halves visibly disagree — which is what the
# reporter was left with once both halves finally drew.
#
# A report this panel accepts comes back in single-digit milliseconds, so this
# is still several times the observed round trip; it only stops the wait for an
# acknowledgement that is never coming. Both strips then go out inside ~40 ms.
_OLED_SEND_TIMEOUT_UNACKED_MS = 20

# How many unacknowledged writes in a row before believing it of the device
# rather than of the moment. Two is one whole frame on a 128 px panel: a single
# lost acknowledgement under load is not a silent device, but a frame where
# every strip went unanswered is.
_OLED_UNACKED_STREAK = 2

_BURN_IN_INTERVAL_S = 60.0

# A frame byte-identical to the last one the panel accepted is not sent again
# (the refresh loop used to repaint the same picture every 5 s, ~60 ms of CPU
# each). It is still resent after this long, so a panel that lost its picture
# without telling us (firmware blank, glitch) is repainted:
#  - 60 s on keepalive devices (Nova Pro family): their firmware puts the panel
#    to sleep after about a minute without host traffic (#31); the brightness
#    keepalive is still written every cycle, this makes the picture follow the
#    same cadence as the burn-in shift.
#  - 300 s elsewhere: pure safety net, nothing is known to need it.
_FRAME_RESEND_KEEPALIVE_S = 60.0
_FRAME_RESEND_SAFETY_S = 300.0

# An idle scroll thread (nothing overflows, or marquee off) sleeps this long
# between looks at the settings. It is woken at once by its reset event on a
# settings change (refresh) or a text change (update_display), and by stop();
# this is only the fallback, one refresh cycle.
_SCROLL_IDLE_RECHECK_S = 5.0

# While the session is locked or idle the panel stays dark, except for this
# long after a settings change from the GUI — so adjusting the screen from a
# remote session, or right before locking, still shows the result.
_AWAY_WAKE_S = 30.0

# Status keys the DAC reports when its wheel (or the headset's) is turned:
# volume, and the ChatMix balance on the same wheel. A dark panel lights up
# on any of them — someone who reaches for the wheel is looking at the screen,
# even with the PC locked while they play on the console plugged into USB-2.
_WHEEL_KEYS = frozenset({'station_volume', 'chat_mix', 'media_mix'})
_BURN_IN_POSITIONS: list[tuple[int, int]] = [
    (0, 0), (1, 0), (1, 1), (0, 1), (-1, 1),
    (-1, 0), (-1, -1), (0, -1), (1, -1),
]

# speed (1–5) → seconds between each 1px scroll step
_SPEED_TO_INTERVAL: dict[int, float] = {
    1: 0.8,
    2: 0.4,
    3: 0.2,
    4: 0.1,
    5: 0.05,
}

logger = logging.getLogger(__name__)


def _compute_wvalue(report_type: int, report_id: int) -> int:
    """Return the HID SET_REPORT wValue for a given report type and id.

    wValue = (report_type << 8) | (report_id & 0xFF) per USB HID spec §7.2.
    Extracted as a pure helper so it can be unit-tested without USB hardware.
    """
    return (report_type << 8) | (report_id & 0xFF)


class OledManager:
    def __init__(self, core: CoreEngine) -> None:
        if not PIL_AVAILABLE:
            # Turns the module-import-time crash this class used to cause
            # (PKG-1) into a normal exception at construction time instead.
            # CoreEngine's own try/except around `OledManager(self)` already
            # catches this and logs "OLED display disabled" — the same path
            # used for a refused USB interface or a missing font — so a
            # headset that does have a screen simply loses the OLED feature
            # instead of taking the whole daemon down with it.
            # system_deps_checker._build_checks() already carries a DEGRADED
            # "PIL / Pillow (python module)" entry with the per-distro
            # install command; `asm-daemon --verify-setup` surfaces it now
            # that this module can actually finish importing without Pillow.
            raise RuntimeError(
                "Pillow (PIL) is not installed — OLED display support is "
                "unavailable. Install your distro's python3-pillow package "
                "(or `pip install pillow`)."
            )
        self._core = core

        # Resolve per-device OLED transport parameters from the device YAML.
        # Fall back to the former hard-coded Wireless values so devices without
        # an ``oled:`` section keep identical byte-for-byte behaviour.
        oled_cfg = core.device_config.oled if core.device_config is not None else None
        self._oled_interface: int = oled_cfg.interface if oled_cfg is not None else _OLED_INTERFACE_DEFAULT
        self._oled_wvalue: int = oled_cfg.wvalue if oled_cfg is not None else _OLED_WVALUE_DEFAULT
        _report_id: int = oled_cfg.report_id if oled_cfg is not None else _OLED_REPORT_ID_DEFAULT
        _width: int = oled_cfg.width if oled_cfg is not None else _OLED_WIDTH_DEFAULT
        _height: int = oled_cfg.height if oled_cfg is not None else _OLED_HEIGHT_DEFAULT

        self._oled_report_id: int = _report_id
        # Derive the frame report type from the high byte of the YAML wvalue
        # (0x0300 → 0x03 Feature; 0x0200 → 0x02 Output).  The actual wValue
        # passed to ctrl_transfer is recomputed per-packet in _send_oled_packet.
        self._oled_frame_report_type: int = (self._oled_wvalue >> 8) & 0xFF
        self._reload_on_exit: bool = bool(oled_cfg is not None and oled_cfg.reload_on_exit)
        # See OledConfig.keepalive (#433). Without it, the screen is handed
        # back once when ASM lets go of it, and the brightness is written only
        # when it changes.
        self._keepalive: bool = oled_cfg.keepalive if oled_cfg is not None else True
        self._handed_back: bool = False
        self._brightness_sent: int | None = None
        # Last frame (cropped bytes) the panel accepted, and when; None forces
        # the next frame out. See _invalidate_frame().
        self._last_frame: bytes | None = None
        self._last_frame_at: float = 0.0
        # Scroll-relevant content of the last render, to wake the marquee
        # threads when it changes.
        self._scroll_key: tuple | None = None

        if oled_cfg is not None and oled_cfg.protocol == 'siberia_840':
            self._protocol = SiberiaOledProtocol(
                report_id=_report_id, width=_width, height=_height,
                frame_report_size=oled_cfg.frame_report_size,
                control_report_size=oled_cfg.control_report_size,
                min_brightness=oled_cfg.min_brightness,
                packing=oled_cfg.packing,
            )
        elif oled_cfg is not None:
            self._protocol = OledProtocol(
                report_id=_report_id, width=_width, height=_height,
                frame_report_size=oled_cfg.frame_report_size,
                control_report_size=oled_cfg.control_report_size,
                min_brightness=oled_cfg.min_brightness,
                transpose=oled_cfg.transpose,
                y_offset=oled_cfg.y_offset,
            )
        else:
            self._protocol = OledProtocol(report_id=_report_id, width=_width, height=_height)
        self._renderer = OledRenderer(_width, _height)
        self._weather = WeatherService()
        self._stop_event = threading.Event()
        self._reset_scroll_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._scroll_thread: threading.Thread | None = None
        self._image_lock = threading.Lock()
        self._current_image: Image.Image | None = None
        self._blink = False
        self._last_update_time: float = 0.0
        self._screen_off: bool = False
        self._scroll_offset: int = 0
        self._eq_scroll_offset: int = 0
        self._eq_reset_event = threading.Event()
        self._eq_scroll_thread: threading.Thread | None = None
        # Channel whose EQ the "eq" line shows: the one being listened to.
        self._eq_channel: str = "game"
        self._profile_scroll_offset: int = 0
        self._profile_reset_event = threading.Event()
        self._profile_scroll_thread: threading.Thread | None = None
        self._last_render_params: dict = {}
        self._header_h: int = 0
        self._burn_in_step: int = 0
        self._burn_in_x: int = 0
        self._burn_in_y: int = 0
        self._burn_in_last: float = 0.0
        self._splash_until: float = 0.0
        self._eq_chat_scroll_offset: int = 0
        self._eq_chat_reset_event = threading.Event()
        self._eq_chat_scroll_thread: threading.Thread | None = None
        self._media_scroll_offset: int = 0
        self._media_reset_event = threading.Event()
        self._media_scroll_thread: threading.Thread | None = None
        self._session = DesktopSession()
        self._now_playing: str = ""
        # True while the panel is dark because nobody is at the desktop, as
        # opposed to the fixed timeout: only this one lights up on its own.
        self._off_for_away: bool = False
        # Last wheel value seen per key. The first report of a key only
        # records it: it is the initial read after start or re-attach, not
        # a hand on the wheel.
        self._wheel_seen: dict[str, object] = {}
        self._wake_pending = threading.Event()

        # When the screen was last taken with the protocol's preamble
        # (Siberia 840: custom write mode + offset); 0 = handed back.
        self._preamble_lock = threading.Lock()
        self._preamble_at: float = 0.0

        # How long to wait for a SET_REPORT acknowledgement, and how many writes
        # in a row have gone unacknowledged (issue #196). Starts optimistic and
        # drops to _OLED_SEND_TIMEOUT_UNACKED_MS once this device has shown it
        # never acknowledges; a single acknowledged write puts it back.
        self._send_timeout_ms: int = _OLED_SEND_TIMEOUT_MS
        self._unacked_streak: int = 0

        # OLED USB circuit breaker state (issue #100).
        self._frame_fail_streak: int = 0
        self._suspend_until: float = 0.0
        self._last_send_errno: int | None = None
        # Tracked purely to reset the breaker if the same manager instance
        # ever outlives a device re-attach (belt-and-suspenders: today
        # CoreEngine always builds a fresh OledManager on re-attach, which
        # already resets these via __init__).
        self._last_usb_device_id: int | None = (
            id(core.usb_device) if core.usb_device is not None else None
        )

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._reset_scroll_event.clear()
        self._last_update_time = datetime.now().timestamp()
        self._screen_off = False
        self._scroll_offset = 0
        self._thread = threading.Thread(
            target=self._refresh_loop,
            name="OledRefresh",
            daemon=True,
        )
        self._scroll_thread = threading.Thread(
            target=self._scroll_loop,
            name="OledScroll",
            daemon=True,
        )
        self._eq_scroll_thread = threading.Thread(
            target=self._eq_scroll_loop,
            name="OledEqScroll",
            daemon=True,
        )
        self._profile_scroll_thread = threading.Thread(
            target=self._profile_scroll_loop,
            name="OledProfileScroll",
            daemon=True,
        )
        self._eq_chat_scroll_thread = threading.Thread(
            target=self._eq_chat_scroll_loop,
            name="OledEqChatScroll",
            daemon=True,
        )
        self._media_scroll_thread = threading.Thread(
            target=self._media_scroll_loop,
            name="OledMediaScroll",
            daemon=True,
        )
        self._thread.start()
        self._scroll_thread.start()
        self._eq_scroll_thread.start()
        self._profile_scroll_thread.start()
        self._eq_chat_scroll_thread.start()
        self._media_scroll_thread.start()
        self.set_brightness(self._core.general_settings.oled_brightness)
        self._show_splash()
        logger.info("OledManager started (interval=%.1fs)", _REFRESH_INTERVAL_S)

    def _show_splash(self) -> None:
        """Draw the ASM splash — unless the user asked for the DAC's own UI.

        Custom Display off means "keep the screen the DAC's". The splash is our
        content, and it does more than flash a logo: it sets `_splash_until`,
        and the refresh loop sleeps until that expires, so for
        `_SPLASH_DURATION_S` nothing sends the return-to-UI packet that hands
        the panel back to the firmware. The DAC sits frozen on our logo every
        time the daemon starts, the GUI opens, or the tray icon is clicked —
        which is what "it seems to hang" means when Custom Display is off.
        Reported on Discord by Messiah Complex on a Nova Pro Wired DAC.
        """
        if not self._core.general_settings.oled_custom_display:
            return
        self._splash_until = datetime.now().timestamp() + _SPLASH_DURATION_S
        frame = self._renderer.render_splash_image()
        packets = self._protocol.build_frame_packets(
            frame, self._protocol.DISPLAY_WIDTH, self._protocol.DISPLAY_HEIGHT
        )
        self._take_screen()
        for packet in packets:
            self._send_oled_packet(packet)
        self._invalidate_frame()

    def _invalidate_frame(self) -> None:
        """Forget the last sent frame: the next one goes out whatever it is.

        Called whenever the panel's content is no longer what we last sent, or
        we cannot tell: screen handed back or blanked, splash, screen back on,
        failed send, device re-attached.
        """
        self._last_frame = None

    def set_brightness(self, level: int) -> None:
        packet = self._protocol.build_brightness_packet(level)
        self._send_oled_packet(packet, control=True)
        self._brightness_sent = level

    def _keep_brightness(self, level: int) -> None:
        """The refresh loop's brightness write: every cycle where the panel
        needs it kept awake, otherwise only when the level changed (#433)."""
        if self._keepalive or level != self._brightness_sent:
            self.set_brightness(level)

    def _go_dark(self) -> None:
        """Turn the panel off: brightness 0, or a black frame where 0 is refused.

        The Nova Elite family's brightness range is 1-10 (its spec); a 0 is
        out of range, and out-of-range writes are dropped without an error, so
        the panel would simply stay lit. Drawing black takes the screen from
        the firmware UI, which is what waking hands back.
        """
        if self._protocol.can_go_dark:
            self._send_oled_packet(self._protocol.build_brightness_packet(0), control=True)
            self._invalidate_frame()
            return
        self._take_screen()
        for packet in self._protocol.build_blank_frame_packets():
            self._send_oled_packet(packet)
        self._invalidate_frame()

    def _take_screen(self) -> None:
        """Send the protocol's preamble before a frame, when it is due."""
        self._handed_back = False
        preamble = self._protocol.build_preamble_packets()
        if not preamble:
            return
        refresh = getattr(self._protocol, 'PREAMBLE_REFRESH_S', 0.0)
        gap = getattr(self._protocol, 'PREAMBLE_GAP_S', 0.0)
        with self._preamble_lock:
            now = time.monotonic()
            if self._preamble_at and now - self._preamble_at < refresh:
                return
            for packet in preamble:
                self._send_oled_packet(packet, control=True)
                time.sleep(gap)
            self._preamble_at = time.monotonic()

    def _hand_back_screen(self) -> None:
        self._send_oled_packet(self._protocol.build_return_to_ui_packet(), control=True)
        self._handed_back = True
        self._invalidate_frame()
        with self._preamble_lock:
            self._preamble_at = 0.0

    def set_custom_display(self, enabled: bool) -> None:
        if not enabled:
            self._hand_back_screen()
        else:
            self._reset_scroll()
            self.update_display(activity=True)

    def refresh(self) -> None:
        """Re-render the custom display now so a settings change takes effect live.

        Which elements are shown, their fonts, scroll speed, the weather — all
        of it used to require flipping the Custom Display toggle off and on to
        appear, because SetSetting only persisted the value (#172). Calling this
        after a change redraws from the current settings immediately.

        No-op while the DAC shows its own UI (Custom Display disabled): there is
        nothing of ours on screen, and drawing a frame would wrongly take the
        screen back over.
        """
        if not self._core.general_settings.oled_custom_display:
            return
        self._reset_scroll()
        self.update_display(activity=True)

    def invalidate_weather_cache(self) -> None:
        self._weather.invalidate()

    def stop(self) -> None:
        was_running = self._thread is not None
        self._stop_event.set()
        # The marquee threads sleep on these events: wake them to see the stop.
        for ev in (self._reset_scroll_event, self._eq_reset_event,
                   self._profile_reset_event, self._eq_chat_reset_event,
                   self._media_reset_event):
            ev.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        if self._scroll_thread is not None:
            self._scroll_thread.join(timeout=2.0)
            self._scroll_thread = None
        if self._eq_scroll_thread is not None:
            self._eq_scroll_thread.join(timeout=2.0)
            self._eq_scroll_thread = None
        if self._profile_scroll_thread is not None:
            self._profile_scroll_thread.join(timeout=2.0)
            self._profile_scroll_thread = None
        if self._eq_chat_scroll_thread is not None:
            self._eq_chat_scroll_thread.join(timeout=2.0)
            self._eq_chat_scroll_thread = None
        if self._media_scroll_thread is not None:
            self._media_scroll_thread.join(timeout=2.0)
            self._media_scroll_thread = None
        if was_running and self._reload_on_exit:
            # Once the drawing threads are gone, so nothing repaints over it.
            # Without this a restarted ASM meets a DAC still in custom-draw
            # mode (#321).
            try:
                self._hand_back_screen()
            except Exception as e:  # noqa: BLE001 — best effort on the way out
                logger.debug("OLED hand-back on stop failed: %r", e)
        self._session.close()
        logger.info("OledManager stopped")

    def _reset_scroll(self) -> None:
        self._scroll_offset = 0
        self._eq_scroll_offset = 0
        self._profile_scroll_offset = 0
        self._eq_chat_scroll_offset = 0
        self._media_scroll_offset = 0
        self._reset_scroll_event.set()
        self._eq_reset_event.set()
        self._profile_reset_event.set()
        self._eq_chat_reset_event.set()
        self._media_reset_event.set()

    def update_display(self, activity: bool = True) -> None:
        if datetime.now().timestamp() < self._splash_until:
            return
        status = self._core.device_status
        if status is None:
            return

        if activity:
            if self._screen_off:
                self._screen_off = False
                self._off_for_away = False
                self._invalidate_frame()
                self.set_brightness(self._core.general_settings.oled_brightness)
            self._last_update_time = datetime.now().timestamp()

        parsed = parsed_status(status, self._core.device_config)
        # Three states, not two. This used to be a raw string test against
        # ("offline", "paired_offline", ""), which folded two different answers
        # into one: a headset that is *off*, and a device that never reports a
        # power status at all. The empty string is the second one — and on a
        # wired DAC, which has no battery and no power status to give, it meant
        # the screen wrote "Offline" forever. Reported on Discord as "battery
        # just shows offline on my DAC".
        #
        # normalize_power_value() also settles the vocabulary: device YAMLs say
        # 'off' (Nova 5, Nova 7*, Arctis 7+/9/1 Wireless) or 'offline' (Nova Pro
        # Wireless, Elite, Omni). Only 'offline' was listed here, so on an
        # 'off' device a powered-down headset would have kept a frozen
        # percentage on screen — the same half-the-devices mistake as #124. No
        # 'off' device has an OLED today, so this was latent rather than live;
        # it is fixed here because the next one might.
        power_raw = parsed.get("headset_power_status")
        battery = int(parsed.get("headset_battery_charge", -1))
        power = normalize_power_value(power_raw)
        # Kept as a literal: 'cable_charging' is one dialect's word for "on, and
        # on its stand", and normalizing it to ON deliberately loses the detail
        # the charging icon needs.
        charging = (isinstance(power_raw, str)
                    and power_raw.strip().lower() == "cable_charging")
        connected = power is not HeadsetPower.OFF
        # UNKNOWN is not OFF. A device that reports a level but no power status
        # (or one whose status word we have no rule for, like the Elite's
        # 'standby') has a perfectly good reading, and hiding it behind
        # "Offline" throws away the only thing the user asked to see. The home
        # page already draws this distinction; the screen did not.
        has_battery = battery >= 0
        # The spare battery charging in the base station's slot. It sits in the
        # base, so its reading stays good while the headset is off.
        try:
            spare_battery = int(parsed.get("charge_slot_battery_charge", -1))
        except (TypeError, ValueError):
            spare_battery = -1
        # The ANC mode is the headset's: with the headset off the base only
        # remembers the last one, so the row goes rather than show a stale mode.
        anc_raw = parsed.get("noise_cancelling") if connected else None
        anc_mode = anc_raw if isinstance(anc_raw, str) else ""

        device_config = self._core.device_config
        active_profile = profile_manager.active_profile_name() or (
            device_config.name if device_config else "Unknown"
        )

        self._blink = not self._blink
        gs = self._core.general_settings
        # Which channel is being listened to costs a whole pw-dump (~1.5 MB
        # parsed, ~60 ms of CPU) and only the EQ line uses it, and not even
        # that in custom (hardware EQ) mode: skip it when nothing shows it.
        # _eq_channel keeps its last value for when the line comes back.
        if gs.oled_show_eq and not self._hardware_eq_active():
            eq_channel = self._listened_eq_channel()
            if eq_channel != self._eq_channel:
                self._eq_channel = eq_channel
                self._eq_scroll_offset = 0
                self._eq_reset_event.set()
        eq_label, eq_preset = self._displayed_eq(self._eq_channel)

        # 24-hour ("14:05") or 12-hour ("2:05 PM") clock, per user setting.
        if getattr(gs, "oled_time_24h", True):
            time_str = datetime.now().strftime("%H:%M")
        else:
            time_str = datetime.now().strftime("%I:%M %p").lstrip("0")

        # New OLED data sources
        mic_status = str(parsed.get("mic_status", ""))
        hardware_eq = self._hardware_eq_active()
        # The Chat line names a Sonar preset, and in custom mode no Sonar EQ
        # is in the path: hide it rather than show one that does nothing.
        eq_chat_preset = "" if hardware_eq else _active_eq_preset("chat")
        eq_mode = "custom" if hardware_eq else "sonar"

        # Only asked when shown: the MPRIS lookup is a few D-Bus round trips.
        now_playing = self._session.now_playing() if gs.oled_show_media else ""
        if now_playing != self._now_playing:
            self._now_playing = now_playing
            self._media_scroll_offset = 0
            self._media_reset_event.set()

        weather_data: WeatherData | None = None
        if gs.weather_enabled and gs.weather_lat and gs.weather_lon:
            weather_data = self._weather.get(
                gs.weather_lat, gs.weather_lon,
                gs.weather_units, gs.weather_city_display or gs.weather_location,
            )

        self._last_render_params = dict(
            battery_percent=battery,
            charging=charging,
            connected=connected,
            time_str=time_str,
            active_profile=active_profile,
            blink_state=self._blink,
            eq_preset=eq_preset,
            eq_label=eq_label,
            weather=weather_data,
            show_time=gs.oled_show_time,
            # Nothing to say beats saying the wrong thing: a device with no
            # battery to report and no power status simply gets no battery
            # element. "Offline" would be a claim about a connection on a DAC
            # that has no wireless link at all. A headset that is genuinely off
            # still gets it — there, "Offline" is the answer.
            show_battery=gs.oled_show_battery and (has_battery
                                                   or power is HeadsetPower.OFF),
            show_profile=gs.oled_show_profile,
            show_eq=gs.oled_show_eq,
            show_mic_status=gs.oled_show_mic_status,
            show_sonar_mode=gs.oled_show_sonar_mode,
            show_eq_chat=gs.oled_show_eq_chat,
            show_weather_city=gs.oled_show_weather_city,
            mic_status=mic_status,
            eq_mode=eq_mode,
            eq_chat_preset=eq_chat_preset,
            show_media=gs.oled_show_media,
            now_playing=now_playing,
            show_spare_battery=getattr(gs, "oled_show_spare_battery", False),
            spare_battery_percent=spare_battery,
            show_anc=getattr(gs, "oled_show_anc", False),
            anc_mode=anc_mode,
            display_order=gs.oled_display_order,
            font_sizes={
                'time':         gs.oled_font_time,
                'battery':      gs.oled_font_battery,
                'mic':          gs.oled_font_mic,
                'profile':      gs.oled_font_profile,
                'eq':           gs.oled_font_eq,
                'eq_chat':      gs.oled_font_eq_chat,
                'media':        gs.oled_font_media,
                'spare_battery': getattr(gs, "oled_font_spare_battery", 10),
                'anc':          getattr(gs, "oled_font_anc", 10),
                'sonar_mode':   gs.oled_font_sonar_mode,
                'weather_temp': gs.oled_font_weather_temp,
            },
        )
        image, header_h = self._renderer.render_status_image(
            **self._last_render_params,
            eq_scroll_offset=self._eq_scroll_offset,
            profile_scroll_offset=self._profile_scroll_offset,
            eq_chat_scroll_offset=self._eq_chat_scroll_offset,
            media_scroll_offset=self._media_scroll_offset,
        )

        with self._image_lock:
            self._current_image = image
            self._header_h = header_h

        self._wake_scroll_threads(
            active_profile, eq_label, eq_preset, eq_chat_preset,
            getattr(image, "height", 0))

        # On activity (user interaction), reset scroll and send immediately
        if activity:
            self._reset_scroll()

        self._send_current_frame()

    def _wake_scroll_threads(self, profile: str, eq_label: str, eq_preset: str,
                             eq_chat: str, image_h: int) -> None:
        """Wake the marquee threads whose text just changed.

        Idle marquee threads sleep until woken (see _scroll_wait_on); a text
        that becomes too long for the panel has to tell them. The media line
        has its own signal in update_display.
        """
        key = (profile, eq_label, eq_preset, eq_chat, image_h)
        old = self._scroll_key
        self._scroll_key = key
        if old is None or old == key:
            return
        if old[0] != profile:
            self._profile_reset_event.set()
        if old[1:3] != key[1:3]:
            self._eq_reset_event.set()
        if old[3] != eq_chat:
            self._eq_chat_reset_event.set()
        if old[4] != image_h:
            self._reset_scroll_event.set()

    def _check_usb_device_reattached(self) -> None:
        """Reset the circuit breaker if the underlying USB device object changed.

        CoreEngine always builds a fresh OledManager on re-attach today (its
        instance attributes already start at zero), but this guard keeps the
        breaker correct even if that ever changes, without touching core.py.
        """
        current = self._core.usb_device
        current_id = id(current) if current is not None else None
        if current_id != self._last_usb_device_id:
            self._last_usb_device_id = current_id
            self._frame_fail_streak = 0
            self._suspend_until = 0.0
            self._invalidate_frame()

    def _send_current_frame(self) -> None:
        if self._off_for_away:
            # Dark on purpose: the marquee threads keep ticking, the panel
            # does not need their frames.
            return
        self._check_usb_device_reattached()

        now = datetime.now().timestamp()
        if now < self._suspend_until:
            # Circuit breaker open: interface is known busy, don't hammer it.
            logger.debug("OLED frame skipped: suspended until %.0f (interface busy)", self._suspend_until)
            return

        with self._image_lock:
            if self._current_image is None:
                return
            frame = self._renderer.crop_frame(
                self._current_image, self._scroll_offset + self._burn_in_y,
                self._header_h, self._burn_in_x,
            )
        # Taking the screen may send the protocol's preamble (Siberia 840, on
        # its own refresh period): that is a keepalive, and it redraws the
        # panel, so a preamble that went out forces the frame out with it.
        preamble_before = self._preamble_at
        self._take_screen()
        if self._preamble_at != preamble_before:
            self._invalidate_frame()

        # Identical to what the panel already shows: nothing to send (the
        # periodic refresh used to repaint the same picture every 5 s).
        # Resent anyway once the safety-net age is reached.
        resend_after = (_FRAME_RESEND_KEEPALIVE_S if self._keepalive
                        else _FRAME_RESEND_SAFETY_S)
        if (self._last_frame is not None and frame == self._last_frame
                and time.monotonic() - self._last_frame_at < resend_after):
            return

        packets = self._protocol.build_frame_packets(
            frame, self._protocol.DISPLAY_WIDTH, self._protocol.DISPLAY_HEIGHT
        )

        # Every strip is sent, even after one fails (issue #197). A frame is
        # split into strips of at most 64 px, each its own SET_REPORT; giving
        # up at the first failure meant the right half of a 128 px panel was
        # never sent at all, and the DAC kept whatever it had drawn there.
        # On the wired GameDAC that happened on every single frame, because it
        # executes screen writes without ever acknowledging them.
        frame_ok = True
        for packet in packets:
            if not self._send_oled_packet(packet):
                frame_ok = False

        if frame_ok:
            self._frame_fail_streak = 0
            self._last_frame = bytes(frame)
            self._last_frame_at = time.monotonic()
            return

        # The panel may hold half a frame: whatever comes next goes out whole.
        self._invalidate_frame()

        if self._last_send_errno == errno.EBUSY:
            self._frame_fail_streak += 1
        else:
            # Not the EBUSY spam scenario this breaker targets — don't count
            # it towards the busy-streak.
            self._frame_fail_streak = 0

        if self._frame_fail_streak >= _OLED_BUSY_FAIL_THRESHOLD:
            self._suspend_until = now + _OLED_BUSY_SUSPEND_S
            self._frame_fail_streak = 0
            logger.warning(
                "OLED suspended for 60s: interface busy — likely another "
                "process or container USB passthrough"
            )

    def _on_write_acknowledged(self) -> None:
        """A write came back. Wait properly for the next one."""
        self._unacked_streak = 0
        if self._send_timeout_ms != _OLED_SEND_TIMEOUT_MS:
            logger.info(
                "OLED: the panel acknowledged a write — waiting %d ms again",
                _OLED_SEND_TIMEOUT_MS,
            )
            self._send_timeout_ms = _OLED_SEND_TIMEOUT_MS

    def _on_write_unacknowledged(self) -> None:
        """A write drew but never came back. Stop paying for the answer.

        The wired GameDAC executes screen writes without acknowledging them, so
        every strip costs the whole timeout even though the pixels are already
        lit. On a 128 px panel that is two strips, and the second one lands a
        quarter of a second after the first — invisible on a static screen,
        plainly visible on anything that scrolls (issue #196).

        Once a full frame has gone unanswered, waiting is no longer buying
        information about this device, so drop to a timeout that only covers the
        round trip a working panel actually takes. It is not permanent: an
        acknowledged write restores the patient one, so a device that goes quiet
        under load rather than by design gets its margin back.
        """
        self._unacked_streak += 1
        if (self._unacked_streak < _OLED_UNACKED_STREAK
                or self._send_timeout_ms == _OLED_SEND_TIMEOUT_UNACKED_MS):
            return
        logger.info(
            "OLED: %d writes in a row drew without acknowledging — dropping the "
            "send timeout to %d ms so both halves of the panel land together",
            self._unacked_streak, _OLED_SEND_TIMEOUT_UNACKED_MS,
        )
        self._send_timeout_ms = _OLED_SEND_TIMEOUT_UNACKED_MS

    def _send_oled_packet(self, packet: list[int], *, control: bool = False) -> bool:
        """Send one HID SET_REPORT packet to the OLED controller.

        Args:
            packet:  Raw byte list (first byte is the report id).
            control: True for brightness/return-to-ui (Output report, type 0x02);
                     False (default) for image frames (Feature report, type 0x03).
                     The distinction is required by the Wired GameDAC Gen 2 firmware
                     (issue #76, derived from ggoled reference implementation).

        Returns:
            True if the device accepted the packet, False if all retries
            were exhausted (or the device was gone). Callers that send a
            whole frame worth of packets are responsible for deciding what
            to log/suspend at the frame level (issue #100) — this method
            only logs at DEBUG to avoid per-packet spam.
        """
        # wValue = (report_type << 8) | report_id — correct HID SET_REPORT semantics.
        report_type = _OLED_REPORT_TYPE_OUTPUT if control else self._oled_frame_report_type
        wvalue = _compute_wvalue(report_type, self._oled_report_id)

        bmRequestType = usb.util.build_request_type(
            direction=usb.util.CTRL_OUT,
            type=usb.util.CTRL_TYPE_CLASS,
            recipient=usb.util.CTRL_RECIPIENT_INTERFACE,
        )

        _MAX_ATTEMPTS = 5
        last_err: usb.core.USBError | None = None
        for attempt in range(_MAX_ATTEMPTS):
            with self._core._usb_write_lock:
                usb_device = self._core.usb_device
                if usb_device is None:
                    # No device to talk to (mid-disconnect) — not the EBUSY
                    # scenario the breaker targets, so clear any stale errno.
                    self._last_send_errno = None
                    return False
                try:
                    from arctis_sound_manager.core import _active_hidraw
                    hidraw = _active_hidraw(self._core)
                    if hidraw is not None:
                        # Same report, through the kernel's HID driver.
                        if report_type == _OLED_REPORT_TYPE_FEATURE:
                            hidraw.send_feature(self._oled_interface, packet)
                        else:
                            hidraw.write_output(self._oled_interface, packet)
                    else:
                        usb_device.ctrl_transfer(
                            bmRequestType, 0x09,
                            wvalue, self._oled_interface,
                            packet,
                            timeout=self._send_timeout_ms,
                        )
                    self._on_write_acknowledged()
                    return True
                except usb.core.USBError as e:
                    last_err = e
                    if e.errno == errno.ETIMEDOUT:
                        # The wired GameDAC draws the strip and never sends the
                        # acknowledgement back (issue #197). An unacknowledged
                        # report is not an unexecuted one: resending it would
                        # redraw pixels that are already lit, and each retry
                        # costs another full timeout. Treat it as delivered.
                        logger.debug(
                            "OLED write not acknowledged (errno 110) — "
                            "treating as sent, the panel draws it anyway"
                        )
                        self._on_write_unacknowledged()
                        return True
            # Back-off outside the lock so other USB users are not blocked.
            if attempt + 1 < _MAX_ATTEMPTS:
                time.sleep(min((attempt + 1) ** 2, 50) / 1000.0)

        self._last_send_errno = getattr(last_err, "errno", None)
        logger.debug("OLED USB error after %d attempts: %s", _MAX_ATTEMPTS, last_err)
        return False

    def _advance_burn_in(self) -> None:
        now = datetime.now().timestamp()
        if now - self._burn_in_last >= _BURN_IN_INTERVAL_S:
            self._burn_in_step = (self._burn_in_step + 1) % len(_BURN_IN_POSITIONS)
            self._burn_in_x, self._burn_in_y = _BURN_IN_POSITIONS[self._burn_in_step]
            self._burn_in_last = now

    def _refresh_loop(self) -> None:
        while not self._stop_event.is_set():
            remaining_splash = self._splash_until - datetime.now().timestamp()
            if remaining_splash > 0:
                self._stop_event.wait(timeout=remaining_splash + 0.05)
                continue
            self._stop_event.wait(timeout=_REFRESH_INTERVAL_S)
            if self._stop_event.is_set():
                break
            try:
                self._advance_burn_in()
                gs = self._core.general_settings
                if self._apply_away(gs):
                    continue
                timeout = gs.oled_screen_timeout
                if timeout > 0 and not self._screen_off and not gs.oled_custom_display:
                    elapsed = datetime.now().timestamp() - self._last_update_time
                    if elapsed >= timeout:
                        self._screen_off = True
                        self._go_dark()
                        continue

                if not self._screen_off:
                    if not gs.oled_custom_display:
                        # Every cycle only where the firmware needs it (Nova
                        # Pro); elsewhere once, after ASM drew (#433).
                        if self._keepalive or not self._handed_back:
                            self._hand_back_screen()
                        # timeout=0 means "never sleep": re-assert brightness every cycle
                        # to prevent the DAC firmware's own ~60s screen-off from firing.
                        if timeout == 0:
                            self._keep_brightness(gs.oled_brightness)
                    else:
                        self.update_display(activity=False)
                        self._keep_brightness(gs.oled_brightness)
            except Exception as e:
                logger.warning("OLED refresh error: %s", e)

    def _apply_away(self, gs) -> bool:
        """Dark panel while nobody is at the desktop. True = skip this tick.

        The fixed timeout only ever counts from the last settings change, so
        with Custom Display on — where it does not apply at all — the panel
        drew the same header all night, and burn-in on this base station is
        the complaint owners raise first. A locked or idle session is a far
        better answer to "is anyone looking" than any timer.
        """
        away = gs.oled_off_when_away and self._session.user_away()
        if not away:
            if self._off_for_away:
                logger.info("OLED: user is back — screen on")
                self._off_for_away = False
                self._screen_off = False
                self._last_update_time = datetime.now().timestamp()
                self._invalidate_frame()
                self.set_brightness(gs.oled_brightness)
                self._reset_scroll()
            return False
        if self._screen_off:
            return True
        if datetime.now().timestamp() - self._last_update_time < _AWAY_WAKE_S:
            return False
        logger.info("OLED: session locked or idle — screen off")
        self._screen_off = True
        self._off_for_away = True
        self._go_dark()
        return True

    def on_status_changed(self, key: str, value: object) -> None:
        """Wheel turned → light the panel back up. Called on the USB listen loop."""
        if key not in _WHEEL_KEYS:
            return
        first = key not in self._wheel_seen
        self._wheel_seen[key] = value
        if first:
            return
        self._last_update_time = datetime.now().timestamp()
        if not self._screen_off or self._wake_pending.is_set():
            return
        # Waking redraws, which asks MPRIS for the current track: keep that
        # off the listen loop, it must not stall the next wheel report.
        self._wake_pending.set()
        threading.Thread(target=self._wake, name="OledWake", daemon=True).start()

    def _wake(self) -> None:
        try:
            if not self._screen_off:
                return
            logger.info("OLED: wheel turned — screen on")
            gs = self._core.general_settings
            self._screen_off = False
            self._off_for_away = False
            self._last_update_time = datetime.now().timestamp()
            self._invalidate_frame()
            self.set_brightness(gs.oled_brightness)
            if gs.oled_custom_display:
                self._reset_scroll()
                self.update_display(activity=False)
            else:
                self._hand_back_screen()
        except Exception as e:
            logger.warning("OLED wake error: %s", e)
        finally:
            self._wake_pending.clear()

    def _listened_eq_channel(self) -> str:
        """The channel being listened to, i.e. the one an app plays into.

        Sticky: the current channel stays while it still plays, and also when
        nothing plays at all (the screen keeps showing the last one heard
        rather than flipping back to Game on every pause).

        Chat never wins over another channel: a Discord call stays open while
        the game is what is actually being listened to.
        """
        # Display only: the daemon watchdog dumps the graph every 5 s too, so
        # reuse its snapshot when it is fresh enough (ASM's own graph changes
        # drop it) instead of spawning a second pw-dump.
        playing = playing_channels(max_age=_PLAYING_SNAPSHOT_MAX_AGE_S)
        if playing and playing != {"chat"}:
            playing = playing - {"chat"}
        if not playing or self._eq_channel in playing:
            return self._eq_channel
        return next(ch for ch in _EQ_CHANNEL_PRIORITY if ch in playing)

    def _hardware_eq_active(self) -> bool:
        """True when the headset's own EQ is what plays (custom mode)."""
        core = self._core
        return core.has_hardware_eq() and not core._read_eq_mode_is_sonar()

    def _displayed_eq(self, channel: str) -> tuple[str, str]:
        """Label and name for the EQ line.

        In custom mode the loopbacks bypass Sonar and the curve plays on the
        headset itself, but the line kept naming the channel's Sonar preset,
        so the screen showed an EQ that was not in the path (#330). The
        on-device EQ is one curve for every channel, stored in the "Custom"
        slot.
        """
        if self._hardware_eq_active():
            return "EQ", "Custom"
        return channel.capitalize(), _active_eq_preset(channel)

    def _update_scroll_frame(self) -> None:
        """Re-render _current_image with current eq/profile scroll offsets and send it."""
        params = self._last_render_params
        if not params:
            return
        image, header_h = self._renderer.render_status_image(
            **params,
            eq_scroll_offset=self._eq_scroll_offset,
            profile_scroll_offset=self._profile_scroll_offset,
            eq_chat_scroll_offset=self._eq_chat_scroll_offset,
            media_scroll_offset=self._media_scroll_offset,
        )
        with self._image_lock:
            self._current_image = image
            self._header_h = header_h
        self._send_current_frame()

    def _wait_on(self, event: threading.Event, seconds: float) -> bool:
        """Block on `event` for up to `seconds`: no polling.

        stop() sets every reset event, so a stop wakes the sleeper at once.
        True = stop or reset requested, False = the time elapsed.
        """
        if self._stop_event.is_set():
            return True
        event.wait(seconds)
        return self._stop_event.is_set() or event.is_set()

    def _eq_scroll_wait(self, seconds: float) -> bool:
        """Sleep up to `seconds`; True as soon as stop or a reset is requested."""
        return self._wait_on(self._eq_reset_event, seconds)

    def _eq_scroll_loop(self) -> None:
        """Horizontal marquee thread for the EQ name line when it overflows 128px."""
        while not self._stop_event.is_set():
            try:
                self._eq_reset_event.clear()
                self._eq_scroll_offset = 0

                gs = self._core.general_settings
                eq_speed = gs.oled_eq_scroll_speed
                if not gs.oled_show_eq or not gs.oled_custom_display or eq_speed == 0:
                    if self._eq_scroll_wait(_SCROLL_IDLE_RECHECK_S):
                        continue
                    continue

                eq_label, eq_preset = self._displayed_eq(self._eq_channel)
                text_w = self._renderer.measure_eq_text(
                    eq_preset, gs.oled_font_eq, eq_label)
                # Draw origin is x=1; we want the last pixel at x=127 (WIDTH-1).
                # text_w is the full advance → place advance end at x=127 → offset = text_w - 126.
                max_offset = text_w - (self._renderer.WIDTH - 1)
                logger.debug(
                    "EQ scroll: preset=%r font_sz=%d text_w=%d max_offset=%d show_eq=%s custom=%s speed=%d",
                    eq_preset, gs.oled_font_eq, text_w, max_offset,
                    gs.oled_show_eq, gs.oled_custom_display, eq_speed,
                )

                if max_offset <= 0:
                    logger.debug("EQ scroll: text fits, no scroll needed")
                    if self._eq_scroll_wait(_SCROLL_IDLE_RECHECK_S):
                        continue
                    continue

                # Initial pause so the user can read the start of the name
                if self._eq_scroll_wait(_EQ_SCROLL_PAUSE_START_S):
                    continue

                # Scroll left pixel by pixel using the configured speed
                interval = _SPEED_TO_INTERVAL.get(eq_speed, 0.2)
                while self._eq_scroll_offset < max_offset:
                    if self._stop_event.is_set() or self._eq_reset_event.is_set():
                        break
                    self._eq_scroll_offset += 1
                    self._update_scroll_frame()
                    if self._eq_scroll_wait(interval):
                        break
                    interval = _SPEED_TO_INTERVAL.get(gs.oled_eq_scroll_speed, 0.2)
                else:
                    # Reached end — pause 2s then snap back
                    if self._eq_scroll_wait(_EQ_SCROLL_PAUSE_END_S):
                        continue
                    self._eq_scroll_offset = 0
                    self._update_scroll_frame()

            except Exception as e:
                logger.warning("OLED EQ scroll error: %s", e)
                self._stop_event.wait(0.5)

    def _profile_scroll_wait(self, seconds: float) -> bool:
        """Sleep up to `seconds`; True as soon as stop or a reset is requested."""
        return self._wait_on(self._profile_reset_event, seconds)

    def _profile_scroll_loop(self) -> None:
        """Horizontal marquee thread for the Profile name line when it overflows 128px."""
        while not self._stop_event.is_set():
            try:
                self._profile_reset_event.clear()
                self._profile_scroll_offset = 0

                gs = self._core.general_settings
                speed = gs.oled_eq_scroll_speed
                if not gs.oled_show_profile or not gs.oled_custom_display or speed == 0:
                    if self._profile_scroll_wait(_SCROLL_IDLE_RECHECK_S):
                        continue
                    continue

                active_profile = profile_manager.active_profile_name() or (
                    self._core.device_config.name if self._core.device_config else "Unknown"
                )
                text_w = self._renderer.measure_profile_text(active_profile, gs.oled_font_profile)
                max_offset = text_w - (self._renderer.WIDTH - 1)

                if max_offset <= 0:
                    if self._profile_scroll_wait(_SCROLL_IDLE_RECHECK_S):
                        continue
                    continue

                if self._profile_scroll_wait(_EQ_SCROLL_PAUSE_START_S):
                    continue

                interval = _SPEED_TO_INTERVAL.get(speed, 0.2)
                while self._profile_scroll_offset < max_offset:
                    if self._stop_event.is_set() or self._profile_reset_event.is_set():
                        break
                    self._profile_scroll_offset += 1
                    self._update_scroll_frame()
                    if self._profile_scroll_wait(interval):
                        break
                    interval = _SPEED_TO_INTERVAL.get(gs.oled_eq_scroll_speed, 0.2)
                else:
                    if self._profile_scroll_wait(_EQ_SCROLL_PAUSE_END_S):
                        continue
                    self._profile_scroll_offset = 0
                    self._update_scroll_frame()

            except Exception as e:
                logger.warning("OLED Profile scroll error: %s", e)
                self._stop_event.wait(0.5)

    def _scroll_wait(self, seconds: float) -> bool:
        """Sleep up to `seconds`; True as soon as stop or a reset is requested."""
        return self._wait_on(self._reset_scroll_event, seconds)

    def _scroll_loop(self) -> None:
        """Fast scroll thread: advances scroll offset independently of content refresh."""
        while not self._stop_event.is_set():
            try:
                self._reset_scroll_event.clear()
                self._scroll_offset = 0

                gs = self._core.general_settings
                speed = gs.oled_scroll_speed
                if speed == 0 or self._screen_off or not gs.oled_custom_display:
                    if self._scroll_wait(_SCROLL_IDLE_RECHECK_S):
                        continue
                    continue

                with self._image_lock:
                    img = self._current_image
                overflow = (img.height - self._renderer.HEIGHT) if img is not None else 0
                if overflow <= _SCROLL_VERTICAL_DEADZONE_PX:
                    if self._scroll_wait(_SCROLL_IDLE_RECHECK_S):
                        continue
                    continue

                # Pause at top
                if self._scroll_wait(_SCROLL_PAUSE_TOP_S):
                    continue

                # Scroll down pixel by pixel
                interval = _SPEED_TO_INTERVAL.get(self._core.general_settings.oled_scroll_speed, 0.2)
                while self._scroll_offset < overflow:
                    if self._stop_event.is_set() or self._reset_scroll_event.is_set():
                        break
                    self._scroll_offset += 1
                    self._send_current_frame()
                    if self._scroll_wait(interval):
                        break
                    interval = _SPEED_TO_INTERVAL.get(self._core.general_settings.oled_scroll_speed, 0.2)
                else:
                    # Reached bottom naturally — pause then scroll back up
                    if self._scroll_wait(_SCROLL_PAUSE_BOTTOM_S):
                        continue

                    interval = _SPEED_TO_INTERVAL.get(self._core.general_settings.oled_scroll_speed, 0.2)
                    while self._scroll_offset > 0:
                        if self._stop_event.is_set() or self._reset_scroll_event.is_set():
                            break
                        self._scroll_offset -= 1
                        self._send_current_frame()
                        if self._scroll_wait(interval):
                            break
                        interval = _SPEED_TO_INTERVAL.get(self._core.general_settings.oled_scroll_speed, 0.2)

            except Exception as e:
                logger.warning("OLED scroll error: %s", e)
                self._stop_event.wait(0.5)

    def _eq_chat_scroll_wait(self, seconds: float) -> bool:
        """Sleep up to `seconds`; True as soon as stop or a reset is requested."""
        return self._wait_on(self._eq_chat_reset_event, seconds)

    def _eq_chat_scroll_loop(self) -> None:
        """Horizontal marquee thread for the Chat EQ preset name line when it overflows 128px."""
        while not self._stop_event.is_set():
            try:
                self._eq_chat_reset_event.clear()
                self._eq_chat_scroll_offset = 0

                gs = self._core.general_settings
                eq_speed = gs.oled_eq_scroll_speed
                if not gs.oled_show_eq_chat or not gs.oled_custom_display or eq_speed == 0:
                    if self._eq_chat_scroll_wait(_SCROLL_IDLE_RECHECK_S):
                        continue
                    continue

                eq_chat_preset = "" if self._hardware_eq_active() else _active_eq_preset("chat")
                text_w = self._renderer.measure_eq_chat_text(eq_chat_preset, gs.oled_font_eq_chat)
                max_offset = text_w - (self._renderer.WIDTH - 1)

                if max_offset <= 0:
                    if self._eq_chat_scroll_wait(_SCROLL_IDLE_RECHECK_S):
                        continue
                    continue

                if self._eq_chat_scroll_wait(_EQ_SCROLL_PAUSE_START_S):
                    continue

                interval = _SPEED_TO_INTERVAL.get(eq_speed, 0.2)
                while self._eq_chat_scroll_offset < max_offset:
                    if self._stop_event.is_set() or self._eq_chat_reset_event.is_set():
                        break
                    self._eq_chat_scroll_offset += 1
                    self._update_scroll_frame()
                    if self._eq_chat_scroll_wait(interval):
                        break
                    interval = _SPEED_TO_INTERVAL.get(gs.oled_eq_scroll_speed, 0.2)
                else:
                    if self._eq_chat_scroll_wait(_EQ_SCROLL_PAUSE_END_S):
                        continue
                    self._eq_chat_scroll_offset = 0
                    self._update_scroll_frame()

            except Exception as e:
                logger.warning("OLED EQ Chat scroll error: %s", e)
                self._stop_event.wait(0.5)

    def _media_scroll_wait(self, seconds: float) -> bool:
        """Sleep up to `seconds`; True as soon as stop or a reset is requested."""
        return self._wait_on(self._media_reset_event, seconds)

    def _media_scroll_loop(self) -> None:
        """Horizontal marquee thread for the now-playing line when it overflows 128px."""
        while not self._stop_event.is_set():
            try:
                self._media_reset_event.clear()
                self._media_scroll_offset = 0

                gs = self._core.general_settings
                speed = gs.oled_eq_scroll_speed
                now_playing = self._now_playing
                if (not gs.oled_show_media or not gs.oled_custom_display or speed == 0
                        or not now_playing or self._screen_off):
                    if self._media_scroll_wait(_SCROLL_IDLE_RECHECK_S):
                        continue
                    continue

                text_w = self._renderer.measure_media_text(now_playing, gs.oled_font_media)
                max_offset = text_w - (self._renderer.WIDTH - 1)

                if max_offset <= 0:
                    if self._media_scroll_wait(_SCROLL_IDLE_RECHECK_S):
                        continue
                    continue

                if self._media_scroll_wait(_EQ_SCROLL_PAUSE_START_S):
                    continue

                interval = _SPEED_TO_INTERVAL.get(speed, 0.2)
                while self._media_scroll_offset < max_offset:
                    if self._stop_event.is_set() or self._media_reset_event.is_set():
                        break
                    self._media_scroll_offset += 1
                    self._update_scroll_frame()
                    if self._media_scroll_wait(interval):
                        break
                    interval = _SPEED_TO_INTERVAL.get(gs.oled_eq_scroll_speed, 0.2)
                else:
                    if self._media_scroll_wait(_EQ_SCROLL_PAUSE_END_S):
                        continue
                    self._media_scroll_offset = 0
                    self._update_scroll_frame()

            except Exception as e:
                logger.warning("OLED media scroll error: %s", e)
                self._stop_event.wait(0.5)
