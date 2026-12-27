# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""A missing hidraw node says who holds the interface (#479)."""
from arctis_sound_manager.hidraw_transport import describe_interface_binding


def test_binding_description(tmp_path):
    drivers = tmp_path / "drivers"
    (drivers / "usbhid").mkdir(parents=True)
    iface = tmp_path / "1-11:1.5"
    iface.mkdir()
    assert describe_interface_binding(1, (11,), 5, tmp_path) == "USB driver=none, HID device: none"
    (iface / "driver").symlink_to(drivers / "usbhid")
    (iface / "0003:1038:12AD.0007").mkdir()
    assert describe_interface_binding(1, (11,), 5, tmp_path) == (
        "USB driver=usbhid, HID device: 0003:1038:12AD.0007 driver=none")
    assert describe_interface_binding(1, (11,), 3, tmp_path) == "interface not in sysfs"
    assert describe_interface_binding(None, None, 5, tmp_path) == "unknown USB path"
