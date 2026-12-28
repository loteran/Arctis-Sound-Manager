"""Bench provisioning: everything ASM expects to find, pointed at the bench.

The audio stack comes from the distribution; the ASM side is deliberately
minimal. ASM generates its own filter-chain fragments at runtime, so all that
is needed is the settings file that puts it in "no SteelSeries headset" mode on
the null sinks, and console-script wrappers that run the source tree.
"""
from __future__ import annotations

import os
import sys
import re
from pathlib import Path

from . import report_seed, units, versions

SINKS_CONF = """\
context.objects = [
  { factory = adapter args = { factory.name = support.null-audio-sink
      node.name = "bench_headset" node.description = "Bench Headset"
      media.class = Audio/Sink audio.position = [ FL FR ]
      monitor.channel-volumes = true object.linger = true } }
  { factory = adapter args = { factory.name = support.null-audio-sink
      node.name = "bench_hdmi" node.description = "Bench HDMI"
      media.class = Audio/Sink audio.position = [ FL FR ]
      object.linger = true } }
  { factory = adapter args = { factory.name = support.null-audio-sink
      node.name = "bench_mic" node.description = "Bench Mic"
      media.class = Audio/Source/Virtual audio.position = [ MONO ]
      object.linger = true } }
]
"""

SETTINGS = {
    "generic_device_mode": True,
    "generic_output_device": "bench_headset",
    "generic_input_device": "bench_mic",
}


class Bench:
    """Paths and environment of one bench run."""

    def __init__(self, root: Path, repo: Path, init: str = "systemd", steamos: bool = False):
        self.root = root
        self.repo = repo
        self.init = init
        self.steamos = steamos
        self.pw_prefix = os.environ.get("ORACLE_PW_PREFIX") or None
        self.wp_prefix = os.environ.get("ORACLE_WP_PREFIX") or None
        self.home = root / "home"
        self.logs = root / "logs"
        self.bin = root / "bin"
        uid = os.getuid()
        self.runtime = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{uid}"))
        self.sdir = self.runtime / "bench-units"

    @property
    def config(self) -> Path:
        return self.home / ".config"

    def env(self) -> dict[str, str]:
        base = dict(os.environ)
        base.update({
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.config),
            "XDG_STATE_HOME": str(self.home / ".local/state"),
            "XDG_DATA_HOME": str(self.home / ".local/share"),
            "XDG_CACHE_HOME": str(self.home / ".cache"),
            "XDG_RUNTIME_DIR": str(self.runtime),
            "PULSE_SERVER": f"unix:{self.runtime}/pulse/native",
            "PIPEWIRE_REMOTE": "pipewire-0",
            "PYTHONPATH": f"{self.repo}/src:{self.repo}",
            "PATH": f"{self.bin}:{base.get('PATH', '')}",
            "ORACLE_REPO": str(self.repo),
            "ORACLE_ROLE": "bench",
            "LANG": "C.UTF-8",
        })
        base = versions.stack_env(base, self.pw_prefix, self.wp_prefix, str(self.config))
        for var in ("DISPLAY", "WAYLAND_DISPLAY", "SUDO_USER"):
            base.pop(var, None)
        return base


def console_scripts(repo: Path) -> dict[str, str]:
    text = (repo / "pyproject.toml").read_text()
    block = re.search(r"^\[project\.scripts\]\n(.*?)(?=^\[|\Z)", text, re.S | re.M)
    return dict(re.findall(r'^([\w-]+)\s*=\s*"([^"]+)"', block.group(1), re.M)) if block else {}


def write_wrappers(bench: Bench) -> None:
    """Console-script look-alikes (``python /bench/bin/asm-daemon``) so the
    command lines ASM sees, and ``shutil.which``, match a real install."""
    bench.bin.mkdir(parents=True, exist_ok=True)
    py = str(bench.repo / ".venv/bin/python")
    rust = os.environ.get("ORACLE_RUST_BIN")
    for program in sorted(Path(rust).glob("asm-*")) if rust else ():
        if program.is_file() and os.access(program, os.X_OK):
            (bench.bin / program.name).symlink_to(program)
    for name, target in console_scripts(bench.repo).items():
        module, func = target.split(":")
        path = bench.bin / name
        if path.exists():
            continue
        path.write_text(
            f"#!{py}\nimport sys\nfrom {module} import {func}\n"
            f"sys.exit({func}())\n")
        path.chmod(0o755)
    for name in INIT_TOOLS[bench.init]:
        shim = bench.bin / name
        src = bench.repo / "oracle/bench/bin" / name
        if shim.is_symlink() or shim.exists():
            shim.unlink()
        shim.symlink_to(src)


#: The init front ends the bench provides, per ``--init``. Everything else from
#: the other inits is absent from the bench PATH (run.sh also hides the host's
#: /usr/bin/systemctl when the init is not systemd).
INIT_TOOLS = {
    "systemd": ("systemctl",),
    "dinit": ("dinitctl",),
    "openrc": ("rc-service", "rc-update", "rc-status"),
}
INIT_COMM = {"systemd": "systemd", "dinit": "dinit", "openrc": "openrc-init"}


def write_unit_table(bench: Bench, gui: bool) -> dict:
    py = bench.bin
    # asm-gui refuses to start unless DISPLAY or WAYLAND_DISPLAY is set, whatever
    # QT_QPA_PLATFORM says (its own hint is wrong): a dummy DISPLAY gets past it.
    env_qt = {"QT_QPA_PLATFORM": "offscreen", "DISPLAY": ":99"}
    table = {
        "pipewire": {"argv": ["pipewire"]},
        "wireplumber": {"argv": ["wireplumber"],
                        "env": {"WIREPLUMBER_DEBUG": os.environ.get("ORACLE_WP_DEBUG", "2")}},
        "pipewire-pulse": {"argv": ["pipewire-pulse"]},
        "filter-chain": {"argv": ["pipewire", "-c", "filter-chain.conf"]},
        "arctis-manager": {"argv": [str(py / "asm-daemon")]},
        "arctis-video-router": {"argv": [str(py / "asm-router")]},
        "arctis-stream-guard": {"argv": [str(py / "asm-stream-guard")]},
    }
    if gui and os.environ.get("ORACLE_RUST_BIN"):
        # GTK has no offscreen mode; its Broadway server (part of GTK 3) is one.
        table["display"] = {"argv": ["broadwayd", ":5"]}
        env_qt = {"GDK_BACKEND": "broadway", "BROADWAY_DISPLAY": ":5", "DISPLAY": ":99"}
    if gui:
        table["app-ArctisManager"] = {"argv": [str(py / "asm-gui"), "--systray"],
                                      "env": env_qt}
    for name, spec in table.items():
        spec["log"] = str(bench.logs / f"{name}.log")
        spec["cwd"] = str(bench.home)
    bench.sdir.mkdir(parents=True, exist_ok=True)
    import json
    (bench.sdir / "units.json").write_text(json.dumps(table, indent=1))
    return table


def provision(bench: Bench, gui: bool, seed=None) -> dict | None:
    """Write the bench HOME. *seed* (a report_seed.SeedPlan) adds the files of a
    user's report; returns its meta for the run report."""
    for d in (bench.home, bench.logs, bench.config / "pipewire/pipewire.conf.d",
              bench.config / "arctis_manager/settings",
              bench.home / ".local/state", bench.home / ".local/share",
              bench.home / ".cache", bench.runtime):
        d.mkdir(parents=True, exist_ok=True)
    (bench.config / "pipewire/pipewire.conf.d/bench-sinks.conf").write_text(SINKS_CONF)
    if bench.steamos:
        (bench.config / "pipewire/pipewire.conf.d/bench-hidden.conf").write_text(
            versions.STEAMOS_SINK_CONF)
        wpd = bench.config / "wireplumber/wireplumber.conf.d"
        wpd.mkdir(parents=True, exist_ok=True)
        (wpd / "99-bench-steamos-dsp.conf").write_text(versions.STEAMOS_DSP_CONF)
    settings = dict(SETTINGS)
    if seed is not None:
        settings = report_seed.apply(seed, bench.home, SETTINGS)
    lines = [f"{k}: {_yaml_value(v)}" for k, v in settings.items()]
    (bench.config / "arctis_manager/settings/general_settings.yaml").write_text(
        "\n".join(lines) + "\n")
    write_hrir(bench)
    write_wrappers(bench)
    table = write_unit_table(bench, gui)
    if bench.init == "dinit":
        units.provision_dinit(bench.home, table)
    elif bench.init == "openrc":
        units.provision_openrc(bench.home)
    return seed.meta() if seed is not None else None


def _yaml_value(v) -> str:
    """Flow-style YAML for one value (JSON is YAML); plain scalars stay plain."""
    import json
    if isinstance(v, bool):
        return str(v).lower()
    if isinstance(v, str) and re.fullmatch(r"[A-Za-z_][\w.-]*", v) and v not in ("null", "true", "false", "yes", "no"):
        return v
    return json.dumps(v, ensure_ascii=False)


def write_hrir(bench: Bench) -> None:
    """What ``asm-setup`` does for the HRIR: copy the bundled default (offline)."""
    assets = sorted((bench.repo / "src/arctis_sound_manager/hrir_assets").glob("*.wav"))
    if not assets:
        return
    dest = bench.home / ".local/share/pipewire/hrir_hesuvi/hrir.wav"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(assets[0].read_bytes())
