"""--from-report / --from-dir: seeding the bench HOME from a user's bug report."""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from oracle.bench import report_seed  # noqa: E402
from oracle.bench.provision import SETTINGS  # noqa: E402

FIX = Path(__file__).parent / "fixtures"
REPORT = (FIX / "bug_report_trimmed.md").read_text()
CONF_DIR = ".config/pipewire/filter-chain.conf.d"


def test_report_fixture_has_nothing_personal():
    import re
    # Every home path and host name was replaced by neutral values.
    assert set(re.findall(r"/home/([^/\s'\"`]+)", REPORT)) <= {"user"}
    hosts = set(re.findall(r"^\w{3} \d+ [\d:]+ (\S+) ", REPORT, re.M))
    assert hosts <= {"host"}


def test_settings_are_sanitized():
    plan = report_seed.parse_report(REPORT)
    assert plan.settings["theme"] == "arctic"
    assert plan.settings["headset_idle_off_minutes"] == 60
    for k in ("preferred_device", "generic_output_device", "external_output_device",
              "redirect_audio_on_disconnect_node", "oled_show_weather_city", "weather_lat"):
        assert k not in plan.settings
    dropped = " ".join(plan.dropped_keys)
    assert "preferred_device" in dropped and "weather_lat (redacted)" in dropped
    assert plan.settings["micro_input_source"] == "__auto__"
    assert "micro_alt_source" not in plan.settings       # "__manual__" names a real device


def test_old_media_conf_is_restored_and_targets_rewritten():
    plan = report_seed.parse_report(REPORT)
    media = plan.files[f"{CONF_DIR}/sonar-media-eq.conf"]
    assert media.strip() == (FIX / "sonar-media-eq-pre-1.2.24.conf").read_text().strip()
    chat = plan.files[f"{CONF_DIR}/sonar-chat-eq.conf"]
    assert "alsa_output" not in chat and 'node.target         = "bench_headset"' in chat
    assert any("sonar-chat-eq.conf: alsa_output.usb-SteelSeries" in r and "bench_headset" in r
               for r in plan.rewritten)


def test_backup_and_truncated_confs_are_skipped_not_fatal():
    plan = report_seed.parse_report(REPORT)
    assert f"{CONF_DIR}/sonar-output-eq.conf.bak" not in plan.files
    assert f"{CONF_DIR}/sonar-truncated-eq.conf" not in plan.files
    assert f"{CONF_DIR}/sonar-output-eq.conf" not in plan.files       # cut mid-block
    text = " | ".join(plan.skipped)
    assert "sonar-output-eq.conf.bak" in text and "truncated" in text and "unbalanced" in text


def test_truncated_routing_overrides_are_recovered():
    plan = report_seed.parse_report(REPORT)
    data = json.loads(plan.files[".config/arctis_manager/routing_overrides.json"])
    assert data["Game One.exe"] == "Arctis_Game"
    assert data["chiaki-ng"] == "bench_hdmi"
    assert "l.exe" not in data                       # the cut-off first entry is lost
    assert any("head cut" in s for s in plan.skipped)


def test_garbage_report_is_never_fatal():
    for text in ("", "## ASM settings (redacted)\n```json\n{ \"a\": \n", "no headings at all",
                 "## ASM filter-chain configs\n### x.conf\n```\n{{{\n```\n"):
        plan = report_seed.parse_report(text)
        assert plan.skipped
        assert not plan.files or all(report_seed.safe_rel(p) for p in plan.files)


def test_apply_writes_only_under_home_and_bench_keeps_hardware_keys(tmp_path):
    plan = report_seed.parse_report(REPORT, "report:x")
    merged = report_seed.apply(plan, tmp_path, SETTINGS)
    assert (tmp_path / CONF_DIR / "sonar-media-eq.conf").is_file()
    assert merged["generic_output_device"] == "bench_headset"
    assert merged["theme"] == "arctic"
    meta = plan.meta()
    assert meta["source"] == "report:x" and meta["files written"]
    assert meta["targets rewritten"] and meta["keys dropped"] and meta["sections skipped"]


def test_unsafe_paths_are_refused(tmp_path):
    plan = report_seed.SeedPlan(source="t", files={"../evil": "x", "/abs": "x", "ok/f": "y"})
    report_seed.apply(plan, tmp_path / "home", {})
    assert not (tmp_path / "evil").exists()
    assert (tmp_path / "home/ok/f").read_text() == "y"
    assert len(plan.skipped) == 2


def test_from_dir(tmp_path):
    d = tmp_path / "seed"
    (d / CONF_DIR).mkdir(parents=True)
    (d / CONF_DIR / "a.conf").write_text('node.target = "alsa_output.pci-0000_00_1f.3.analog-stereo"\n')
    (d / CONF_DIR / "a.conf.bak").write_text("x")
    (d / ".config/arctis_manager/settings").mkdir(parents=True)
    (d / report_seed.SETTINGS_REL).write_text("theme: arctic\npreferred_device: 1038:2290@1-1\n")
    plan = report_seed.load_dir(d)
    assert "bench_hdmi" in plan.files[f"{CONF_DIR}/a.conf"]
    assert plan.settings == {"theme": "arctic"}
    assert any("a.conf.bak" in s for s in plan.skipped)


def test_user_home_paths_point_at_the_bench_home(tmp_path):
    plan = report_seed.parse_report(REPORT)
    report_seed.apply(plan, tmp_path, SETTINGS)
    out = (tmp_path / CONF_DIR / "sonar-media-eq.conf").read_text()
    assert "/home/user" not in out
    plan2 = report_seed.SeedPlan(source="t", files={
        "x.conf": 'filename = "/home/someone/.local/share/pipewire/hrir_hesuvi/hrir.wav"\n'})
    report_seed.apply(plan2, tmp_path, {})
    assert f'"{tmp_path}/.local/share/pipewire/hrir_hesuvi/hrir.wav"' in (tmp_path / "x.conf").read_text()
    assert any("home path /home/someone" in r for r in plan2.rewritten)


def test_sonar_confs_imply_sonar_mode():
    plan = report_seed.parse_report(REPORT)
    assert plan.files[report_seed.EQ_MODE_REL] == "sonar"
    assert plan.meta()["inferred"]
    assert report_seed.EQ_MODE_REL not in report_seed.parse_report("## Environment\nx\n").files


# --- G7 (the detector that makes a seeded old conf visible) -----------------

def _node(i, name):
    return {"id": i, "type": "PipeWire:Interface:Node", "info": {"props": {"node.name": name}}}


def _port(i, node, direction):
    return {"id": i, "type": "PipeWire:Interface:Port",
            "info": {"direction": direction, "props": {"node.id": node}}}


def _link(i, onode, inode, state="active"):
    return {"id": i, "type": "PipeWire:Interface:Link",
            "info": {"output-node-id": onode, "input-node-id": inode, "output-port-id": 100 + i,
                     "input-port-id": 200 + i, "state": state}}


def _chain(out_ports):
    dump = [_node(1, "effect_input.sonar-media-eq"), _node(2, "effect_output.sonar-media-eq"),
            _node(3, "Arctis_Media_sink_out")]
    dump += [_port(10 + k, 1, "input") for k in range(8)]
    dump += [_port(30 + k, 2, "output") for k in range(out_ports)]
    dump.append(_link(1, 3, 1))
    return dump


def test_g7_flags_a_chain_with_no_or_missing_output_ports():
    from oracle.explore.g1 import check_g7
    assert check_g7(_chain(8)) == []
    assert [v.kind for v in check_g7(_chain(0))] == ["no-ports"]
    partial = check_g7(_chain(2))
    assert [v.kind for v in partial] == ["partial-ports"] and "2 output" in partial[0].detail


def test_g7_ignores_a_chain_nobody_feeds():
    from oracle.explore.g1 import check_g7
    dump = [d for d in _chain(0) if d["type"] != "PipeWire:Interface:Link"]
    assert check_g7(dump) == []


def test_g7_files_flags_an_unrebuilt_old_conf(tmp_path):
    from oracle.explore.g1 import check_g7_files
    (tmp_path / "sonar-media-eq.conf").write_text((FIX / "sonar-media-eq-pre-1.2.24.conf").read_text())
    (tmp_path / "sonar-game-eq.conf").write_text("# Auto-generated by Arctis Sound Manager\n# ASM-CONF-VERSION: 6\n")
    (tmp_path / "sonar-chat-eq.conf").write_text("# written by the user\n")
    (tmp_path / "sonar-micro-eq.conf").write_text("# Auto-generated by Arctis Sound Manager\n")
    (tmp_path / "sonar-media-eq.conf.bak").write_text("# Auto-generated by Arctis Sound Manager\n")
    v = check_g7_files(tmp_path)
    assert [(x.rule, x.kind, x.key) for x in v] == [("G7", "outdated-conf", "sonar-media-eq.conf")]
    assert check_g7_files(tmp_path / "absent") == []
