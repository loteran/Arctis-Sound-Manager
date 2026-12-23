"""Alternative WirePlumber / PipeWire versions for the bench (pure helpers).

Builds live in ``~/.cache/asm-oracle/builds/<component>-<version>[+<against>]``
(``oracle/builds/build.sh``). This module only decides which prefixes a run
needs and what environment makes the private stack run from them; nothing here
starts a process, so it is unit-testable. The environment is applied inside
the bench namespace only.

Combinations (the session manager must match the PipeWire it talks to):

* ``--wireplumber V``            host PipeWire, WirePlumber V built against it
* ``--pipewire P``               PipeWire P, and the WirePlumber that era used,
                                 built against P (0.5.14 for 1.x, 0.4.5 for 0.3.x)
* both                           WirePlumber V built against PipeWire P
"""
from __future__ import annotations

import os
import re
from pathlib import Path

DEFAULT_WP_FOR_PW1 = "0.5.14"
DEFAULT_WP_FOR_PW03 = "0.4.5"

_VER = re.compile(r"^\d+\.\d+\.\d+$")


class VersionError(ValueError):
    pass


def check_version(v: str, what: str) -> str:
    if not _VER.match(v or ""):
        raise VersionError(f"--{what}: expected X.Y.Z, got {v!r}")
    return v


def cache_dir(env: dict | None = None) -> Path:
    env = os.environ if env is None else env
    return Path(env.get("ORACLE_CACHE") or Path(env.get("HOME", "~")) / ".cache" / "asm-oracle")


def plan(wp: str | None, pw: str | None) -> dict:
    """What to build and which prefixes the run uses.

    Returns ``{"pw_name", "wp_name", "builds"}``; names are directory names
    under the builds dir (None = use the host's), ``builds`` is a list of
    ``(component, version, against_or_None)`` in build order.
    """
    if wp is not None:
        check_version(wp, "wireplumber")
    if pw is not None:
        check_version(pw, "pipewire")
    builds: list[tuple[str, str, str | None]] = []
    pw_name = f"pipewire-{pw}" if pw else None
    if pw:
        builds.append(("pipewire", pw, None))
    wp_name = None
    if wp or pw:
        if not wp:
            wp = DEFAULT_WP_FOR_PW03 if pw.startswith("0.3.") else DEFAULT_WP_FOR_PW1
        wp_name = f"wireplumber-{wp}" + (f"+{pw_name}" if pw_name else "")
        builds.append(("wireplumber", wp, pw_name))
    return {"pw_name": pw_name, "wp_name": wp_name, "builds": builds,
            "wp_version": wp, "pw_version": pw}


def _prepend(env: dict, key: str, *paths: str) -> None:
    """Put ``paths`` first in the colon list ``env[key]`` (once: idempotent)."""
    cur = [c for c in env.get(key, "").split(":") if c and c not in paths]
    env[key] = ":".join([p for p in paths if p] + cur)


def stack_env(env: dict, pw_prefix: str | None, wp_prefix: str | None,
              user_config: str | None = None) -> dict:
    """Return ``env`` extended so the private stack runs from the prefixes.

    ``user_config``: the bench's XDG config dir; kept ahead of the prefix in
    WirePlumber's config path (WirePlumber otherwise finds the host's
    /usr/share/wireplumber first and mixes two versions)."""
    env = dict(env)
    if pw_prefix:
        p = Path(pw_prefix)
        _prepend(env, "PATH", str(p / "bin"))
        _prepend(env, "LD_LIBRARY_PATH", str(p / "lib"))
        env["SPA_PLUGIN_DIR"] = str(p / "lib" / "spa-0.2")
        env["PIPEWIRE_MODULE_DIR"] = str(p / "lib" / "pipewire-0.3")
    if wp_prefix:
        w = Path(wp_prefix)
        _prepend(env, "PATH", str(w / "bin"))
        _prepend(env, "LD_LIBRARY_PATH", str(w / "lib"))
        env["WIREPLUMBER_MODULE_DIR"] = str(next(iter(sorted((w / "lib").glob("wireplumber-0.*"))),
                                                 w / "lib" / "wireplumber-0.5"))
        env["WIREPLUMBER_DATA_DIR"] = str(w / "share" / "wireplumber")
        if (w / "lib").glob("wireplumber-0.4") and any((w / "lib").glob("wireplumber-0.4")):
            # 0.4 takes ONE config dir and looks in $XDG_CONFIG_HOME/wireplumber first by itself
            env["WIREPLUMBER_CONFIG_DIR"] = str(w / "share" / "wireplumber")
        else:
            env["WIREPLUMBER_CONFIG_DIR"] = ":".join(
                ([str(Path(user_config) / "wireplumber")] if user_config else [])
                + [str(w / "share" / "wireplumber")])
    return env


def lib_overlay_name(wp_version: str) -> str:
    """The file name ASM's ``wireplumber_version()`` reads: 0.5.14 ->
    libwireplumber-0.5.so.0.514.0 (minor, then minor*100+patch)."""
    _, minor, patch = (int(x) for x in wp_version.split("."))
    return f"libwireplumber-0.{minor}.so.0.{minor * 100 + patch}.0"


def parse_tool_version(text: str) -> str | None:
    """``pipewire --version`` / ``wireplumber --version`` output -> X.Y.Z."""
    m = re.search(r"(?:Compiled with|Linked with|libpipewire|wireplumber)[^\n]*?(\d+\.\d+\.\d+)", text,
                  re.I)
    if m:
        return m.group(1)
    m = re.search(r"\b(\d+\.\d+\.\d+)\b", text)
    return m.group(1) if m else None


STEAMOS_HIDDEN_NODE = "bench_hw_alsa"

STEAMOS_SINK_CONF = """\
context.objects = [
  { factory = adapter args = { factory.name = support.null-audio-sink
      node.name = "%s" node.description = "Bench hidden ALSA parent"
      media.class = Audio/Sink audio.position = [ FL FR ]
      object.linger = true } }
]
""" % STEAMOS_HIDDEN_NODE

# SteamOS wraps every ALSA node in a node.software-dsp rule with hide-parent
# (node/software-dsp.lua). The bench has no ALSA nodes: one extra null sink
# stands in for the hidden parent, and the rule is the same one SteamOS ships
# minus the filter graph (the hiding, and the stale ids it leaves behind in
# WirePlumber <= 0.5.17, do not depend on it). WirePlumber 0.4 has no such script.
STEAMOS_DSP_CONF = """\
node.software-dsp.rules = [
  {
    matches = [
      { node.name = "%s" }
    ]
    actions = {
      create-filter = {
        hide-parent = true
      }
    }
  }
]

wireplumber.profiles = {
  main = {
    node.software-dsp = required
  }
}
""" % STEAMOS_HIDDEN_NODE


def running_versions(env: dict, pid_of_unit) -> dict:
    """What actually runs in the bench, asked of the live processes (inside the
    namespace): server version from the PipeWire core, binary and loaded
    libraries from /proc, plus ``--version`` of the tools ASM calls."""
    import json
    import subprocess

    def run(argv, t=10.0):
        try:
            r = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=t)
            return (r.stdout + r.stderr).strip()
        except (OSError, subprocess.TimeoutExpired):
            return ""

    out: dict = {}
    try:
        for obj in json.loads(run(["pw-dump", "0"]) or "[]"):
            if obj.get("type", "").endswith("Interface:Core"):
                out["pipewire server"] = obj["info"]["version"]
    except (ValueError, KeyError, TypeError):
        pass
    out["pw-dump tool"] = parse_tool_version(run(["pw-dump", "--version"])) or "?"
    wp = run(["wireplumber", "--version"])
    out["wireplumber binary"] = parse_tool_version(wp) or "?"
    for unit, label in (("pipewire", "pipewire process"), ("wireplumber", "wireplumber process")):
        pid = pid_of_unit(unit)
        if not pid:
            continue
        try:
            exe = os.readlink(f"/proc/{pid}/exe")
            libs = sorted({line.split()[-1] for line in Path(f"/proc/{pid}/maps").read_text().splitlines()
                           if ("libpipewire-0.3" in line or "libwireplumber-0." in line)
                           and line.split()[-1].startswith("/")})
            out[label] = exe + (" libs: " + ", ".join(libs) if libs else "")
        except OSError:
            pass
    return out
