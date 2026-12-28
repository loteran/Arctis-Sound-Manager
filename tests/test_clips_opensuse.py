# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""Clips on openSUSE (#491), checked against a Tumbleweed install."""
from unittest.mock import MagicMock, patch

import pytest

from arctis_sound_manager import system_deps_checker as sdc
from arctis_sound_manager.gui import clips_setup


def test_removal_never_goes_through_zypper():
    """`zypper remove -y` takes every dependent package along."""
    argvs = [c.remove_commands["opensuse"] for c in sdc.clip_dep_checks()
             if "opensuse" in c.remove_commands]
    assert argvs
    assert all(argv[:2] == ["rpm", "-e"] for argv in argvs)


def test_the_commands_shown_can_be_pasted(monkeypatch):
    monkeypatch.setattr(sdc, "detect_distro", lambda: "opensuse-tumbleweed")
    shown = clips_setup.manual_command(clips_setup.install_argvs(sdc.clip_dep_checks()))
    assert shown.startswith("sudo zypper install python3-gobject typelib-1_0-Gst-1_0 ")
    argvs, packages = clips_setup.remove_argvs()
    assert packages == ["ffmpeg", "gstreamer-plugin-pipewire"]
    assert clips_setup.manual_command(argvs) == "sudo rpm -e gstreamer-plugin-pipewire ffmpeg"


@pytest.mark.parametrize("distro, command", [
    ("opensuse-tumbleweed", "sudo zypper dup"),
    ("opensuse-leap", "sudo zypper update"),
])
def test_upgrade_command(monkeypatch, distro, command):
    monkeypatch.setattr(sdc, "detect_distro", lambda: distro)
    assert clips_setup.system_upgrade_command() == command


def test_a_stand_in_openh264_is_not_an_encoder(monkeypatch):
    monkeypatch.setattr(sdc, "_gst_element_available", lambda e: e == "openh264enc")
    lib = MagicMock()
    lib.WelsCreateSVCEncoder.return_value = 1
    with patch.object(sdc.ctypes, "CDLL", return_value=lib):
        assert sdc._any_h264_encoder_available() is False
    with patch.object(sdc.ctypes, "CDLL", side_effect=OSError):
        assert sdc._any_h264_encoder_available() is True


def test_pygobject_without_the_gstreamer_typelib_is_not_enough(monkeypatch):
    gi = MagicMock()
    gi.require_version.side_effect = ValueError("Namespace Gst not available")
    monkeypatch.setattr(sdc, "_can_import", lambda m: True)
    monkeypatch.setitem(__import__("sys").modules, "gi", gi)
    assert sdc._gst_bindings_available() is False
