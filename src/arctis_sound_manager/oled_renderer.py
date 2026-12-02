# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import math
from functools import lru_cache
from typing import TYPE_CHECKING

from PIL import Image, ImageDraw, ImageFont

if TYPE_CHECKING:
    from arctis_sound_manager.weather_service import WeatherData

_LINE_H = 11
_BAR_H = 9
_FONT_BIG_SIZE = 20
_FONT_MED_SIZE = 16
_FONT_SMALL_SIZE = 10
_ICON_SIZE = 20
_WEATHER_H = _ICON_SIZE + 2

# Scalable faces to fall back on when Pillow cannot size its own default font.
# Any of these is present on a desktop install; the order only decides which
# one wins when several are.
_SYSTEM_FONT_CANDIDATES = (
    "DejaVuSans.ttf",  # let Pillow search its own font paths first
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",   # Debian / Ubuntu
    "/usr/share/fonts/dejavu/DejaVuSans.ttf",            # Fedora
    "/usr/share/fonts/TTF/DejaVuSans.ttf",               # Arch
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/liberation-sans/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
    "/usr/share/fonts/gnu-free/FreeSans.ttf",
)


@lru_cache(maxsize=64)
def _load_font(size: int) -> "ImageFont.FreeTypeFont | ImageFont.ImageFont":
    """Return a font of `size` pixels, whatever Pillow version is installed.

    ``ImageFont.load_default(size=...)`` only exists from Pillow 10.1; Ubuntu
    22.04 and Pop!_OS 22.04 ship 9.0.1, where it raised a TypeError that killed
    the daemon at startup (#154).  The TrueType fallback matters twice over: the
    bitmap font ``load_default()`` returns has no ``getlength()``/``getbbox()``
    before Pillow 9.2 either, and the whole renderer measures text with those.
    """
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        pass
    for candidate in _SYSTEM_FONT_CANDIDATES:
        try:
            return ImageFont.truetype(candidate, size)
        except OSError:
            continue
    # Nothing scalable available: an unsized bitmap font still draws something.
    return ImageFont.load_default()


class OledRenderer:
    WIDTH = 128
    HEIGHT = 64

    def __init__(self, width: int = WIDTH, height: int = HEIGHT) -> None:
        # Instance attributes shadow the class defaults: the Arctis Pro
        # GameDAC's panel is 128x52, not the Nova's 128x64.
        self.WIDTH = width
        self.HEIGHT = height
        # Sized like the others rather than left unsized: the renderer measures
        # this font with getlength(), which the unsized bitmap font lacks before
        # Pillow 9.2 (#154).
        self._font = _load_font(_FONT_SMALL_SIZE)
        self._font_big = _load_font(_FONT_BIG_SIZE)
        self._font_med = _load_font(_FONT_MED_SIZE)

    def _image_to_bytes(self, image: Image.Image) -> bytes:
        mono = image.convert("1")
        return mono.tobytes()

    def _draw_battery_icon(
        self, draw: ImageDraw.ImageDraw, x: int, y: int, percent: int, charging: bool, blink_state: bool = True
    ) -> int:
        body_w, body_h = 8, 12
        tip_w, tip_h = 4, 2
        tip_x = x + (body_w - tip_w) // 2
        body_y = y + tip_h
        # Tip
        draw.rectangle([tip_x, y, tip_x + tip_w - 1, y + tip_h - 1], fill=1)
        # Body outline
        draw.rectangle([x, body_y, x + body_w - 1, body_y + body_h - 1], outline=1, fill=0)
        # Fill from bottom upward
        fill_max = body_h - 4
        fill_h = max(0, int(fill_max * max(0, min(100, percent)) / 100))
        if fill_h > 0:
            fill_bottom = body_y + body_h - 3
            draw.rectangle([x + 2, fill_bottom - fill_h + 1, x + body_w - 3, fill_bottom], fill=1)
        # Charging bolt
        if charging and blink_state:
            cx = x + body_w // 2
            cy = body_y + body_h // 2
            draw.line([(cx + 1, cy - 3), (cx - 1, cy)], fill=1, width=2)
            draw.line([(cx - 1, cy), (cx + 1, cy + 3)], fill=1, width=2)
        return body_w  # total width

    @staticmethod
    def _draw_mic_icon(
        draw: "ImageDraw.ImageDraw", x: int, y: int, size: int = 14, muted: bool = False
    ) -> int:
        """SM58-style handheld mic: filled round ball + tapered handle + cable. Returns width."""
        h = max(8, size)
        w = max(5, h * 65 // 100)
        cx = x + w // 2

        ball_h   = max(4, h * 44 // 100)
        cable_h  = max(1, h *  8 // 100)
        handle_h = h - ball_h - cable_h

        # ── Ball (filled ellipse) ────────────────────────────────────────────
        draw.ellipse([x, y, x + w - 1, y + ball_h - 1], fill=1)

        # Separator arc near bottom of ball (~70 % down)
        sep_y = y + ball_h * 70 // 100
        if sep_y < y + ball_h - 1:
            ry = ball_h / 2.0
            cy_ball = y + ball_h / 2.0
            dy_n = abs(sep_y - cy_ball) / ry
            if dy_n < 1.0:
                sep_hw = int((w / 2.0) * (1.0 - dy_n ** 2) ** 0.5)
                draw.line([(cx - sep_hw, sep_y), (cx + sep_hw, sep_y)], fill=0)

        # Small capsule notch just above the separator (skip when ball < 7 px)
        if ball_h >= 7:
            ind_y = y + ball_h * 42 // 100
            ind_w = max(2, w * 26 // 100)
            draw.rectangle(
                [cx - ind_w // 2, ind_y,
                 cx - ind_w // 2 + ind_w - 1, ind_y],
                fill=0,
            )

        # ── Handle (tapered filled body) ────────────────────────────────────
        for i in range(handle_h):
            t  = i / max(1, handle_h - 1)
            hw = max(2, int(w * (0.52 - t * 0.22)))
            hx = cx - hw // 2
            draw.line([(hx, y + ball_h + i), (hx + hw - 1, y + ball_h + i)], fill=1)

        # Button notch on handle
        if handle_h >= 4:
            btn_y = y + ball_h + max(1, handle_h * 38 // 100)
            btn_w = max(2, w * 22 // 100)
            btn_h = max(1, handle_h * 18 // 100)
            draw.rectangle(
                [cx - btn_w // 2, btn_y,
                 cx - btn_w // 2 + btn_w - 1, btn_y + btn_h - 1],
                fill=0,
            )

        # ── Cable (1-px line at the very bottom) ────────────────────────────
        draw.line([(cx, y + ball_h + handle_h), (cx, y + h - 1)], fill=1)

        # ── Muted: diagonal slash erases icon pixels → visible cut ───────────
        if muted:
            slash_w = max(2, h // 6)
            draw.line([(x + w, y - 1), (x - 1, y + h)], fill=0, width=slash_w)

        return w

    @staticmethod
    def _draw_eq_mode_icon(
        draw: "ImageDraw.ImageDraw", x: int, y: int, eq_mode: str, size: int = 12
    ) -> int:
        """Bold 'S' (Sonar) or 'C' (Custom EQ), no surrounding box.

        Returns the pixel width consumed."""
        letter = "S" if eq_mode == "sonar" else "C"
        font = _load_font(size)
        lw = int(math.ceil(font.getlength(letter)))
        # Fake-bold on the 1-bit panel: stamp the glyph with 1px offsets so the
        # strokes thicken without needing a dedicated bold font file.
        for ox, oy in ((0, 0), (1, 0), (0, 1), (1, 1)):
            draw.text((x + ox, y - 1 + oy), letter, font=font, fill=1)
        return lw + 1

    def _draw_bar(
        self, draw: ImageDraw.ImageDraw, x: int, y: int, width: int, height: int, percent: int
    ) -> None:
        draw.rectangle([x, y, x + width - 1, y + height - 1], outline=1, fill=0)
        fill_w = max(0, int((width - 2) * max(0, min(100, percent)) / 100))
        if fill_w > 0:
            draw.rectangle([x + 1, y + 1, x + fill_w, y + height - 2], fill=1)

    @staticmethod
    def _draw_battery_h(
        draw: "ImageDraw.ImageDraw", x: int, y: int, height: int, percent: int
    ) -> int:
        """Horizontal battery outline filled left to right. Returns its width.

        The headset battery in the top row stands upright; the spare one lies
        on its side, so the two read as different batteries at a glance.
        """
        h = max(5, height)
        w = h * 2
        tip_w = 2
        draw.rectangle([x, y, x + w - 1, y + h - 1], outline=1, fill=0)
        tip_y = y + h // 4
        draw.rectangle([x + w, tip_y, x + w + tip_w - 1, y + h - 1 - h // 4], fill=1)
        fill_w = int((w - 4) * max(0, min(100, percent)) / 100)
        if fill_w > 0:
            draw.rectangle([x + 2, y + 2, x + 1 + fill_w, y + h - 3], fill=1)
        return w + tip_w

    @staticmethod
    def anc_label(anc_mode: str) -> str:
        """Text for the ANC row, '' for a mode the screen has no word for.

        Device files disagree on the middle state's name ('transparent' on the
        Nova Pro, 'transparency' on the Elite); both mean the same switch.
        """
        mode = anc_mode.strip().lower() if isinstance(anc_mode, str) else ""
        if mode == "on":
            return "ANC: On"
        if mode in ("transparent", "transparency"):
            return "ANC: Transparency"
        if mode == "off":
            return "ANC: Off"
        return ""

    @staticmethod
    def spare_battery_text(percent: int) -> str:
        """'--' at level 0, the percentage otherwise.

        The base station answers 0 both for an empty slot and for a flat
        battery in it (no presence flag in 06 b0 or 06 b7), so "0%" would
        claim a battery that may not be there. "--" is true either way; a
        battery that is in the slot charges past 0 within minutes.
        """
        return "--" if percent == 0 else f"{percent}%"

    @classmethod
    def anc_short_label(cls, anc_mode: str) -> str:
        """The ANC text for the narrow space beside the temperature."""
        return {"ANC: On": "ANC on", "ANC: Off": "ANC off",
                "ANC: Transparency": "Transp."}.get(cls.anc_label(anc_mode), "")

    def _weather_side_items(
        self, weather: "WeatherData | None", order: "list[str]",
        show_weather_city: bool, sz_weather_tmp: int,
        spare_percent: int, sz_spare: int, anc_mode: str, sz_anc: int,
    ) -> "list[tuple[str, str, int, int, int]]":
        """Spare battery and ANC placed right of the temperature, or [].

        The weather row is an icon and a temperature on the left and, when the
        city is hidden, nothing on the right. That space takes the spare
        battery and the ANC mode stacked, saving two body rows on a panel that
        is already full. All or nothing: if they do not fit beside the
        temperature (width) or within the row (height), they keep their own
        rows. Items are (kind, text, width, height, top).

        Heights are the glyphs' visible height, not the font size: this face
        leaves 2-3 empty pixels above its digits, and stacking by font size
        threw that space away twice, which is what kept the text small enough
        to be hard to read. *top* is that empty band, to draw the glyph with
        its visible top where the layout put it.
        """
        if weather is None or 'weather' not in order:
            return []
        if show_weather_city and weather.city:
            return []
        items: list[tuple[str, str, int, int, int]] = []
        if spare_percent >= 0:
            font = _load_font(sz_spare)
            text = self.spare_battery_text(spare_percent)
            top, bottom = font.getbbox("0")[1], font.getbbox("0")[3]
            icon_w = self._side_battery_height(bottom - top) * 2 + 2
            w = icon_w + 3 + self._measure_text_pixels(font, text)
            items.append(("spare", text, w, bottom - top, top))
        short = self.anc_short_label(anc_mode)
        if short:
            font = _load_font(sz_anc)
            top, bottom = font.getbbox("A")[1], font.getbbox("A")[3]
            w = self._measure_text_pixels(font, short)
            items.append(("anc", short, w, bottom - top, top))
        if not items:
            return []
        temp_w = int(_load_font(sz_weather_tmp).getlength(f"{weather.temp:g}{weather.unit_label}"))
        left_w = _ICON_SIZE + 4 + temp_w
        if left_w + 4 + max(i[2] for i in items) > self.WIDTH - 1:
            return []
        row_h = max(_ICON_SIZE, sz_weather_tmp)
        if self._side_stack_height(items) > row_h:
            return []
        return items

    _SIDE_GAP = 4

    @classmethod
    def _side_stack_height(cls, items) -> int:
        return sum(i[3] for i in items) + cls._SIDE_GAP * (len(items) - 1)

    @staticmethod
    def _side_battery_height(glyph_h: int) -> int:
        """The lying battery beside the temperature: a little under the digits."""
        return max(5, glyph_h - 2)

    def _draw_weather_icon_id(self, draw: ImageDraw.ImageDraw, x: int, y: int, icon_id: int) -> None:
        s = _ICON_SIZE
        cx, cy = x + s // 2, y + s // 2
        if icon_id == 0:  # sun
            r = 5
            draw.ellipse([cx - r, cy - r, cx + r, cy + r], outline=1)
            for dx, dy in [(0, -(r+4)), (0, r+4), (-(r+4), 0), (r+4, 0),
                           (-(r+3), -(r+3)), (r+3, -(r+3)), (-(r+3), r+3), (r+3, r+3)]:
                draw.line([(cx + dx//2, cy + dy//2), (cx + dx, cy + dy)], fill=1, width=2)
        elif icon_id == 1:  # cloud
            draw.ellipse([x + 2, cy - 2, x + 10, cy + 6], fill=1)
            draw.ellipse([x + 7, cy - 5, x + 17, cy + 5], fill=1)
            draw.rectangle([x + 2, cy + 2, x + 17, y + s - 2], fill=1)
        elif icon_id == 2:  # rain
            draw.ellipse([x + 2, cy - 5, x + 10, cy + 3], fill=1)
            draw.ellipse([x + 8, cy - 8, x + 18, cy + 2], fill=1)
            draw.rectangle([x + 2, cy - 1, x + 18, cy + 4], fill=1)
            for i in range(4):
                px = x + 3 + i * 4
                draw.line([(px, cy + 6), (px - 2, y + s - 1)], fill=1, width=2)
        elif icon_id == 3:  # snow
            draw.line([(cx, y + 1), (cx, y + s - 2)], fill=1, width=2)
            draw.line([(x + 1, cy), (x + s - 2, cy)], fill=1, width=2)
            draw.line([(x + 3, y + 3), (x + s - 4, y + s - 4)], fill=1, width=2)
            draw.line([(x + s - 4, y + 3), (x + 3, y + s - 4)], fill=1, width=2)
            for px, py in [(cx, y + 1), (cx, y + s - 2),
                           (x + 1, cy), (x + s - 2, cy)]:
                draw.ellipse([px - 2, py - 2, px + 2, py + 2], fill=1)
        elif icon_id == 4:  # fog
            for row in [y + 3, y + 7, y + 11, y + 15]:
                draw.rounded_rectangle([x + 1, row, x + s - 2, row + 2], radius=1, fill=1)
        elif icon_id == 5:  # storm
            draw.ellipse([x + 2, cy - 5, x + 10, cy + 3], fill=1)
            draw.ellipse([x + 8, cy - 8, x + 18, cy + 2], fill=1)
            draw.rectangle([x + 2, cy - 1, x + 18, cy + 3], fill=1)
            pts = [(cx + 2, cy + 3), (cx - 3, cy + 9), (cx + 1, cy + 9), (cx - 4, y + s - 1)]
            draw.line(pts, fill=1, width=3)

    _DEFAULT_DISPLAY_ORDER = ['sonar_mode', 'profile', 'eq', 'eq_chat', 'media', 'spare_battery', 'anc', 'weather']

    @staticmethod
    def _measure_text_pixels(font: "ImageFont.FreeTypeFont", text: str) -> int:
        """Return the actual rightmost lit pixel + 1 by rendering on an oversized canvas.

        PIL's getbbox/getlength can under-report the true glyph extent (e.g. the
        'trailing-pixel' of characters like 't' at certain sizes).  Rendering to a
        canvas wider than needed and scanning the result gives the true value.
        """
        estimate = math.ceil(font.getlength(text)) + 32   # +32px safety margin
        h = font.getbbox(text)[3] + 2                     # canvas height = glyph bottom + margin
        img = Image.new("1", (estimate, h), color=0)
        ImageDraw.Draw(img).text((0, 0), text, font=font, fill=1)
        last_x = -1
        for x in range(estimate - 1, -1, -1):
            if any(img.getpixel((x, y)) for y in range(h)):
                last_x = x
                break
        return last_x + 1 if last_x >= 0 else estimate

    def measure_eq_text(self, eq_preset: str, sz_eq: int, eq_label: str = "EQ") -> int:
        """Return pixel width of '<eq_label>: <eq_preset>' at the given font size."""
        font = _load_font(max(7, min(30, sz_eq)))
        return self._measure_text_pixels(font, f"{eq_label}: {eq_preset}")

    def measure_profile_text(self, active_profile: str, sz_profile: int) -> int:
        """Return pixel width of 'Profile: <active_profile>' at the given font size."""
        font = _load_font(max(7, min(30, sz_profile)))
        return self._measure_text_pixels(font, f"Profile: {active_profile}")

    def measure_eq_chat_text(self, eq_chat_preset: str, sz_eq_chat: int) -> int:
        """Return pixel width of 'Chat: <eq_chat_preset>' at the given font size."""
        font = _load_font(max(7, min(30, sz_eq_chat)))
        return self._measure_text_pixels(font, f"Chat: {eq_chat_preset}")

    def measure_media_text(self, now_playing: str, sz_media: int) -> int:
        """Return pixel width of the now-playing line at the given font size."""
        font = _load_font(max(7, min(30, sz_media)))
        return self._measure_text_pixels(font, now_playing)

    def render_status_image(
        self,
        battery_percent: int,
        charging: bool,
        time_str: str,
        active_profile: str,
        connected: bool = True,
        blink_state: bool = True,
        eq_preset: str = "",
        weather: "WeatherData | None" = None,
        show_time: bool = True,
        show_battery: bool = True,
        show_profile: bool = True,
        show_eq: bool = True,
        eq_label: str = "EQ",
        show_mic_status: bool = True,
        show_sonar_mode: bool = True,
        show_eq_chat: bool = False,
        show_weather_city: bool = True,
        mic_status: str = "",
        eq_mode: str = "custom",
        eq_chat_preset: str = "",
        eq_chat_scroll_offset: int = 0,
        show_media: bool = False,
        now_playing: str = "",
        media_scroll_offset: int = 0,
        display_order: "list[str] | None" = None,
        font_sizes: "dict[str, int] | None" = None,
        eq_scroll_offset: int = 0,
        profile_scroll_offset: int = 0,
        show_spare_battery: bool = False,
        spare_battery_percent: int = -1,
        show_anc: bool = False,
        anc_mode: str = "",
    ) -> "tuple[Image.Image, int]":
        """Render all content at natural height.

        Returns (image, header_h) where header_h is the height of the fixed
        top zone (time row + separator bar). The caller must use this value
        to keep the header pinned while scrolling only the body below it.
        """
        order = display_order if display_order is not None else self._DEFAULT_DISPLAY_ORDER
        fs = font_sizes or {}

        sz_time        = max(7, min(30, fs.get('time', _FONT_BIG_SIZE)))
        sz_battery     = max(7, min(30, fs.get('battery', _FONT_MED_SIZE)))
        sz_profile     = max(7, min(30, fs.get('profile', 8)))
        sz_eq          = max(7, min(30, fs.get('eq', 8)))
        sz_weather_tmp = max(7, min(30, fs.get('weather_temp', _FONT_BIG_SIZE)))
        sz_eq_chat    = max(7, min(30, fs.get('eq_chat',      8)))
        sz_sonar_mode = max(7, min(30, fs.get('sonar_mode',    8)))
        sz_media      = max(7, min(30, fs.get('media',         8)))
        sz_spare      = max(7, min(30, fs.get('spare_battery', 10)))
        sz_anc        = max(7, min(30, fs.get('anc',           10)))

        font_time    = _load_font(sz_time)
        font_battery = _load_font(sz_battery)
        font_profile = _load_font(sz_profile)
        font_eq      = _load_font(sz_eq)
        font_wtmp    = _load_font(sz_weather_tmp)
        font_eq_chat  = _load_font(sz_eq_chat)
        font_media    = _load_font(sz_media)
        font_spare    = _load_font(sz_spare)
        font_anc      = _load_font(sz_anc)
        anc_text      = self.anc_label(anc_mode) if show_anc else ""
        # No reading, no row: a device without a spare battery reports -1.
        spare_shown   = show_spare_battery and spare_battery_percent >= 0
        side_items    = self._weather_side_items(
            weather, order, show_weather_city, sz_weather_tmp,
            spare_battery_percent if spare_shown else -1, sz_spare,
            anc_mode if anc_text else "", sz_anc,
        )
        side_kinds    = {item[0] for item in side_items}
        # What moved beside the temperature no longer gets a row of its own.
        spare_row     = spare_shown and "spare" not in side_kinds
        anc_row       = bool(anc_text) and "anc" not in side_kinds
        font_small   = self._font  # city / labels always small

        natural_h = self._natural_height(
            show_time, show_battery, show_profile, show_eq, weather,
            show_sonar_mode=show_sonar_mode,
            show_eq_chat=show_eq_chat, eq_chat_preset=eq_chat_preset,
            show_media=show_media, now_playing=now_playing, sz_media=sz_media,
            sz_time=sz_time, sz_battery=sz_battery, sz_profile=sz_profile,
            sz_eq=sz_eq, sz_weather_tmp=sz_weather_tmp,
            sz_sonar_mode=sz_sonar_mode, sz_eq_chat=sz_eq_chat,
            display_order=order,
            show_weather_city=show_weather_city,
            spare_shown=spare_row, sz_spare=sz_spare,
            anc_shown=anc_row, sz_anc=sz_anc,
        )
        buf_h = max(self.HEIGHT, natural_h)

        image = Image.new("1", (self.WIDTH, buf_h), color=0)
        draw = ImageDraw.Draw(image)
        y = 1
        header_h = 0

        # Fixed top row — time (left) + mic icon + battery (right)
        if show_time or show_battery:
            # Compute right-side anchor first so mic can be placed just left of battery
            bat_left = self.WIDTH  # left edge of battery area (fallback = far right)

            if show_battery:
                if not connected:
                    offline_label = "Offline"
                    offline_w = int(font_battery.getlength(offline_label))
                    bat_left = self.WIDTH - offline_w - 2
                    draw.text((bat_left, y), offline_label, font=font_battery, fill=1)
                else:
                    bat_label = f"{max(0, battery_percent)}%" if battery_percent >= 0 else "?%"
                    bat_label_w = int(font_battery.getlength(bat_label))
                    icon_w = 10  # 8px vertical icon + 2px gap
                    bat_x = self.WIDTH - icon_w - bat_label_w - 4
                    bat_left = bat_x
                    icon_y = y + max(0, (sz_time - 14) // 2)
                    label_y = y + max(0, (sz_time - sz_battery) // 2)
                    self._draw_battery_icon(
                        draw, bat_x, icon_y,
                        battery_percent if battery_percent >= 0 else 0, charging, blink_state
                    )
                    draw.text((bat_x + icon_w, label_y), bat_label, font=font_battery, fill=1)

            # Right boundary for elements placed on the time row (mic/battery sit
            # on the right; anything after the time must stop before this).
            top_row_right = bat_left

            # Mic icon: right-aligned just left of battery, vertically centred on time row
            if show_mic_status and mic_status and show_time:
                mic_size = max(6, min(sz_time, fs.get('mic', 12)))
                mic_w_approx = max(4, mic_size * 57 // 100)
                mic_x = bat_left - mic_w_approx - 5
                time_text_right = int(font_time.getlength(time_str)) + 8
                if mic_x >= time_text_right:
                    mic_y = y + max(0, (sz_time - mic_size) // 2)
                    self._draw_mic_icon(draw, mic_x, mic_y, mic_size, mic_status == "muted")
                    top_row_right = mic_x

            if show_time:
                draw.text((1, y - 1), time_str, font=font_time, fill=1)
                # EQ-mode badge (S = Sonar, C = Custom EQ) placed to the RIGHT of
                # the time with a clear gap, vertically centred on the time row.
                if show_sonar_mode:
                    mode_size = max(7, min(sz_time, sz_sonar_mode))
                    mode_x = 1 + int(font_time.getlength(time_str)) + 10
                    mode_y = y + max(0, (sz_time - mode_size) // 2)
                    if mode_x + mode_size + 4 <= top_row_right:
                        self._draw_eq_mode_icon(draw, mode_x, mode_y, eq_mode, mode_size)
                y += sz_time + 2
            else:
                y += sz_battery + 2
            draw.line([(0, y), (self.WIDTH - 1, y)], fill=1)
            y += 3
            header_h = y  # everything above this y is fixed (not scrolled)

        # Orderable elements
        for element in order:
            if element == 'profile' and show_profile:
                draw.text((1 - profile_scroll_offset, y), f"Profile: {active_profile}", font=font_profile, fill=1)
                y += sz_profile + 3
            elif element == 'eq' and show_eq and eq_preset:
                # Negative x scrolls the text left; PIL clips at canvas edge automatically
                draw.text((1 - eq_scroll_offset, y), f"{eq_label}: {eq_preset}", font=font_eq, fill=1)
                y += sz_eq + 3
            elif element == 'weather' and weather is not None:
                y += 2
                icon_h = max(_ICON_SIZE, sz_weather_tmp)
                self._draw_weather_icon_id(draw, 1, y + (icon_h - _ICON_SIZE) // 2, weather.icon_id)
                temp_str = f"{weather.temp:g}{weather.unit_label}"
                draw.text((_ICON_SIZE + 4, y), temp_str, font=font_wtmp, fill=1)
                if show_weather_city and weather.city:
                    city = weather.city[:10]
                    if self._weather_city_below(weather, font_wtmp):
                        draw.text((_ICON_SIZE + 4, y + sz_weather_tmp + 2), city, font=font_small, fill=1)
                    else:
                        temp_w = int(font_wtmp.getlength(temp_str))
                        draw.text((_ICON_SIZE + 4 + temp_w + 4, y + sz_weather_tmp - 8), city, font=font_small, fill=1)
                if side_items:
                    # Right-aligned, stacked, centred on the row.
                    stack_h = self._side_stack_height(side_items)
                    sy = y + max(0, (icon_h - stack_h) // 2)
                    for kind, text, w, h, top in side_items:
                        sx = self.WIDTH - 1 - w
                        if kind == "spare":
                            icon_h_s = self._side_battery_height(h)
                            icon_w = self._draw_battery_h(draw, sx, sy + (h - icon_h_s) // 2,
                                                          icon_h_s, spare_battery_percent)
                            draw.text((sx + icon_w + 3, sy - top), text, font=font_spare, fill=1)
                        else:
                            draw.text((sx, sy - top), text, font=font_anc, fill=1)
                        sy += h + self._SIDE_GAP
                y += self._weather_row_height(weather, show_weather_city, sz_weather_tmp) + 1
            elif element == 'sonar_mode':
                # The EQ-mode badge is now drawn on the time row (right of the
                # clock), not as its own body row — nothing to do here.
                pass
            elif element == 'eq_chat' and show_eq_chat and eq_chat_preset:
                draw.text((1 - eq_chat_scroll_offset, y), f"Chat: {eq_chat_preset}", font=font_eq_chat, fill=1)
                y += sz_eq_chat + 3
            elif element == 'media' and show_media and now_playing:
                # No row at all when nothing plays: an empty line would only
                # push the elements below it off the panel.
                draw.text((1 - media_scroll_offset, y), now_playing, font=font_media, fill=1)
                y += sz_media + 3
            elif element == 'spare_battery' and spare_row:
                # The battery charging in the base station's slot, not the one
                # in the headset (that one owns the top row).
                label = "Spare:"
                draw.text((1, y), label, font=font_spare, fill=1)
                icon_x = 1 + int(font_spare.getlength(label)) + 4
                icon_h = max(5, sz_spare - 1)
                icon_w = self._draw_battery_h(draw, icon_x, y + 1, icon_h, spare_battery_percent)
                draw.text((icon_x + icon_w + 4, y), self.spare_battery_text(spare_battery_percent),
                          font=font_spare, fill=1)
                y += sz_spare + 3
            elif element == 'anc' and anc_row:
                draw.text((1, y), anc_text, font=font_anc, fill=1)
                y += sz_anc + 3

        return image, header_h

    def _weather_city_below(self, weather: "WeatherData", font_wtmp) -> bool:
        """True when the city does not fit beside the temperature."""
        temp_w = int(font_wtmp.getlength(f"{weather.temp:g}{weather.unit_label}"))
        city_x = _ICON_SIZE + 4 + temp_w + 4
        return city_x + int(self._font.getlength(weather.city[:10])) > self.WIDTH

    def _weather_row_height(
        self, weather: "WeatherData", show_city: bool, sz_weather_tmp: int,
    ) -> int:
        """Height of the weather row, city line included when it wraps.

        A city too wide to sit beside the temperature is drawn on a line of its
        own, but the row used to keep the icon's height: the buffer ended above
        that line, so any city longer than a few letters ("Fort Worth") was
        never on screen and the "show city" toggle did nothing (#330).
        """
        row_h = max(_ICON_SIZE, sz_weather_tmp)
        if not (show_city and weather.city):
            return row_h
        if self._weather_city_below(weather, _load_font(sz_weather_tmp)):
            return max(row_h, sz_weather_tmp + 2 + _FONT_SMALL_SIZE + 2)
        return max(row_h, sz_weather_tmp - 8 + _FONT_SMALL_SIZE + 2)

    def _natural_height(
        self,
        show_time: bool, show_battery: bool, show_profile: bool,
        show_eq: bool, weather: "WeatherData | None",
        show_sonar_mode: bool = False,
        show_eq_chat: bool = False, eq_chat_preset: str = "",
        sz_time: int = _FONT_BIG_SIZE, sz_battery: int = _FONT_MED_SIZE,
        sz_profile: int = 8, sz_eq: int = 8, sz_weather_tmp: int = _FONT_BIG_SIZE,
        sz_sonar_mode: int = 8, sz_eq_chat: int = 8,
        show_media: bool = False, now_playing: str = "", sz_media: int = 8,
        display_order: "list[str] | None" = None,
        show_weather_city: bool = False,
        spare_shown: bool = False, sz_spare: int = 10,
        anc_shown: bool = False, sz_anc: int = 10,
    ) -> int:
        y = 1
        if show_time or show_battery:
            top_row = sz_time + 2 if show_time else sz_battery + 2
            # Mirror render_status_image exactly: time row + 3px separator zone.
            # (The 1px separator line is drawn inside that 3px gap, not on top.)
            y += top_row + 3
        order = display_order if display_order is not None else self._DEFAULT_DISPLAY_ORDER
        for element in order:
            if element == 'profile' and show_profile:
                y += sz_profile + 3
            elif element == 'eq' and show_eq:
                y += sz_eq + 3
            elif element == 'weather' and weather is not None:
                y += 2 + self._weather_row_height(weather, show_weather_city, sz_weather_tmp) + 1
            elif element == 'sonar_mode':
                # Drawn on the time row now — adds no body height.
                pass
            elif element == 'eq_chat' and show_eq_chat and eq_chat_preset:
                y += sz_eq_chat + 3
            elif element == 'media' and show_media and now_playing:
                y += sz_media + 3
            elif element == 'spare_battery' and spare_shown:
                y += sz_spare + 3
            elif element == 'anc' and anc_shown:
                y += sz_anc + 3
        return y

    def render_splash_image(self) -> bytes:
        """Startup splash: 'ASM' fills the top, 'By Loteran' bottom-right at 16pt."""
        image = Image.new("1", (self.WIDTH, self.HEIGHT), color=0)
        draw = ImageDraw.Draw(image)

        font_by = _load_font(16)
        by_text = "By Loteran"
        by_h = 18  # 16pt + 2px baseline
        by_y = self.HEIGHT - by_h
        by_w = int(font_by.getlength(by_text))
        draw.text((self.WIDTH - by_w - 2, by_y), by_text, font=font_by, fill=1)

        # ASM fills available space above "By Loteran"
        available_h = by_y - 4
        asm_size = max(8, available_h - 2)
        font_asm = _load_font(asm_size)
        asm_w = int(font_asm.getlength("ASM"))
        asm_x = (self.WIDTH - asm_w) // 2
        asm_y = max(0, (available_h - asm_size) // 2 + 2)
        # Simulate bold by drawing twice with 1px horizontal offset
        draw.text((asm_x,     asm_y), "ASM", font=font_asm, fill=1)
        draw.text((asm_x + 1, asm_y), "ASM", font=font_asm, fill=1)

        return self._image_to_bytes(image.convert("1"))

    def crop_frame(self, image: Image.Image, offset: int, header_h: int = 0, x_offset: int = 0) -> bytes:
        """Crop HEIGHT rows and return as OLED bytes.

        When header_h > 0, the top header_h rows stay pinned (not scrolled)
        and only the body below the header scrolls by offset pixels.
        """
        if header_h > 0:
            header = image.crop((x_offset, 0, x_offset + self.WIDTH, header_h))
            body_h = self.HEIGHT - header_h
            body = image.crop((x_offset, header_h + offset, x_offset + self.WIDTH, header_h + offset + body_h))
            result = Image.new("1", (self.WIDTH, self.HEIGHT), 0)
            result.paste(header, (0, 0))
            result.paste(body, (0, header_h))
            return self._image_to_bytes(result)
        cropped = image.crop((x_offset, offset, x_offset + self.WIDTH, offset + self.HEIGHT))
        return self._image_to_bytes(cropped)

    def render_status(
        self,
        battery_percent: int,
        charging: bool,
        time_str: str,
        active_profile: str,
        connected: bool = True,
        blink_state: bool = True,
        eq_preset: str = "",
        weather: "WeatherData | None" = None,
        show_time: bool = True,
        show_battery: bool = True,
        show_profile: bool = True,
        show_eq: bool = True,
        scroll_offset: int = 0,
        eq_scroll_offset: int = 0,
        profile_scroll_offset: int = 0,
    ) -> bytes:
        image, header_h = self.render_status_image(
            battery_percent=battery_percent, charging=charging, connected=connected,
            time_str=time_str, active_profile=active_profile, blink_state=blink_state,
            eq_preset=eq_preset, weather=weather, show_time=show_time,
            show_battery=show_battery, show_profile=show_profile, show_eq=show_eq,
            eq_scroll_offset=eq_scroll_offset,
            profile_scroll_offset=profile_scroll_offset,
        )
        return self.crop_frame(image, scroll_offset, header_h)
