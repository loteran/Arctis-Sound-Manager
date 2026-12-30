# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""A missing hidraw node says who holds the interface (#479)."""
from arctis_sound_manager.hidraw_transport import describe_interface_binding, kernel_driver_blocked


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


def test_a_headset_no_hid_driver_took_is_told_apart(tmp_path):
    """hid_steelseries_arctis blacklisted: usbhid is there, the HID device has no driver."""
    drivers = tmp_path / "drivers"
    for name in ("usbhid", "usbfs", "hid-generic"):
        (drivers / name).mkdir(parents=True)
    iface = tmp_path / "1-11:1.5"
    iface.mkdir()

    def blocked():
        return kernel_driver_blocked(1, (11,), 5, tmp_path)

    assert not blocked(), "nothing bound"
    (iface / "driver").symlink_to(drivers / "usbfs")
    assert not blocked(), "claimed through libusb"
    (iface / "driver").unlink()
    (iface / "driver").symlink_to(drivers / "usbhid")
    assert not blocked(), "no HID device yet"
    hid = iface / "0003:1038:12AD.0007"
    hid.mkdir()
    assert blocked()
    (hid / "driver").symlink_to(drivers / "hid-generic")
    assert not blocked()
    assert not kernel_driver_blocked(None, None, 5, tmp_path)
