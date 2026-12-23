"""Unit tests for the behaviour-oracle observers and rules (oracle/).

Fast and self-contained: no namespaces, no PipeWire. The bench itself is
exercised by ``oracle/run.sh``.
"""
from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from oracle.bench import units  # noqa: E402
from oracle.observe.dbus import parse_header  # noqa: E402
from oracle.observe.events import EventStore  # noqa: E402
from oracle.observe.files import diff_snapshots, parse_inotify_line, snapshot  # noqa: E402
from oracle.observe.findings import (BaselineEntry, Finding, apply_baseline,  # noqa: E402
                                     build_report, load_baseline, to_json, untracked)
from oracle.observe.graph import GraphTracker, PwDumpParser  # noqa: E402
from oracle.observe.logs import LogLine, analyse_logs, busiest_window  # noqa: E402
from oracle.observe.normalise import normalise_argv, normalise_line  # noqa: E402
from oracle.observe.resources import (ResourceLimits, Sample, Series,  # noqa: E402
                                      growth, judge_series)
from oracle.observe.rules import Thresholds, judge_s1, judge_s2, judge_s3, service_events  # noqa: E402
from oracle.observe.target import Target, classify_cmdline  # noqa: E402


# --- pw-dump --monitor stream ----------------------------------------------------

def _client(oid, name, pid):
    return {"id": oid, "type": "PipeWire:Interface:Client",
            "info": {"props": {"application.name": name, "pipewire.sec.pid": pid}}}


def _node(oid, name, client):
    return {"id": oid, "type": "PipeWire:Interface:Node",
            "info": {"props": {"node.name": name, "client.id": client}}}


def test_parser_concatenated_arrays_and_split_chunks():
    text = json.dumps([{"id": 1}]) + "\n" + json.dumps([{"id": 2, "info": None}]) + "\n"
    p = PwDumpParser()
    out = []
    for i in range(0, len(text), 7):         # arbitrary chunking
        out += list(p.feed(text[i:i + 7]))
    assert out == [[{"id": 1}], [{"id": 2, "info": None}]]


def test_parser_waits_for_incomplete_array():
    p = PwDumpParser()
    assert list(p.feed('[ { "id": 1,')) == []
    assert list(p.feed(' "x": 2 } ]')) == [[{"id": 1, "x": 2}]]


def _tracker(roles):
    store = EventStore()
    return GraphTracker(store, lambda pid: roles.get(pid)), store


def test_initial_dump_is_not_churn_but_later_changes_are():
    tr, store = _tracker({100: "daemon"})
    tr.apply([_client(10, "pw-dump", 100), _node(11, "Arctis_Game", 10)])
    tr.end_initial()
    assert store.events == []
    tr.apply([_client(12, "pw-dump", 100)])
    tr.apply([{"id": 12, "info": None}])
    kinds = [(e.role, e.kind, e.key) for e in store.events]
    assert kinds == [("daemon", "added:Client", "pw-dump"),
                     ("daemon", "removed:Client", "pw-dump")]


def test_removal_form_attributes_with_remembered_owner():
    tr, store = _tracker({7: "router"})
    tr.apply([_client(1, "ASM", 7), _node(2, "Arctis_Chat_sink_out", 1)])
    tr.end_initial()
    tr.apply([{"id": 2, "info": None}])
    ev = store.events[0]
    assert (ev.role, ev.kind) == ("router", "removed:Node")
    assert 2 not in tr.objects


def test_unknown_pid_is_unattributed_and_numbers_are_normalised():
    tr, store = _tracker({})
    tr.end_initial()
    tr.apply([_client(1, "someone", 999), _node(2, "loopback-123-45", 1)])
    assert {e.role for e in store.events} == {"unattributed"}
    assert "loopback-N-N" in {e.key for e in store.events}


def test_node_retarget_and_metadata_move():
    tr, store = _tracker({})
    node = _node(5, "Firefox", 1)
    node["info"]["props"]["target.object"] = "Arctis_Media"
    tr.apply([_client(1, "x", 1), node])
    meta = {"id": 9, "type": "PipeWire:Interface:Metadata",
            "metadata": [{"subject": 0, "key": "default.audio.sink", "value": "a"}]}
    tr.apply([meta])
    tr.end_initial()
    node2 = json.loads(json.dumps(node))
    node2["info"]["props"]["target.object"] = "Arctis_Game"
    tr.apply([node2])
    meta2 = json.loads(json.dumps(meta))
    meta2["metadata"][0]["value"] = "b"
    tr.apply([meta2])
    assert [e.kind for e in store.events] == ["retarget:Node", "changed:default.audio.sink"]


# --- classification and role attribution ------------------------------------------

@pytest.mark.parametrize("argv,role", [
    (["/usr/bin/python", "/usr/bin/asm-daemon"], "daemon"),
    (["python3", "/x/bin/asm-router"], "router"),
    (["python", "-m", "arctis_sound_manager.scripts.stream_guard"], "guard"),
    (["python", "/usr/bin/asm-gui", "--systray"], "gui"),
    (["/usr/bin/pipewire"], "pipewire"),
    (["/usr/bin/pipewire", "-c", "filter-chain.conf"], "filter-chain"),
    (["/usr/bin/pipewire", "-c", "pipewire-pulse.conf"], "pipewire-pulse"),
    (["/usr/bin/wireplumber"], "wireplumber"),
    (["/usr/bin/pw-dump"], None),
    (["python", "other.py"], None),
    (["/usr/bin/pipewire", "-c", "something-else.conf"], None),
    ([], None),
])
def test_classify_cmdline(argv, role):
    assert classify_cmdline(argv) == role


# --- logs ----------------------------------------------------------------------------

def test_normalise_line_strips_timestamps_ids_and_hex():
    a = normalise_line("2026-12-15 22:10:01,123 [WARNING] pw 'Arctis_Game' id 42 at 0x7f3a")
    b = normalise_line("2026-12-15 22:10:09,999 [WARNING] pw 'Arctis_Game' id 977 at 0x1b")
    assert a == b
    assert "42" not in a


def _lines(role, text, stamps):
    return [LogLine(t, role, text.format(i=i)) for i, t in enumerate(stamps)]


def test_busiest_window_slides():
    assert busiest_window([0, 1, 2, 100, 101], 60) == 3
    assert busiest_window([], 60) == 0


def test_flood_detected_above_threshold_only():
    flood = _lines("daemon", "[WARNING] relink failed for node {i}", [i * 2.0 for i in range(20)])
    quiet = _lines("daemon", "[INFO] tick {i}", [0.0, 30.0, 59.0])
    out = analyse_logs(flood + quiet, duration=60, max_per_min=6)
    assert [f["kind"] for f in out] == ["log-flood"]
    assert out[0]["count"] == 20 and out[0]["rate"] == pytest.approx(20.0)


def test_traceback_reported_with_exception_line():
    raw = ["Traceback (most recent call last):", '  File "x.py", line 3, in f',
           "    boom()", "ValueError: bad 123"]
    lines = [LogLine(1.0 + i, "router", t) for i, t in enumerate(raw)]
    out = analyse_logs(lines, duration=60)
    assert len(out) == 1 and out[0]["kind"] == "traceback"
    assert out[0]["key"].startswith("ValueError: bad")


# --- resources -------------------------------------------------------------------------

def _series(fds, threads=None, rss=None, ticks_per_s=0.0, step=2.0):
    n = len(fds)
    threads = threads or [4] * n
    rss = rss or [50_000] * n
    return Series("daemon", 1, [Sample(i * step, int(i * step * ticks_per_s * 100), rss[i],
                                       threads[i], fds[i]) for i in range(n)])


def test_growth_is_last_quartile_minus_first():
    assert growth([1, 1, 1, 1, 5, 5, 5, 5]) == 4


def test_fd_leak_detected_and_flat_series_clean():
    leak = judge_series(_series(list(range(20, 60))), 80, ResourceLimits())
    assert [v["kind"] for v in leak] == ["fd-growth"]
    assert judge_series(_series([20] * 40), 80, ResourceLimits()) == []


def test_thread_rss_and_cpu_budget():
    n = 40
    s = _series([20] * n, threads=[4] * 10 + [4 + i // 3 for i in range(30)],
                rss=[50_000 + i * 2_000 for i in range(n)], ticks_per_s=0.05)
    kinds = {v["kind"] for v in judge_series(s, 80, ResourceLimits())}
    assert {"thread-growth", "rss-growth", "cpu"} <= kinds


def test_rules_wrap_resource_violations_as_s2():
    out = judge_s2([_series(list(range(20, 60)))], 80)
    assert out[0].rule == "S2" and out[0].kind == "fd-growth"


# --- S1 rules ----------------------------------------------------------------------------

def test_s1_counts_by_role_and_ignores_unjudged():
    store = EventStore()
    for _ in range(5):
        store.add("graph", "daemon", "added:Client", "pw-dump", "Client #1")
    store.add("graph", "unattributed", "added:Client", "firefox")
    store.add("proc", "daemon", "spawn", "pw-dump", "pid 1")
    t = Target(judge_unattributed=False)
    found = judge_s1(store.events, 60, t)
    keys = {(f.role, f.kind, f.key): f for f in found}
    assert keys[("daemon", "added Client", "pw-dump")].count == 5
    assert keys[("daemon", "added Client", "pw-dump")].rate == pytest.approx(5.0)
    assert ("unattributed", "added Client", "firefox") not in keys
    t.judge_unattributed = True
    assert any(f.role == "unattributed" for f in judge_s1(store.events, 60, t))


def test_service_events_only_mutating_verbs_with_caller_role():
    recs = [{"ts": 1.0, "argv": ["--user", "restart", "filter-chain"],
             "caller": [{"pid": 9, "comm": "x", "role": ""}, {"pid": 8, "comm": "y", "role": "daemon"}]},
            {"ts": 2.0, "argv": ["--user", "is-active", "pipewire"], "caller": []}]
    assert service_events(recs) == [(1.0, "daemon", "restart", "filter-chain")]


def test_s3_wrapper():
    lines = [LogLine(i, "gui", "same line") for i in range(30)]
    assert judge_s3(lines, 60, Thresholds())[0].rule == "S3"


# --- baseline and report ---------------------------------------------------------------------

def test_baseline_marks_tracked_and_report_counts_untracked(tmp_path):
    f1 = Finding("S1", "daemon", "process spawned", "/usr/bin/pw-dump", 30, 30.0, ["pid 1"])
    f2 = Finding("S3", "router", "traceback", "KeyError: x", 1)
    base = tmp_path / "known.yaml"
    base.write_text("known:\n  - rule: S1\n    match: 'daemon .*pw-dump'\n"
                    "    reason: loopback watchdog\n    issue: '#999'\n")
    apply_baseline([f1, f2], load_baseline(base))
    assert f1.tracked and f1.issue == "#999" and not f2.tracked
    assert untracked([f1, f2]) == [f2]
    report = build_report([f1, f2], {"scenario": "idle"})
    assert "1 untracked violation(s), 1 tracked" in report
    assert "TRACKED" in report and "[router]" in report
    assert json.loads(to_json([f1, f2]))["findings"][0]["tracked"] is True


def test_baseline_rule_must_match_and_empty_file_is_fine(tmp_path):
    f = Finding("S2", "gui", "fd-growth", "20 -> 90 fds")
    assert not BaselineEntry("S1", "gui").applies(f)
    assert BaselineEntry("S2", r"fd-growth").applies(f)
    empty = tmp_path / "k.yaml"
    empty.write_text("known: []\n")
    assert load_baseline(empty) == []
    assert load_baseline(tmp_path / "missing.yaml") == []


def test_shipped_baseline_parses():
    load_baseline(ROOT / "oracle" / "known.yaml")


# --- files, dbus, normalisation, shim -------------------------------------------------------------

def test_inotify_line_and_snapshot_diff(tmp_path):
    assert parse_inotify_line("17|CLOSE_WRITE,CLOSE|/a/b.yaml\n") == ("CLOSE_WRITE,CLOSE", "/a/b.yaml")
    assert parse_inotify_line("garbage") is None
    (tmp_path / "a").write_text("1")
    before = snapshot([str(tmp_path)], [])
    (tmp_path / "a").write_text("22")
    (tmp_path / "b").write_text("x")
    after = snapshot([str(tmp_path)], [])
    assert sorted(diff_snapshots(before, after)) == [(str(tmp_path / "a"), "rewritten"),
                                                     (str(tmp_path / "b"), "created")]


def test_dbus_header_parsing():
    line = ("signal time=1.5 sender=:1.7 -> destination=(null destination) serial=3 "
            "path=/x; interface=org.a.B; member=Changed")
    assert parse_header(line) == (":1.7", "org.a.B.Changed")
    assert parse_header("   string \"x\"") is None


def test_normalise_argv_truncates_and_replaces_numbers():
    assert normalise_argv(["pw-top", "-n", "1"]) == "pw-top -n N"
    assert normalise_argv(list("abcdefgh")).endswith("...")


def test_target_alias_prefers_longest_prefix():
    t = Target(path_aliases={"/b": "<bench>", "/b/home": "$HOME"})
    assert t.alias("/b/home/.config/x") == "$HOME/.config/x"


def test_systemctl_shim_verbs(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    sdir = units.state_dir()
    sdir.mkdir()
    (sdir / "units.json").write_text(json.dumps(
        {"arctis-manager": {"argv": ["sleep", "30"], "log": str(tmp_path / "l.log")}}))
    out = io.StringIO()
    assert units.run_systemctl(["--user", "is-active", "arctis-manager"], out) == 3
    assert units.run_systemctl(["--user", "start", "arctis-manager.service"], out) == 0
    try:
        out = io.StringIO()
        assert units.run_systemctl(["--user", "is-active", "arctis-manager"], out) == 0
        assert out.getvalue().strip() == "active"
        out = io.StringIO()
        units.run_systemctl(["--user", "show", "arctis-manager", "-p", "NRestarts"], out)
        assert out.getvalue().strip() == "NRestarts=0"
        first = units.pid_of("arctis-manager")
        assert units.run_systemctl(["--user", "restart", "arctis-manager"], out) == 0
        assert units.pid_of("arctis-manager") not in (None, first)
    finally:
        units.run_systemctl(["--user", "stop", "arctis-manager"], out)
    assert units.pid_of("arctis-manager") is None
    assert units.run_systemctl(["--user", "start", "nope"], io.StringIO()) == 5
    assert units.run_systemctl(["--user", "daemon-reload"], io.StringIO()) == 0


def test_baseline_entry_limited_to_a_scenario(tmp_path):
    """The xrun watch's pw-top is expected while an app plays (streams) but
    still a violation at rest (idle): an entry can be scoped to one scenario."""
    known = tmp_path / "known.yaml"
    known.write_text(
        "known:\n"
        "  - rule: S1\n"
        "    scenario: streams\n"
        "    match: '^daemon process spawned .*pw-top'\n"
        "    reason: xrun watch\n")
    base = load_baseline(known)
    assert base[0].scenario == "streams"
    for scenario, tracked in (("streams", True), ("idle", False), ("", False)):
        f = Finding("S1", "daemon", "process spawned", "/usr/bin/pw-top -b -n N")
        apply_baseline([f], base, scenario)
        assert f.tracked is tracked, scenario


def test_repo_known_yaml_keeps_pw_top_a_violation_at_rest():
    base = load_baseline(ROOT / "oracle/known.yaml")
    at_rest = Finding("S1", "daemon", "process spawned", "/usr/bin/pw-top -b -n N")
    apply_baseline([at_rest], base, "idle")
    assert not at_rest.tracked
