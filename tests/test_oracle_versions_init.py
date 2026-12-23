"""Oracle bench: alternative versions, fake dinit/OpenRC, userns preflight.

No namespaces and no PipeWire: the pure helpers, the fake init tools against a
fake units table, and oracle/preflight.sh against fake /proc/sys values.
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from oracle.bench import orchestrator, provision, units, versions  # noqa: E402
from oracle.observe.rules import service_events  # noqa: E402


# --- option parsing ---------------------------------------------------------------

def test_options_defaults_and_values():
    a = orchestrator.parse_args([])
    assert (a.wireplumber, a.pipewire, a.init, a.steamos_dsp) == (None, None, "systemd", False)
    a = orchestrator.parse_args(["--wireplumber", "0.5.14", "--pipewire", "1.0.5",
                                 "--init", "dinit", "--steamos-dsp"])
    assert (a.wireplumber, a.pipewire, a.init, a.steamos_dsp) == ("0.5.14", "1.0.5", "dinit", True)


def test_option_init_rejects_unknown():
    with pytest.raises(SystemExit):
        orchestrator.parse_args(["--init", "runit"])


# --- build plan, prefixes, environment ----------------------------------------------

def test_plan_host_stack_builds_nothing():
    p = versions.plan(None, None)
    assert p["builds"] == [] and p["pw_name"] is None and p["wp_name"] is None


def test_plan_wireplumber_only_uses_host_pipewire():
    p = versions.plan("0.5.14", None)
    assert p["builds"] == [("wireplumber", "0.5.14", None)]
    assert p["wp_name"] == "wireplumber-0.5.14" and p["pw_name"] is None


def test_plan_pipewire_picks_the_era_session_manager():
    p = versions.plan(None, "1.0.5")
    assert p["builds"] == [("pipewire", "1.0.5", None), ("wireplumber", "0.5.14", "pipewire-1.0.5")]
    assert p["wp_name"] == "wireplumber-0.5.14+pipewire-1.0.5"
    q = versions.plan(None, "0.3.48")
    assert q["wp_version"] == "0.4.5"
    assert q["builds"][-1] == ("wireplumber", "0.4.5", "pipewire-0.3.48")


def test_plan_both():
    p = versions.plan("0.5.17", "1.0.5")
    assert p["wp_name"] == "wireplumber-0.5.17+pipewire-1.0.5"


@pytest.mark.parametrize("bad", ["0.5", "latest", "0.5.14-rc1", "", "1.0.x"])
def test_plan_rejects_bad_versions(bad):
    with pytest.raises(versions.VersionError):
        versions.plan(bad or "x", None)


def test_stack_env_points_everything_at_the_prefixes(tmp_path):
    pw, wp = tmp_path / "pipewire-1.0.5", tmp_path / "wp"
    (wp / "lib" / "wireplumber-0.5").mkdir(parents=True)
    env = versions.stack_env({"PATH": "/usr/bin", "LD_LIBRARY_PATH": "/x"}, str(pw), str(wp),
                             "/home/b/.config")
    assert env["PATH"].split(":")[:3] == [str(wp / "bin"), str(pw / "bin"), "/usr/bin"] or \
        env["PATH"].split(":")[:3] == [str(pw / "bin"), str(wp / "bin"), "/usr/bin"]
    assert env["SPA_PLUGIN_DIR"] == str(pw / "lib/spa-0.2")
    assert env["PIPEWIRE_MODULE_DIR"] == str(pw / "lib/pipewire-0.3")
    assert env["WIREPLUMBER_MODULE_DIR"] == str(wp / "lib/wireplumber-0.5")
    assert env["WIREPLUMBER_DATA_DIR"] == str(wp / "share/wireplumber")
    # the bench's own config stays ahead of the prefix's
    assert env["WIREPLUMBER_CONFIG_DIR"] == f"/home/b/.config/wireplumber:{wp}/share/wireplumber"
    assert "/x" in env["LD_LIBRARY_PATH"].split(":")


def test_stack_env_is_idempotent_and_host_is_untouched():
    env = {"PATH": "/usr/bin"}
    assert versions.stack_env(env, None, None) == env
    a = versions.stack_env(env, "/p", None)
    b = versions.stack_env(a, "/p", None)
    assert a["PATH"] == b["PATH"] and a["LD_LIBRARY_PATH"] == b["LD_LIBRARY_PATH"]


def test_bench_env_applies_prefixes(tmp_path, monkeypatch):
    monkeypatch.setenv("ORACLE_PW_PREFIX", "/cache/builds/pipewire-1.0.5")
    monkeypatch.setenv("ORACLE_WP_PREFIX", "")
    b = provision.Bench(tmp_path, ROOT)
    env = b.env()
    assert env["PATH"].startswith(f"/cache/builds/pipewire-1.0.5/bin:{tmp_path}/bin") or \
        "/cache/builds/pipewire-1.0.5/bin" in env["PATH"].split(":")
    assert env["PIPEWIRE_MODULE_DIR"].startswith("/cache/builds/pipewire-1.0.5")
    assert "WIREPLUMBER_DATA_DIR" not in env


@pytest.mark.parametrize("ver,name", [("0.5.14", "libwireplumber-0.5.so.0.514.0"),
                                      ("0.5.21", "libwireplumber-0.5.so.0.521.0"),
                                      ("0.4.5", "libwireplumber-0.4.so.0.405.0")])
def test_lib_overlay_name_matches_what_asm_parses(ver, name):
    import re
    assert versions.lib_overlay_name(ver) == name
    m = re.search(r"libwireplumber-0\.(\d+)\.so\.0\.(\d+)\.", name)   # pw_utils.wireplumber_version
    assert (0, int(m.group(1)), int(m.group(2)) % 100) == tuple(int(x) for x in ver.split("."))


def test_parse_tool_version():
    assert versions.parse_tool_version(
        "wireplumber\nCompiled with libwireplumber 0.5.14\nLinked with libwireplumber 0.5.14") == "0.5.14"
    assert versions.parse_tool_version("pw-dump\nCompiled with libpipewire 1.0.5\n") == "1.0.5"
    assert versions.parse_tool_version("nothing") is None


def test_check_versions_refuses_a_mismatch():
    a = orchestrator.parse_args(["--wireplumber", "0.5.14"])
    orchestrator.check_versions(a, {"wireplumber binary": "0.5.14"})
    with pytest.raises(orchestrator.BenchError):
        orchestrator.check_versions(a, {"wireplumber binary": "0.5.21"})


def test_steamos_conf_has_the_hide_parent_rule():
    assert "hide-parent = true" in versions.STEAMOS_DSP_CONF
    assert versions.STEAMOS_HIDDEN_NODE in versions.STEAMOS_DSP_CONF
    assert "node.software-dsp = required" in versions.STEAMOS_DSP_CONF


# --- pid 1 comm / init tools --------------------------------------------------------

def test_init_comm_and_tools_per_init():
    assert provision.INIT_COMM == {"systemd": "systemd", "dinit": "dinit", "openrc": "openrc-init"}
    assert set(provision.INIT_TOOLS) == {"systemd", "dinit", "openrc"}
    assert provision.INIT_TOOLS["dinit"] == ("dinitctl",)
    assert "systemctl" not in provision.INIT_TOOLS["dinit"] + provision.INIT_TOOLS["openrc"]
    # every comm fits the kernel's 15 characters
    assert all(len(c) <= 15 for c in provision.INIT_COMM.values())


def test_pid1_comm_follows_the_symlink_name(tmp_path):
    """run.sh executes inner.sh through a symlink named like the init."""
    real = tmp_path / "real.sh"
    real.write_text("#!/bin/sh\ncat /proc/$$/comm\n")
    real.chmod(0o755)
    for comm in provision.INIT_COMM.values():
        link = tmp_path / comm
        link.symlink_to(real)
        assert subprocess.run([str(link)], capture_output=True, text=True).stdout.strip() == comm


def test_write_wrappers_installs_only_the_chosen_init(tmp_path):
    for init, present in (("dinit", {"dinitctl"}), ("openrc", {"rc-service", "rc-update", "rc-status"}),
                          ("systemd", {"systemctl"})):
        b = provision.Bench(tmp_path / init, ROOT, init=init)
        provision.write_wrappers(b)
        found = {p.name for p in b.bin.iterdir()} & {"systemctl", "dinitctl", "rc-service",
                                                      "rc-update", "rc-status"}
        assert found == present


# --- fake dinitctl / OpenRC ---------------------------------------------------------

@pytest.fixture
def stack(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    sdir = units.state_dir()
    sdir.mkdir(parents=True)
    table = {n: {"argv": ["sleep", "30"], "log": str(tmp_path / f"{n}.log")}
             for n in ("arctis-manager", "filter-chain", "app-ArctisManager")}
    (sdir / "units.json").write_text(json.dumps(table))
    (tmp_path / "home").mkdir()
    yield sdir
    for n in table:
        units.stop_unit(n, sdir, timeout=1.0)


def _dinit(argv):
    out, err = io.StringIO(), io.StringIO()
    rc = units.run_dinitctl(argv, out, err)
    return rc, out.getvalue(), err.getvalue()


def test_dinitctl_start_status_stop(stack):
    rc, out, _ = _dinit(["status", "arctis-manager"])
    assert rc == 0 and "State: STOPPED" in out and "STARTED" not in out
    assert _dinit(["start", "arctis-manager"])[0] == 0
    rc, out, _ = _dinit(["status", "arctis-manager"])
    assert "Service: arctis-manager" in out and "State: STARTED" in out   # what is_active greps
    first = units.pid_of("arctis-manager")
    assert _dinit(["restart", "arctis-manager"])[0] == 0
    assert units.pid_of("arctis-manager") not in (None, first)
    assert _dinit(["stop", "arctis-manager"])[0] == 0
    assert "STOPPED" in _dinit(["status", "arctis-manager"])[1]


def test_dinitctl_real_name_of_filter_chain(stack):
    assert _dinit(["start", "pipewire-filter-chain"])[0] == 0
    assert units.pid_of("filter-chain") is not None
    assert "Service: pipewire-filter-chain" in _dinit(["status", "pipewire-filter-chain"])[1]


def test_dinitctl_unknown_service_and_gui(stack):
    rc, _, err = _dinit(["start", "nope"])
    assert rc == 1 and "failed to find service description" in err
    assert _dinit(["start", "app-ArctisManager"])[0] == 1     # the GUI is XDG autostart on dinit
    assert _dinit([])[0] == 1
    assert _dinit(["frobnicate", "arctis-manager"])[0] == 1


def test_dinitctl_enable_disable_is_what_asm_reads(stack, tmp_path):
    from arctis_sound_manager import init_system
    boot = tmp_path / "home/.config/dinit.d/boot.d"
    assert _dinit(["enable", "arctis-manager"])[0] == 1      # no service description yet
    units.provision_dinit(tmp_path / "home", {"arctis-manager": {}})
    (boot / "arctis-manager").unlink()                        # provisioning enables it already
    assert _dinit(["enable", "arctis-manager"])[0] == 0
    assert (boot / "arctis-manager").is_symlink()
    old = init_system._DINIT_SERVICE_DIRS
    init_system._DINIT_SERVICE_DIRS = [tmp_path / "home/.config/dinit.d"]
    try:
        assert init_system.is_dinit_service_enabled("arctis-manager")
        assert _dinit(["disable", "arctis-manager"])[0] == 0
        assert not init_system.is_dinit_service_enabled("arctis-manager")
    finally:
        init_system._DINIT_SERVICE_DIRS = old


def test_provision_dinit_matches_asm_setup_layout(tmp_path):
    table = {"arctis-manager": {}, "filter-chain": {}, "app-ArctisManager": {}, "pipewire": {}}
    units.provision_dinit(tmp_path, table)
    d = tmp_path / ".config/dinit.d"
    assert (d / "pipewire-filter-chain").exists() and (d / "arctis-manager").exists()
    assert not (d / "app-ArctisManager").exists()
    assert (d / "boot.d/arctis-manager").is_symlink()


def test_rc_service_verbs_and_exit_codes(stack):
    def rc(prog, *a):
        out, err = io.StringIO(), io.StringIO()
        return units.run_openrc(prog, list(a), out, err), out.getvalue(), err.getvalue()

    assert rc("rc-service", "arctis-manager", "status")[:2] == (3, " * status: stopped\n")
    assert rc("rc-service", "arctis-manager", "start")[0] == 0
    assert rc("rc-service", "arctis-manager", "status")[:2] == (0, " * status: started\n")
    first = units.pid_of("arctis-manager")
    assert rc("rc-service", "arctis-manager", "restart")[0] == 0
    assert units.pid_of("arctis-manager") not in (None, first)
    assert rc("rc-service", "-U", "arctis-manager", "stop")[0] == 0
    assert units.pid_of("arctis-manager") is None
    assert rc("rc-service", "nope", "start")[0] == 1
    assert rc("rc-service", "-e", "arctis-manager")[0] == 0
    assert rc("rc-service", "-e", "nope")[0] == 1
    assert "arctis-manager" in rc("rc-status")[1]


def test_rc_update_add_del(stack, tmp_path):
    out, err = io.StringIO(), io.StringIO()
    assert units.run_openrc("rc-update", ["add", "arctis-manager", "default"], out, err) == 0
    assert (tmp_path / "home/.config/rc/runlevels/default/arctis-manager").exists()
    assert units.run_openrc("rc-update", ["del", "arctis-manager"], out, err) == 0
    assert not (tmp_path / "home/.config/rc/runlevels/default/arctis-manager").exists()
    assert units.run_openrc("rc-update", ["add", "nope"], out, err) == 1


def test_canonical_argv_feeds_the_s1_rule():
    assert units.canonical_dinit(["restart", "pipewire-filter-chain"]) == ["restart", "filter-chain"]
    assert units.canonical_openrc("rc-service", ["-U", "arctis-manager", "restart"]) == \
        ["restart", "arctis-manager"]
    assert units.canonical_openrc("rc-update", ["add", "arctis-manager"]) == ["enable", "arctis-manager"]
    rec = {"ts": 1.0, "argv": units.canonical_openrc("rc-service", ["arctis-manager", "restart"]),
           "caller": [{"role": "daemon"}]}
    assert service_events([rec]) == [(1.0, "daemon", "restart", "arctis-manager")]


def test_shims_log_every_call_as_jsonl(stack, tmp_path, monkeypatch):
    import runpy
    monkeypatch.setenv("ORACLE_REPO", str(ROOT))
    for tool, args in (("dinitctl", ["status", "arctis-manager"]),
                       ("rc-service", ["arctis-manager", "status"]),
                       ("rc-update", ["add", "arctis-manager"])):
        monkeypatch.setattr(sys, "argv", [tool, *args])
        with pytest.raises(SystemExit):
            runpy.run_path(str(ROOT / "oracle/bench/bin" / tool), run_name="__main__")
    recs = [json.loads(line) for line in (stack / "events.jsonl").read_text().splitlines()]
    assert [r["tool"] for r in recs] == ["dinitctl", "rc-service", "rc-update"]
    assert recs[1]["argv"] == ["status", "arctis-manager"] and recs[1]["raw"] == ["arctis-manager", "status"]
    assert recs[2]["argv"] == ["enable", "arctis-manager"]


# --- ASM sees the fake inits ------------------------------------------------------

def test_detect_init_with_the_fakes(tmp_path, monkeypatch):
    from arctis_sound_manager import init_system
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    for name in ("dinitctl", "rc-service"):
        (bin_ / name).write_text("#!/bin/sh\n")
        (bin_ / name).chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_))
    real_read = Path.read_text

    def fake_read(self, *a, **k):
        if str(self) == "/proc/1/comm":
            return fake_read.comm
        return real_read(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", fake_read)
    for comm, expected in (("dinit\n", "dinit"), ("openrc-init\n", "dinit")):
        fake_read.comm = comm
        init_system.detect_init.cache_clear()
        # openrc-init is not recognised by comm; with only dinitctl on PATH ASM falls back to dinit
        (bin_ / "dinitctl").chmod(0o755)
        assert init_system.detect_init() == expected
    (bin_ / "dinitctl").unlink()
    fake_read.comm = "openrc-init\n"
    init_system.detect_init.cache_clear()
    assert init_system.detect_init() == "openrc"      # OpenRC alone: identified, but ASM ships no service definitions (#320)
    init_system.detect_init.cache_clear()


# --- preflight.sh --------------------------------------------------------------------

def _sh(script: str, proc_sys: Path | None = None, extra_env: dict | None = None):
    env = dict(os.environ)
    if proc_sys is not None:
        env["ORACLE_PROC_SYS"] = str(proc_sys)
    env.update(extra_env or {})
    # a script file, not `sh -c`: the suite's guard refuses commands that name audio tools
    f = Path(env.get("TMPDIR", "/tmp")) / f"oracle-preflight-{os.getpid()}-{abs(hash(script))}.sh"
    f.write_text(f". {ROOT}/oracle/preflight.sh\n{script}\n")
    try:
        return subprocess.run(["sh", str(f)], env=env, capture_output=True, text=True)
    finally:
        f.unlink()


def _knobs(tmp_path, **vals):
    for k, v in vals.items():
        f = tmp_path / k.replace("__", "/")
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(f"{v}\n")
    return tmp_path


def test_userns_ubuntu_apparmor(tmp_path):
    ps = _knobs(tmp_path, kernel__apparmor_restrict_unprivileged_userns=1,
                kernel__unprivileged_userns_clone=1, user__max_user_namespaces=63000)
    r = _sh("oracle_userns_diagnose", ps)
    assert r.returncode == 0
    assert "kernel.apparmor_restrict_unprivileged_userns=0" in r.stdout
    assert "/etc/sysctl.d/" in r.stdout and "Security note" in r.stdout
    assert "unprivileged_userns_clone" not in r.stdout and "max_user_namespaces" not in r.stdout


def test_userns_debian_clone(tmp_path):
    ps = _knobs(tmp_path, kernel__unprivileged_userns_clone=0, user__max_user_namespaces=63000)
    r = _sh("oracle_userns_diagnose", ps)
    assert r.returncode == 0
    assert "kernel.unprivileged_userns_clone=1" in r.stdout and "apparmor" not in r.stdout.lower()


def test_userns_max_user_namespaces_zero(tmp_path):
    ps = _knobs(tmp_path, user__max_user_namespaces=0)
    r = _sh("oracle_userns_diagnose", ps)
    assert r.returncode == 0 and "user.max_user_namespaces=15000" in r.stdout


def test_userns_all_permissive_has_no_knob(tmp_path):
    ps = _knobs(tmp_path, kernel__apparmor_restrict_unprivileged_userns=0,
                kernel__unprivileged_userns_clone=1, user__max_user_namespaces=63000)
    assert _sh("oracle_userns_diagnose", ps).returncode == 1
    assert _sh("oracle_userns_diagnose", tmp_path / "empty").returncode == 1   # knobs absent


def test_check_userns_failure_message_goes_to_stderr_and_fails(tmp_path):
    ps = _knobs(tmp_path, kernel__apparmor_restrict_unprivileged_userns=1)
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "unshare").write_text("#!/bin/sh\nexit 1\n")
    (fake / "unshare").chmod(0o755)
    r = _sh("oracle_check_userns", ps, {"PATH": f"{fake}:{os.environ['PATH']}"})
    assert r.returncode == 1
    assert "cannot create a user namespace" in r.stderr
    assert "apparmor_restrict_unprivileged_userns=0" in r.stderr and r.stdout == ""


def test_check_userns_success_is_silent(tmp_path):
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "unshare").write_text("#!/bin/sh\nexit 0\n")
    (fake / "unshare").chmod(0o755)
    r = _sh("oracle_check_userns", None, {"PATH": f"{fake}:{os.environ['PATH']}"})
    assert (r.returncode, r.stdout, r.stderr) == (0, "", "")


def test_missing_tools_listed_and_skippable(tmp_path):
    only = tmp_path / "bin"
    only.mkdir()
    for t in ("unshare", "mount"):
        (only / t).write_text("#!/bin/sh\n")
        (only / t).chmod(0o755)
    sh = "/bin/sh" if Path("/bin/sh").exists() else "/usr/bin/sh"
    script = tmp_path / "probe.sh"
    script.write_text(f". {ROOT}/oracle/preflight.sh\noracle_missing_tools pactl\n")
    r = subprocess.run([sh, str(script)], env={"PATH": str(only)}, capture_output=True, text=True)
    missing = r.stdout.split()
    assert "pw-dump" in missing and "parec" in missing
    assert "unshare" not in missing and "pactl" not in missing   # present / skipped


def test_install_hint_per_family(tmp_path):
    for body, needle in (('ID=ubuntu\nID_LIKE=debian\n', "apt install"), ('ID=cachyos\nID_LIKE=arch\n', "pacman"),
                         ('ID=fedora\n', "dnf"), ('ID=void\n', "install PipeWire")):
        f = tmp_path / "os-release"
        f.write_text(body)
        assert needle in _sh("oracle_install_hint", None, {"ORACLE_OS_RELEASE": str(f)}).stdout


def test_run_sh_rejects_a_bad_init_before_anything_starts():
    r = subprocess.run([str(ROOT / "oracle/run.sh"), "--init", "runit"], capture_output=True, text=True)
    assert r.returncode == 2 and "--init must be" in r.stderr


def test_explorer_restart_command_follows_the_init():
    from oracle.explore.runner import restart_argv
    assert restart_argv("filter-chain", "systemd") == ["systemctl", "--user", "restart", "filter-chain"]
    assert restart_argv("filter-chain", "dinit") == ["dinitctl", "restart", "pipewire-filter-chain"]
    assert restart_argv("arctis-manager", "openrc") == ["rc-service", "arctis-manager", "restart"]
