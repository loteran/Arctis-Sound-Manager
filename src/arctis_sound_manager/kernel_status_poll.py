"""Coexistence with the mainline hid-steelseries-arctis driver (Linux 7.3+).

The kernel driver asks some headsets for their battery itself, every 3 s
(STEELSERIES_HEADSET_STATUS_TIMEOUT_MS), to publish it as a power_supply.
With the hidraw transport ASM no longer detaches it, so both used to ask the
same question side by side — twice the USB traffic on dongles known to
misbehave under it (#271: an Arctis 7 2019 dropping off the bus).

Its raw_event returns 0, so every reply still reaches hidraw: ASM can stop
sending the request and read the replies the kernel's own requests produce.
Only the sync-only models are listed — the Nova ones are asked once and then
push, so there is nothing to share there.
"""
from __future__ import annotations

from pathlib import Path

KERNEL_DRIVER = "hid-steelseries-arctis"
DRIVERS_DIR = Path("/sys/bus/hid/drivers") / KERNEL_DRIVER

#: product id -> USB interface the driver polls on (its `sync_interface`),
#: with the request it sends there every 3 s.
KERNEL_POLLED: dict[int, int] = {
    0x12b6: 3,  # Arctis 1 Xbox      — 06 12
    0x12ad: 5,  # Arctis 7 2018/2019 — 06 14 + 06 18
    0x12c2: 0,  # Arctis 9           — 00 20
}

#: Without a status reply for this long, ASM asks again itself: the driver
#: may have been unbound, or stopped polling.
FALLBACK_S = 10.0


def kernel_polling_interface(product_id: int,
                             drivers_dir: Path = DRIVERS_DIR) -> int | None:
    """The interface the kernel driver polls this headset on, or None when it
    does not (model not covered, driver not loaded or not bound)."""
    interface = KERNEL_POLLED.get(product_id)
    if interface is None:
        return None
    try:
        entries = list(drivers_dir.iterdir())
    except OSError:
        return None
    prefix = f"0003:1038:{product_id:04X}."
    for entry in entries:
        if not entry.name.upper().startswith(prefix):
            continue
        try:
            # .../1-2:1.5/0003:1038:12AD.0007 — the parent is the USB interface.
            usb_interface = entry.resolve().parent.name
        except OSError:
            continue
        if usb_interface.rsplit(".", 1)[-1] == str(interface):
            return interface
    return None
