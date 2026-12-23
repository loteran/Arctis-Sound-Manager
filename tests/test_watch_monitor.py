"""Behaviour watch: monitor ticks, findings store, setting, CLI, bug report."""
import json
import os
import time
from argparse import Namespace
from pathlib import Path

import pytest

from arctis_sound_manager.watch import cli as watch_cli
from arctis_sound_manager.watch import counters, monitor, report, store
from arctis_sound_manager.watch.judge import Limits, Sample


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("ARCTIS_WATCH", raising=False)
    counters.reset()
    yield tmp_path / "state"
    counters.reset()


def make(enabled=True, now=lambda: T[0], **kw):
    return monitor.WatchMonitor("daemon", enabled_fn=lambda: enabled, clock=now,
                                sampler=lambda t: Sample(t, 50000, 10, 30),
                                settings_mtime_fn=lambda: None, **kw)


T = [counters.started_at() + 600.0]


def test_no_file_written_when_nothing_found(state):
    m = make()
    assert m.tick() == []
    assert m.tick() == []
    # only the start marker, never a periodic rewrite
    recs = store.read("daemon")
    assert [r["type"] for r in recs] == ["start"]
    size = (state / "arctis_manager" / "watch" / "daemon.jsonl").stat().st_size
    m.tick()
    assert (state / "arctis_manager" / "watch" / "daemon.jsonl").stat().st_size == size


def test_disabled_writes_nothing_and_creates_no_directory(state):
    for t in (1, 2, 3):
        counters.record("spawn", "pw-dump", ts=T[0] - t)
    m = make(enabled=False)
    assert m.tick() == []
    assert not state.exists()


def test_idle_spawns_are_written_once_then_deduped(state):
    m = make()
    for t in (200, 130, 70, 10):
        counters.record("spawn", "pw-dump", ts=T[0] - t)
    w = m.tick()
    assert len(w) == 1 and w[0]["rule"] == "S1" and w[0]["key"] == "pw-dump"
    assert m.tick() == []                      # nothing new, nothing written
    for t in range(30):
        counters.record("spawn", "pw-dump", ts=T[0] - t)
    assert len(m.tick()) == 1                  # twice as bad: written again


def test_user_action_in_the_window_keeps_it_quiet():
    m = make()
    for t in (100, 90, 80):
        counters.record("spawn", "pactl", ts=T[0] - t)
        counters.note_user_action("dbus:SetSetting", ts=T[0] - t - 2)
    assert m.tick() == []


def test_settings_file_change_counts_as_user_action():
    mt = [1000.0]
    m = monitor.WatchMonitor("router", enabled_fn=lambda: True, clock=lambda: T[0],
                             sampler=lambda t: None, settings_mtime_fn=lambda: mt[0])
    m.tick()
    mt[0] = T[0] - 50
    m.tick()
    assert any(e.kind == "user" and e.key == "settings-file" for e in counters.snapshot(T[0]))


def test_rotation_keeps_one_old_generation(state):
    for i in range(40):
        store.append("router", {"type": "finding", "t": i, "pad": "x" * 100}, max_bytes=1024)
    d = state / "arctis_manager" / "watch"
    assert (d / "router.jsonl").stat().st_size < 2048
    assert (d / "router.jsonl.1").exists()
    assert not (d / "router.jsonl.2").exists()


def test_summary_and_crash_loop(state):
    now = time.time()
    for i in range(3):
        store.append("guard", {"type": "start", "t": now - i})
    store.append("guard", {"type": "finding", "t": now, "role": "guard", "rule": "S1",
                           "kind": "spawn", "key": "pw-dump", "count": 4, "per_min": 1.0})
    s = store.summary(now=now)
    kinds = [f["kind"] for f in s["roles"]["guard"]["findings"]]
    assert "restart-loop" in kinds and "spawn" in kinds
    text = "\n".join(store.format_summary(s))
    assert "pw-dump" in text and str(Path.home()) not in text


def test_setting_enabled_reads_the_yaml(tmp_path, monkeypatch):
    import arctis_sound_manager.constants as c
    monkeypatch.setattr(c, "SETTINGS_FOLDER", tmp_path)
    monitor._mtime_cache.clear()
    (tmp_path / "general_settings.yaml").write_text("behaviour_watch: true\n")
    assert monitor.setting_enabled() is True
    (tmp_path / "general_settings.yaml").write_text("behaviour_watch: false\nother: 1\n")
    assert monitor.setting_enabled() is False
    monkeypatch.setenv("ARCTIS_WATCH", "1")
    assert monitor.setting_enabled() is True


def test_setting_is_off_by_default_and_wired():
    from arctis_sound_manager.settings import GeneralSettings
    gs = GeneralSettings()
    assert gs.behaviour_watch is False
    assert gs.to_dict()["behaviour_watch"] is False
    assert "behaviour_watch" in GeneralSettings.__annotations__
    assert any(c.name == "behaviour_watch" for c in GeneralSettings.settings_config)
    assert GeneralSettings(behaviour_watch=True).to_dict()["behaviour_watch"] is True


def test_cli_parses_and_toggles(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(watch_cli, "set_enabled", lambda on: calls.append(on) or True)
    assert watch_cli.run("on") == 0
    assert watch_cli.run("off") == 0
    assert calls == [True, False]
    monkeypatch.setattr(report, "fetch_daemon", lambda: None)
    assert watch_cli.run("status") == 0
    assert "behaviour watch: off" in capsys.readouterr().out

    from arctis_sound_manager.scripts import cli
    monkeypatch.setattr("sys.argv", ["asm-cli", "watch", "status"])
    seen = []
    monkeypatch.setattr(watch_cli, "run", lambda a, d=0.0: seen.append((a, d)) or 0)
    with pytest.raises(SystemExit):
        cli.main()
    assert seen == [("status", 0.0)]


def test_live_prints_only_new_findings(state):
    store.append("daemon", {"type": "finding", "t": 1, "rule": "S1", "kind": "spawn",
                            "key": "old", "count": 3, "per_min": 1})
    out = []
    n = [0]

    def fake_sleep(_):
        n[0] += 1
        if n[0] == 1:
            store.append("daemon", {"type": "finding", "t": 2, "rule": "S1", "kind": "spawn",
                                    "key": "new", "count": 3, "per_min": 1})
        else:
            raise KeyboardInterrupt

    watch_cli.live(interval=0, out=out.append, sleep=fake_sleep)
    assert any("new" in ln for ln in out) and not any("old" in ln for ln in out)


def test_bug_report_section_is_short_and_free_of_home_paths(state):
    counters.record("spawn", "pw-dump", ts=time.time() - 5)
    lines = report.behaviour_check(daemon=None, fetch=False)
    assert 1 <= len(lines) <= 10
    text = "\n".join(lines)
    assert str(Path.home()) not in text
    assert "not available" in text


def test_bug_report_uses_daemon_answer():
    daemon = {"enabled": True,
              "findings": {"roles": {"router": {"findings": [
                  {"type": "finding", "t": time.time(), "rule": "S1", "kind": "spawn",
                   "key": "pactl get-sink-mute", "count": 9, "per_min": 3.0}]}}},
              "spot": {"role": "daemon", "window_s": 600,
                       "counts": {"spawn": {"pw-dump": 4}}, "suspects": []}}
    text = "\n".join(report.behaviour_check(daemon=daemon, fetch=False))
    assert "daemon (last 10 min)" in text and "behaviour watch: on" in text
    assert "pactl get-sink-mute" in text


def test_format_bug_report_has_the_section(monkeypatch):
    import arctis_sound_manager.bug_reporter as br
    monkeypatch.setattr(br, "collect_system_info", lambda: {})
    monkeypatch.setattr(report, "fetch_daemon", lambda: None)
    txt = br.format_bug_report()
    assert "## Behaviour check" in txt
    section = txt.split("## Behaviour check", 1)[1].split("\n## ", 1)[0]
    assert str(Path.home()) not in section


def test_daemon_summary_is_json(state):
    d = json.loads(report.daemon_summary())
    assert set(d) == {"enabled", "findings", "spot"}
