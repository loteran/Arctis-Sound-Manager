"""One pw-dump per steady-state tick: the shared snapshot and its guards."""
import asyncio
import json
import subprocess
from types import SimpleNamespace

import pytest

from arctis_sound_manager import pw_utils


@pytest.fixture(autouse=True)
def _fresh_cache():
    pw_utils.invalidate_pw_snapshot()
    yield
    pw_utils.invalidate_pw_snapshot()


@pytest.fixture
def spawns(monkeypatch):
    """Count every command reaching subprocess; pw-dump answers a tiny graph."""
    calls = []

    def fake_run(argv, **kw):
        calls.append(list(argv))
        if argv[0].endswith("pw-dump"):
            out = kw.get("stdout")
            text = json.dumps([{"id": 1, "type": "PipeWire:Interface:Node",
                                "info": {"props": {"node.name": "n"}}}])
            if out is not None and out is not subprocess.PIPE:
                out.write(text)
                return SimpleNamespace(returncode=0, stdout=None, stderr="")
            return SimpleNamespace(returncode=0, stdout=text, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(pw_utils.subprocess, "run", fake_run)
    monkeypatch.setattr(pw_utils, "_abs_exe", lambda n: n)
    return calls


def dumps(calls):
    return sum(1 for c in calls if c[0] == "pw-dump")


def test_steady_state_tick_spawns_one_dump(spawns):
    # The daemon's OLED reader has already asked for a reusable dump once
    # (that is what opts the process in to retaining snapshots).
    pw_utils.pw_dump_or_none(max_age=4.0)
    spawns.clear()
    pw_utils.invalidate_pw_snapshot()
    # watchdog snapshot, then the OLED display reader in the same window
    assert pw_utils.pw_dump_or_none() is not None
    assert pw_utils.playing_channels(max_age=4.0) == set()
    assert pw_utils.playing_channels(max_age=4.0) == set()
    assert dumps(spawns) == 1


def test_default_is_always_a_live_read(spawns):
    pw_utils.pw_dump_or_none()
    pw_utils.pw_dump_or_none()
    pw_utils.playing_channels()
    assert dumps(spawns) == 3


def test_too_old_snapshot_is_not_reused(spawns, monkeypatch):
    pw_utils.pw_dump_or_none()
    t = pw_utils.time.monotonic()
    monkeypatch.setattr(pw_utils.time, "monotonic", lambda: t + 10)
    pw_utils.pw_dump_or_none(max_age=4.0)
    assert dumps(spawns) == 2


@pytest.mark.parametrize("argv", [
    ["pw-link", "a:out", "b:in"],
    ["pw-link", "-d", "a", "b"],
    ["pw-cli", "destroy", "5"],
    ["pw-cli", "--", "permissions", "3", "-1", "rwxml"],
    ["pw-metadata", "-n", "settings", "0", "clock.force-quantum", "256"],
])
def test_asm_graph_write_invalidates(spawns, argv):
    pw_utils.pw_dump_or_none()
    pw_utils._pw_run(argv)
    pw_utils.pw_dump_or_none(max_age=60)
    assert dumps(spawns) == 2


@pytest.mark.parametrize("argv", [
    ["pw-link", "-l"], ["pw-top", "-b", "-n", "1"], ["pw-cli", "--", "get-permissions", "3"],
])
def test_read_only_commands_keep_the_snapshot(spawns, argv):
    pw_utils.pw_dump_or_none()
    pw_utils._pw_run(argv)
    pw_utils.pw_dump_or_none(max_age=60)
    assert dumps(spawns) == 1


def test_loopback_and_service_changes_invalidate(spawns):
    from arctis_sound_manager import loopback_manager, service_control
    pw_utils.pw_dump_or_none()
    loopback_manager._invalidate_graph_snapshot()
    pw_utils.pw_dump_or_none(max_age=60)
    service_control._invalidate_graph_snapshot()
    pw_utils.pw_dump_or_none(max_age=60)
    assert dumps(spawns) == 3


def test_write_during_a_dump_does_not_leave_it_cached(monkeypatch):
    def racing_read():
        pw_utils.invalidate_pw_snapshot()      # ASM wrote while pw-dump ran
        return [{"id": 1}]
    monkeypatch.setattr(pw_utils, "_read_pw_dump", racing_read)
    assert pw_utils.pw_dump_or_none() == [{"id": 1}]
    assert pw_utils._snap is None


def test_unreadable_graph_is_none_and_never_cached(monkeypatch):
    monkeypatch.setattr(pw_utils, "_read_pw_dump", lambda: None)
    assert pw_utils.pw_dump_or_none() is None
    assert pw_utils.pw_dump_or_none(max_age=60) is None
    assert pw_utils.playing_channels(max_age=60) is None
    assert pw_utils._snap is None


def test_stale_snapshot_still_rechecked_on_a_fresh_dump_before_healing(monkeypatch):
    """_enforce_link_hop must take a LIVE dump (max_age 0), not the cache."""
    from arctis_sound_manager.core_watchdog import WatchdogMixin
    seen = []
    monkeypatch.setattr(pw_utils, "_read_pw_dump", lambda: seen.append("live") or ["fresh"])
    pw_utils.pw_dump_or_none()          # prime the cache with "fresh"
    seen.clear()

    results = iter([False, True])
    got = []

    def fn(data):
        got.append(data)
        return next(results)

    host = SimpleNamespace(
        logger=SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None,
                               error=lambda *a, **k: None),
        _hop_result_ok=lambda r: bool(r))
    fails = {}
    asyncio.run(WatchdogMixin._enforce_link_hop(
        host, "h", fn, (), ["stale"], fails, 3))
    assert got == [["stale"], ["fresh"]]
    assert seen == ["live"]             # the re-check really read the graph
    assert fails == {}


def test_unreadable_recheck_does_not_count_towards_escalation(monkeypatch):
    from arctis_sound_manager.core_watchdog import WatchdogMixin
    monkeypatch.setattr(pw_utils, "_read_pw_dump", lambda: None)
    host = SimpleNamespace(
        logger=SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None,
                               error=lambda *a, **k: None),
        _hop_result_ok=lambda r: bool(r))
    fails = {}
    asyncio.run(WatchdogMixin._enforce_link_hop(
        host, "h", lambda d: False, (), ["stale"], fails, 1))
    assert fails == {}


def test_max_age_zero_only_process_retains_no_snapshot(spawns, monkeypatch):
    """Router / stream-guard / GUI never ask for a reusable dump: keep nothing."""
    monkeypatch.setattr(pw_utils, "_snap_wanted", False)
    assert pw_utils.pw_dump_or_none() is not None
    assert pw_utils.pw_dump_or_none() is not None
    assert pw_utils._snap is None
    # The first reusable request opts the process in and is served/stored.
    assert pw_utils.pw_dump_or_none(max_age=60) is not None
    assert pw_utils._snap is not None
