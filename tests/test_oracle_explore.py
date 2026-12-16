"""Unit tests for the oracle explorer: plan, replay, G1 and G6 (no namespaces)."""
from __future__ import annotations

import array
import json
import math
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from oracle.explore import g6, plan  # noqa: E402
from oracle.explore.g1 import check_g1  # noqa: E402
from oracle.explore.model import Model, read_model  # noqa: E402
from oracle.observe.findings import Finding, build_report, to_json  # noqa: E402


# ---- plan / replay ------------------------------------------------------------

def test_plan_is_deterministic():
    assert plan.plan(7, 40) == plan.plan(7, 40)
    assert plan.plan(7, 40) != plan.plan(8, 40)


def test_plan_prefix_is_stable():
    """A shorter run of the same seed is a prefix: reproducers stay valid."""
    assert plan.plan(3, 10) == plan.plan(3, 30)[:10]


def test_plan_is_coherent():
    """Never stops an app that is not running, never replugs a plugged device."""
    for seed in range(30):
        apps, unplugged = set(), set()
        for a in plan.plan(seed, 60):
            p = a["params"]
            if a["kind"] == "app_start":
                apps.add(p["id"])
            elif a["kind"] == "app_stop":
                assert p["id"] in apps
                apps.discard(p["id"])
            elif a["kind"] == "route":
                assert p["id"] in apps
            elif a["kind"] == "device_unplug":
                assert p["device"] not in unplugged
                unplugged.add(p["device"])
            elif a["kind"] == "device_replug":
                assert p["device"] in unplugged
                unplugged.discard(p["device"])
            elif a["kind"] in ("spatial", "preset"):
                pass


def test_plan_kinds_known():
    kinds = {a["kind"] for s in range(20) for a in plan.plan(s, 80)}
    assert {"volume", "mute", "app_start", "restart", "device_unplug", "device_replug"} <= kinds


def test_replay_from_run_json(tmp_path):
    acts = plan.plan(5, 6)
    f = tmp_path / "run.json"
    f.write_text(json.dumps({"findings": [], "explore": {"seed": 5, "actions": acts, "log": []}}))
    seed, back = plan.load_replay(f)
    assert seed == 5 and back == acts


def test_replay_from_bare_list_and_reindexes(tmp_path):
    f = tmp_path / "a.json"
    f.write_text(json.dumps([{"kind": "repair", "params": {}}, {"kind": "mute", "idx": 9,
                                                                 "params": {"channel": "game", "on": True}}]))
    seed, back = plan.load_replay(f)
    assert seed is None
    assert [a["idx"] for a in back] == [0, 1]


def test_replay_rejects_garbage(tmp_path):
    f = tmp_path / "bad.json"
    f.write_text(json.dumps({"explore": {"actions": [1, 2]}}))
    with pytest.raises(ValueError):
        plan.load_replay(f)
    f.write_text(json.dumps({"nothing": 1}))
    with pytest.raises(ValueError):
        plan.load_replay(f)


# ---- G1 --------------------------------------------------------------------------

def node(i, name, cls, group="", **props):
    p = {"node.name": name, "media.class": cls}
    if group:
        p["node.link-group"] = group
    p.update(props)
    return {"id": i, "type": "PipeWire:Interface:Node", "info": {"props": p, "state": "running"}}


def link(i, a, b, state="active", oport=None, iport=None):
    return {"id": i, "type": "PipeWire:Interface:Link",
            "info": {"output-node-id": a, "input-node-id": b, "state": state,
                     "output-port-id": oport if oport is not None else 1000 + i,
                     "input-port-id": iport if iport is not None else 2000 + i}}


def port(i):
    return {"id": i, "type": "PipeWire:Interface:Port", "info": {"props": {}}}


def simple_graph():
    """Three channels straight onto bench_headset (simple mode)."""
    objs = [node(31, "bench_headset", "Audio/Sink"), node(32, "bench_hdmi", "Audio/Sink")]
    for n, ch in enumerate(("Game", "Chat", "Media")):
        a, b = 70 + 2 * n, 71 + 2 * n
        objs += [node(a, f"Arctis_{ch}_sink_out", "Stream/Output/Audio", f"lb-{n}"),
                 node(b, f"Arctis_{ch}", "Audio/Sink", f"lb-{n}"),
                 link(90 + n, a, 31)]
    return objs


def all_ports(objs):
    ids = set()
    for o in objs:
        if o["type"].endswith("Link"):
            ids |= {o["info"]["output-port-id"], o["info"]["input-port-id"]}
    return [port(i) for i in ids]


M = Model(generic_output="bench_headset")


def kinds(vs):
    return sorted((v.kind, v.key) for v in vs)


def test_g1_complete_simple_chain_ok():
    g = simple_graph()
    assert check_g1(g + all_ports(g), M) == []


def test_g1_complete_sonar_chain_through_eq_ok():
    g = simple_graph()
    g = [o for o in g if not (o["type"].endswith("Link") and o["info"]["output-node-id"] == 70)]
    g += [node(100, "effect_input.sonar-game-eq", "Audio/Sink", "fc-g"),
          node(101, "effect_output.sonar-game-eq", "Stream/Output/Audio", "fc-g"),
          link(50, 70, 100), link(51, 101, 31)]
    assert check_g1(g + all_ports(g), M) == []


def test_g1_missing_link_is_no_path():
    g = [o for o in simple_graph() if o["id"] != 90]          # Game's only link
    assert ("no-path", "game") in kinds(check_g1(g + all_ports(g), M))


def test_g1_error_link_does_not_count():
    g = simple_graph()
    for o in g:
        if o["id"] == 90:
            o["info"]["state"] = "error"
    assert ("no-path", "game") in kinds(check_g1(g + all_ports(g), M))


def test_g1_eq_chain_missing_middle_link():
    g = simple_graph()
    g = [o for o in g if not (o["type"].endswith("Link") and o["info"]["output-node-id"] == 70)]
    g += [node(100, "effect_input.sonar-game-eq", "Audio/Sink", "fc-g"),
          node(101, "effect_output.sonar-game-eq", "Stream/Output/Audio", "fc-g"),
          link(50, 70, 100)]                                    # EQ output not linked on
    assert ("no-path", "game") in kinds(check_g1(g + all_ports(g), M))


def test_g1_duplicate_node():
    g = simple_graph() + [node(200, "Arctis_Media", "Audio/Sink")]
    assert ("duplicate-node", "Arctis_Media") in kinds(check_g1(g + all_ports(g), M))


def test_g1_foreign_duplicates_are_not_ours():
    g = simple_graph() + [node(200, "firefox", "Stream/Output/Audio"),
                          node(201, "firefox", "Stream/Output/Audio")]
    assert check_g1(g + all_ports(g), M) == []


def test_g1_dangling_link_node_and_port():
    g = simple_graph() + [link(60, 70, 999)]
    out = check_g1(g + all_ports(g), M)
    assert any(v.kind == "dangling-link" and v.key == "link-60" for v in out)
    g = simple_graph()
    ports = [p for p in all_ports(g) if p["id"] != 2000 + 90]   # input port of link 90 is gone
    assert any(v.kind == "dangling-link" and v.key == "link-90" for v in check_g1(g + ports, M))


def test_g1_loopback_target_that_is_gone():
    g = simple_graph()
    g[2]["info"]["props"]["target.object"] = "no_such_device"
    assert any(v.kind == "dangling-link" and v.key == "target-Arctis_Game_sink_out"
               for v in check_g1(g + all_ports(g), M))


def test_g1_missing_channel_sink():
    g = [o for o in simple_graph() if o["id"] not in (72, 73, 91)]    # Chat gone
    out = kinds(check_g1(g + all_ports(g), M))
    assert ("missing-sink", "chat") in out


def test_g1_aux_only_when_enabled():
    g = simple_graph()
    g += [node(110, "Arctis_Aux_sink_out", "Stream/Output/Audio", "lb-a"),
          node(111, "Arctis_Aux", "Audio/Sink", "lb-a"), link(95, 110, 31)]
    assert ("unexpected-node", "Arctis_Aux") in kinds(check_g1(g + all_ports(g), M))
    on = Model(generic_output="bench_headset", aux_enabled=True)
    assert check_g1(g + all_ports(g), on) == []
    off_graph = simple_graph()
    assert ("missing-sink", "aux") in kinds(check_g1(off_graph + all_ports(off_graph), on))


def test_g1_channel_output_other_device_and_wrong_device():
    g = simple_graph()
    m = Model(generic_output="bench_headset", channel_outputs={"media": "bench_hdmi"})
    out = kinds(check_g1(g + all_ports(g), m))
    assert ("no-path", "media") in out                    # still on the headset only
    g = [o for o in g if o["id"] != 92] + [link(92, 74, 32)]     # moved to hdmi
    assert check_g1(g + all_ports(g), m) == []
    g += [link(93, 74, 31)]                               # and still on the headset
    assert ("wrong-device", "media") in kinds(check_g1(g + all_ports(g), m))


def test_g1_absent_device_is_not_a_path_violation():
    g = [o for o in simple_graph() if o["id"] != 31 and not o["type"].endswith("Link")]
    assert check_g1(g, M) == []                           # headset unplugged: ASM waits


def test_g1_renamed_channel_output_falls_back_to_headset():
    """A saved device that is not in the graph means the headset."""
    g = simple_graph()
    m = Model(generic_output="bench_headset", channel_outputs={"media": "gone_sink"})
    assert check_g1(g + all_ports(g), m) == []


def test_read_model(tmp_path):
    cfg = tmp_path
    (cfg / "settings").mkdir()
    (cfg / "settings" / "general_settings.yaml").write_text(
        "aux_enabled: true\ngeneric_output_device: bench_headset\n")
    (cfg / ".eq_mode").write_text("sonar\n")
    (cfg / "channel_output_devices.json").write_text(json.dumps({"game": "bench_hdmi"}))
    (cfg / "sonar_spatial_audio.json").write_text(json.dumps({"enabled": False}))
    m = read_model(cfg)
    assert m.aux_enabled and m.eq_mode == "sonar"
    assert m.enabled_channels() == ["game", "chat", "media", "aux"]
    assert m.wanted_device("game") == "bench_hdmi" and m.wanted_device("chat") == "bench_headset"
    assert not m.spatial_on("game") and m.spatial_on("media")


# ---- G6 --------------------------------------------------------------------------

def stereo(values):
    out = array.array("f")
    for v in values:
        out.append(v)
        out.append(v)
    return out


def sine(seconds, peak_db, rate=48000):
    amp = 10 ** (peak_db / 20)
    return stereo([amp * math.sin(2 * math.pi * 1000 * i / rate) for i in range(int(seconds * rate))])


def test_tone_is_minus_20_peak():
    t = g6.tone_samples(1.0)
    assert len(t) == 2 * 48000
    assert max(t) == pytest.approx(0.1, abs=1e-3)
    a = g6.analyse(t)
    assert a["peak_db"] == pytest.approx(-20.0, abs=0.1)
    assert a["rms_db"] == pytest.approx(g6.TONE_RMS_DB, abs=0.2)


def test_analyse_silence():
    a = g6.analyse(array.array("f", bytes(4 * 2 * 48000)))
    assert a["rms_db"] < -200 and a["active_s"] == 0.0
    assert g6.analyse(array.array("f"))["rms_db"] < -200


def test_analyse_ignores_the_silence_around_the_tone():
    buf = stereo([0.0] * 24000) + sine(1.0, -20) + stereo([0.0] * 24000)
    a = g6.analyse(buf)
    assert a["rms_db"] == pytest.approx(g6.TONE_RMS_DB, abs=0.5)
    assert 0.8 <= a["active_s"] <= 1.1


def test_analyse_clipping_peak():
    a = g6.analyse(sine(0.5, 0.0))
    assert a["peak_db"] >= -0.1


def test_bytes_roundtrip():
    t = g6.tone_samples(0.1)
    assert list(g6.samples_from_bytes(g6.tone_bytes(seconds=0.1))) == list(t)


def judge(measured_rms, peak=-20.0, **kw):
    base = dict(baseline_rms=g6.TONE_RMS_DB, vol_now=1.0, vol_base=1.0, muted=False, wide=False)
    base.update(kw)
    return g6.judge_tone("game", "bench_headset", {"rms_db": measured_rms, "peak_db": peak}, **base)


def test_g6_nominal_ok():
    assert judge(-23.0) == []


def test_g6_silence_on_audible_channel():
    out = judge(-240.0, peak=-240.0)
    assert [v.kind for v in out] == ["silence"]


def test_g6_silence_is_fine_when_muted_or_volume_zero():
    assert judge(-240.0, muted=True) == []
    assert judge(-240.0, vol_now=0.0) == []


def test_g6_silence_is_fine_when_expected_inaudible():
    assert judge(-240.0, vol_now=0.002, vol_base=1.0) == []     # about -54 dB below the tone


def test_g6_clipping():
    out = judge(-23.0, peak=-0.05)
    assert [v.kind for v in out] == ["clipping"]


def test_g6_expectation_follows_volume():
    vol = 0.5
    exp = g6.TONE_RMS_DB + 20 * math.log10(vol)
    assert judge(exp, vol_now=vol) == []
    assert [v.kind for v in judge(exp - 9.0, vol_now=vol)] == ["level"]     # attenuated twice


def test_g6_level_tolerance_narrow_and_wide():
    assert [v.kind for v in judge(-23.0 - 6.0)] == ["level"]
    assert judge(-23.0 - 6.0, wide=True) == []
    assert [v.kind for v in judge(-23.0 + 15.0, wide=True)] == ["level"]
    assert judge(-23.0 + 2.5) == []


def test_g6_unusable_baseline_falls_back_to_nominal():
    assert judge(-23.0, baseline_rms=-240.0) == []
    assert judge(-23.0, baseline_rms=None) == []


def test_node_volume_from_props():
    params = {"Props": [{"volume": 1.0, "mute": False, "channelVolumes": [0.125, 0.125]}]}
    assert g6.node_volume(params) == (0.125, False)
    assert g6.node_volume({"Props": [{"volume": 0.5, "mute": True}]}) == (0.5, True)
    assert g6.node_volume({}) == (1.0, False)


# ---- report ------------------------------------------------------------------------

def test_report_and_json_carry_the_reproducer():
    f = Finding("G1", "graph", "no-path", "game", 2, 0.0, ["after #3: x"])
    f.reproducer = {"seed": 9, "action_index": 3, "preceding": ["#2 volume game", "#3 restart"],
                    "actions": [{"idx": 3}]}
    text = build_report([f], {"explore": "4 actions, seed 9"}, {})
    assert "G1  graph integrity" in text and "reproduce: seed=9 action #3" in text
    assert "G6  real sound" in text                      # explorer ran: section shown even if empty
    data = json.loads(to_json([f], {}, {}, {"seed": 9, "actions": [], "log": []}))
    assert data["findings"][0]["reproducer"]["seed"] == 9 and data["explore"]["seed"] == 9


def test_g1_sonar_chain_with_internal_stages():
    """Filter-chain stages are Audio/Sink/Internal: eq -> surround-levels -> downmix -> device."""
    g = simple_graph()
    g = [o for o in g if not (o["type"].endswith("Link") and o["info"]["output-node-id"] == 70)]
    g += [node(100, "effect_input.sonar-game-eq", "Audio/Sink/Internal", "fc-1"),
          node(101, "effect_output.sonar-game-eq", "Stream/Output/Audio", "fc-1"),
          node(102, "effect_input.sonar-game-downmix", "Audio/Sink/Internal", "fc-2"),
          node(103, "effect_output.sonar-game-downmix", "Stream/Output/Audio", "fc-2"),
          link(50, 70, 100), link(51, 101, 102), link(52, 103, 31)]
    assert check_g1(g + all_ports(g), M) == []
