# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later
"""The refresh loop's resends, per OLED family (#433).

The Nova Pro needs return-to-UI and brightness resent every refresh, or its
firmware puts the panel to sleep (#31). The Nova Elite family must not get
them: GG sends reload_display only at shutdown and brightness only on a
change, and each resend put the station's knob back on volume, out of
ChatMix.
"""
from __future__ import annotations

import threading
from types import SimpleNamespace

from arctis_sound_manager.oled_manager import OledManager


class _Ticks:
    """Stand-in for the loop's stop event: lets it run `n` refresh cycles."""

    def __init__(self, n: int) -> None:
        self.left = n

    def wait(self, timeout=None):
        self.left -= 1
        return self.left < 0

    def is_set(self):
        return self.left < 0


def _run(keepalive: bool, *, custom: bool, timeout: int, cycles: int = 4,
         brightness_changes: dict | None = None):
    core = SimpleNamespace(
        usb_device=object(), _usb_write_lock=threading.Lock(), device_config=None,
        general_settings=SimpleNamespace(
            oled_brightness=5, oled_custom_display=custom, oled_screen_timeout=timeout,
            oled_off_when_away=False))
    m = OledManager(core)
    m._keepalive = keepalive
    m._stop_event = _Ticks(cycles)
    m._splash_until = 0
    sent = []
    m._send_oled_packet = lambda packet, control=False: sent.append(
        "ui" if packet == m._protocol.build_return_to_ui_packet() else "bright" if control else "frame")
    tick = {"n": 0}

    def update_display(activity=False):
        tick["n"] += 1
        if brightness_changes and tick["n"] in brightness_changes:
            core.general_settings.oled_brightness = brightness_changes[tick["n"]]
        m._take_screen()
        sent.append("frame")
    m.update_display = update_display
    m._refresh_loop()
    return sent


def test_nova_pro_keeps_resending_every_cycle():
    sent = _run(True, custom=False, timeout=0)
    assert sent.count("ui") == 4 and sent.count("bright") == 4


def test_elite_hands_the_screen_back_once_and_brightness_once():
    sent = _run(False, custom=False, timeout=0)
    assert sent.count("ui") == 1
    assert sent.count("bright") == 1


def test_elite_custom_display_writes_brightness_only_on_a_change():
    sent = _run(False, custom=True, timeout=0, brightness_changes={3: 8})
    assert sent.count("frame") == 4
    assert sent.count("bright") == 2      # first cycle, then the change to 8
    assert "ui" not in sent


def test_elite_hands_back_again_after_asm_drew():
    """A frame drawn by ASM (splash, black frame) takes the screen: the next
    refresh hands it back once more, then stays quiet."""
    core = SimpleNamespace(
        usb_device=object(), _usb_write_lock=threading.Lock(), device_config=None,
        general_settings=SimpleNamespace(
            oled_brightness=5, oled_custom_display=False, oled_screen_timeout=0,
            oled_off_when_away=False))
    m = OledManager(core)
    m._keepalive = False
    m._splash_until = 0
    sent = []
    m._send_oled_packet = lambda packet, control=False: sent.append(
        "ui" if packet == m._protocol.build_return_to_ui_packet() else "other")
    m._stop_event = _Ticks(2)
    m._refresh_loop()
    m._take_screen()                      # ASM drew something
    m._stop_event = _Ticks(2)
    m._refresh_loop()
    assert sent.count("ui") == 2
