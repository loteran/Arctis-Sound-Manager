# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""The container is started once, before every ASM unit (#467)."""
import re
from pathlib import Path

import pytest

_DIR = Path(__file__).resolve().parents[1] / "scripts" / "distrobox"


@pytest.mark.parametrize("name", ["_common.sh", "bazzite.sh", "silverblue.sh", "steamos.sh"])
def test_every_unit_waits_for_the_container_unit(name):
    text = (_DIR / name).read_text()
    units = dict(re.findall(r'cat > "\$\w+/([\w-]+)\.service" <<EOF\n(.*?)\nEOF', text, re.S))
    start = units.pop("asm-container")
    assert "Type=oneshot" in start and "RemainAfterExit=yes" in start
    # A oneshot has no start limit by default: a hung distrobox-enter would
    # keep the three services waiting for ever.
    assert re.search(r"^TimeoutStartSec=\d+$", start, re.M)
    assert set(units) == {"arctis-manager", "app-ArctisManager", "arctis-video-router"}
    for body in units.values():
        assert "Wants=asm-container.service" in body
        assert "After=asm-container.service" in body


def test_uninstall_removes_it():
    assert "asm-container.service" in (_DIR / "uninstall.sh").read_text()
