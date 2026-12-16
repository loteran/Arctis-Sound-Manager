"""Behaviour watch: quiet windows and the S1/S2/S3 judgement on synthetic data."""
import logging

from arctis_sound_manager.watch.counters import Entry
from arctis_sound_manager.watch.judge import (Limits, LogFloodHandler, Sample,
                                              describe, judge_s1, judge_s2,
                                              judge_s3)

L = Limits()


def spawns(key, times):
    return [Entry(t, "spawn", key) for t in times]


def test_idle_spawns_are_flagged_with_rate():
    es = spawns("pw-dump", [100, 200, 300, 400, 500])
    out = judge_s1(es, now=600, limits=L, observed_s=600)
    assert out and out[0]["key"] == "pw-dump" and out[0]["count"] == 5
    assert out[0]["per_min"] == 0.5


def test_below_min_count_is_not_flagged():
    assert judge_s1(spawns("x", [100, 200]), 300, L, 300) == []


def test_user_action_suppresses():
    es = spawns("pw-dump", [100, 200, 300])
    es += [Entry(t - 5, "user", "dbus:SetSetting") for t in (100, 200, 300)]
    assert judge_s1(es, 400, L, 400) == []


def test_asm_repair_and_device_event_suppress_only_within_quiet_window():
    es = spawns("pactl", [100, 101, 102, 1000, 1060, 1120])
    es.append(Entry(90, "asm", "repair:filter-chain"))
    out = judge_s1(es, 1200, L, 1200)
    assert len(out) == 1 and out[0]["count"] == 3          # the later ones are not explained
    es += [Entry(t, "event", "device-connected") for t in (990, 1050, 1110)]
    assert judge_s1(es, 1200, L, 1200) == []


def test_marker_after_the_activity_does_not_explain_it():
    es = spawns("x", [100, 160, 220]) + [Entry(230, "user", "u")]
    assert len(judge_s1(es, 300, L, 300)) == 1


def test_a_single_burst_is_not_a_cadence():
    """The idle cut unlinks 14 links at once: one event, not a loop."""
    es = spawns("pw-cli destroy", [500 + i * 0.1 for i in range(14)])
    assert judge_s1(es, 1400, L, 900) == []
    # The same key recurring over three different minutes is one.
    es = spawns("pw-top -b -n", [100, 160, 220])
    assert len(judge_s1(es, 300, L, 300)) == 1


def test_connections_are_judged_like_spawns():
    es = [Entry(t, "dbus-open", "MessageBus.connect") for t in (100, 200, 300)]
    assert judge_s1(es, 400, L, 400)[0]["kind"] == "dbus-open"


def _series(n, step, **fn):
    return [Sample(i * step, fn.get("rss", lambda i: 50000)(i),
                   fn.get("thr", lambda i: 10)(i), fn.get("fds", lambda i: 30)(i))
            for i in range(n)]


def test_s2_flat_series_is_clean():
    assert judge_s2(_series(40, 60), 40 * 60, L) == []


def test_s2_growth_over_30_minutes_is_flagged():
    s = _series(40, 60, fds=lambda i: 30 + i, thr=lambda i: 10 + i // 5,
                rss=lambda i: 50000 + i * 1000)
    kinds = {f["kind"] for f in judge_s2(s, 40 * 60, L)}
    assert kinds == {"fd-growth", "thread-growth", "rss-growth"}


def test_s2_needs_a_long_enough_span():
    s = _series(10, 60, fds=lambda i: 30 + 5 * i)
    assert judge_s2(s, 600, L) == []


def test_s3_log_flood():
    h = LogFloodHandler()
    log = logging.getLogger("floodtest")
    log.setLevel(logging.DEBUG)
    log.addHandler(h)
    try:
        for i in range(100):
            log.warning("retry %d failed", i)
        log.info("once")
    finally:
        log.removeHandler(h)
    out = judge_s3(h.drain(), 60.0, L)
    assert len(out) == 1 and out[0]["count"] == 100
    assert "retry %d failed" in out[0]["key"]
    assert h.drain() == {}
    assert "log flood" in describe(out[0])
