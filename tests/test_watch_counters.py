"""Behaviour watch: counters ring, command normalisation, hooks."""
import subprocess

import pytest

from arctis_sound_manager.watch import counters


@pytest.fixture(autouse=True)
def _clean():
    counters.reset()
    yield
    counters.uninstall()
    counters.reset()


def test_normalise_strips_paths_nodes_and_serials():
    n = counters.normalise_command
    assert n(["/usr/bin/pw-dump"]) == "pw-dump"
    assert n(["pactl", "set-sink-mute", "alsa_output.usb-SteelSeries_0123.analog", "1"]) == "pactl set-sink-mute"
    assert n(["systemctl", "--user", "is-active", "arctis.service"]) == "systemctl --user is-active"
    assert n(["pw-cli", "s", "45", "Props"]) == "pw-cli s"
    assert n(["cat", "/home/someone/secret"]) == "cat"
    assert n(["tool", "SN123456789"]) == "tool"
    assert n([]) == "?"


def test_ring_is_bounded_and_windowed():
    for i in range(counters.RING_MAX + 500):
        counters.record("spawn", "x", ts=1000.0 + i)
    assert len(counters._ring) == counters.RING_MAX
    now = 1000.0 + counters.RING_MAX + 500
    old = counters.snapshot(now=now + counters.RING_SECONDS + 10)
    assert old == []
    assert counters.summarize(now=now)["spawn"]["x"] > 0


def test_markers_and_summary():
    counters.note_user_action("dbus:SetSetting", ts=10)
    counters.note_asm_action("repair:filter-chain", ts=11)
    counters.note_event("device-connected", ts=12)
    counters.record("spawn", "pw-dump", ts=13)
    s = counters.summarize(now=20)
    assert set(s) == {"user", "asm", "event", "spawn"}


def test_audit_hook_counts_real_subprocesses_without_paths():
    counters.install("test")
    subprocess.run(["true"], check=False)
    subprocess.run(["sh", "-c", "exit 0"], check=False)
    keys = counters.summarize()["spawn"]
    assert keys.get("true") == 1
    assert keys.get("sh -c") == 1
    counters.uninstall()
    counters.reset()
    subprocess.run(["true"], check=False)
    assert counters.summarize() == {}


def test_install_is_idempotent():
    counters.install("a")
    counters.install("b")
    subprocess.run(["true"], check=False)
    assert counters.summarize()["spawn"]["true"] == 1
