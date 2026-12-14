# SPDX-License-Identifier: GPL-3.0-or-later
"""
Nova 5: `asm-cli tools probe` also reads the firmware versions (0x10), the
serial number (0x12), the wireless mode (0x36) and the microphone source (0xab),
at the offsets a 0x2232 answers with (dongle firmware 0.1.22.0, headset
1.7). The frames below follow those layouts; the serial number is made up.

A reply is not cleared past its own length: the bytes after it are what the
previous reply left there, which the fields must not reach into.
"""
from __future__ import annotations

from ruamel.yaml import YAML

from arctis_sound_manager.cli_tools import probe_field_values
from tests.test_status_untagged_replies import DEVICES_DIR

_yaml = YAML(typ="safe")


def _query(name: str) -> dict:
    profile = _yaml.load(DEVICES_DIR / "nova_5.yaml")
    return next(q for q in profile["device"]["probe_queries"] if q["name"] == name)


def _hex(frame: list[int]) -> str:
    return " ".join(f"{b:02x}" for b in frame)


def _entry(name: str, frame: list[int]) -> dict:
    query = _query(name)
    return {"sent": _hex(query["frame"]), "fields": query["fields"],
            "frames": [_hex(frame + [0x5a] * (64 - len(frame)))]}  # stale tail


def _firmware_reply(dongle: bytes, headset: bytes) -> list[int]:
    return [0x10] + list(dongle) + [0x00] * 12 + list(headset)


def test_firmware_versions_are_read_as_text():
    reply = _firmware_reply(b"0.01.022.000", b"000000001.07")
    values = probe_field_values(_entry("firmware_version", reply))
    assert values == {"dongle_firmware": "0.01.022.000", "headset_firmware": "000000001.07"}


def test_headset_firmware_is_empty_while_the_headset_is_off():
    reply = _firmware_reply(b"0.01.022.000", bytes(12))
    values = probe_field_values(_entry("firmware_version", reply))
    assert values == {"dongle_firmware": "0.01.022.000", "headset_firmware": ""}


def test_serial_number_is_nineteen_digits():
    reply = [0x12] + list(b"0123456789012345678")
    assert probe_field_values(_entry("serial_number", reply)) == {
        "serial_number": "0123456789012345678"}


def test_wireless_mode_and_mic_source_are_byte_one():
    assert probe_field_values(_entry("wireless_mode", [0x36, 0x00])) == {"wireless_mode": 0}
    assert probe_field_values(_entry("mic_source", [0xab, 0x01])) == {"mic_source": 1}
