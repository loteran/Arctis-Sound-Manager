# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""
PipeWire utilities for native (non-PulseAudio) stream management.
Used to detect and move apps like mpv/haruna that bypass PulseAudio.
"""
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from arctis_sound_manager.gamepad import asks_for_gamepad

logger = logging.getLogger("pw_utils")

OVERRIDES_FILE = Path.home() / ".config" / "arctis_manager" / "routing_overrides.json"

# --- Safe subprocess spawning (issue #123) --------------------------------
# The daemon runs libusb device I/O and these PipeWire CLI spawns in the same
# asyncio thread pool. CPython's subprocess only takes the posix_spawn (vfork)
# path when the executable is an *absolute* path AND close_fds is False;
# otherwise it falls back to fork()+exec. fork() replays libusb's
# pthread_atfork handlers and COW-copies the whole address space while a
# sibling thread is parked inside libusb poll() — a documented, nondeterministic
# heap-corruption vector for multithreaded programs using libusb (random bogus
# TypeErrors + SIGSEGV in PyObject_IsTrue). posix_spawn/vfork skips both, so we
# pin every PipeWire spawn to it and the daemon never fork()s from its
# libusb-active process.
_ABS_EXE_CACHE: dict[str, str] = {}


def _abs_exe(name: str) -> str:
    """Resolve a CLI tool to its absolute path (cached), so subprocess can use
    the posix_spawn path. Falls back to the bare name if not on PATH."""
    if name not in _ABS_EXE_CACHE:
        _ABS_EXE_CACHE[name] = shutil.which(name) or name
    return _ABS_EXE_CACHE[name]


def release_freed_heap() -> None:
    """Hand freed heap pages back to the OS (glibc ``malloc_trim``).

    A ``pw-dump`` snapshot is ~1.5 MB of JSON that becomes ~10 MB of Python
    objects; once freed, glibc keeps most of it mapped, so the resident size of
    the small long-lived helper processes (asm-router, asm-stream-guard) climbs
    by that much and stays there. Call it right after a snapshot has been
    consumed, never before acting on one. ``ctypes`` is imported lazily and any
    failure (musl, non-glibc) is ignored: this is purely a memory courtesy.
    """
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:
        pass


def _pw_run(argv: list[str], **kwargs) -> subprocess.CompletedProcess:
    """subprocess.run pinned to the posix_spawn path for PipeWire CLI tools.

    Resolves argv[0] to an absolute path and forces close_fds=False so the
    daemon never fork()s from its libusb-active process (issue #123).
    close_fds=False is safe here: PipeWire CLI tools are short-lived and every
    fd the daemon holds (libusb, D-Bus, sockets) is opened O_CLOEXEC, so nothing
    leaks past exec.
    """
    resolved = [_abs_exe(argv[0]), *argv[1:]]
    kwargs.setdefault("close_fds", False)
    if not _is_read_only_pw_call(argv):
        invalidate_pw_snapshot()
    try:
        return subprocess.run(resolved, **kwargs)
    finally:
        # A write that lands while a dump is being read must not leave that
        # dump looking current: bump again once the command has returned.
        if not _is_read_only_pw_call(argv):
            invalidate_pw_snapshot()


# --- short-lived shared pw-dump snapshot -------------------------------------
# The daemon's watchdog thread and the OLED refresh thread each used to spawn
# their own ~1.5 MB ``pw-dump`` every 5 s. Display-only readers may reuse the
# last successful dump when it is younger than their ``max_age``; anything that
# *decides to heal* keeps calling ``pw_dump_or_none()`` with the default
# ``max_age=0`` and so always reads the live graph (CHA-11, #233). Every
# command ASM itself runs that can change the graph (any ``_pw_run`` other than
# a read-only one, a loopback start/stop, a service restart) drops the cache
# via :func:`invalidate_pw_snapshot`.
_snap_lock = threading.Lock()
_snap_gen = 0
_snap: tuple[float, int, list] | None = None   # (taken_at, generation, data)
# Only retain a snapshot once this process has asked for a reusable one
# (max_age > 0). The router, stream-guard and GUI never do, so for them keeping
# the last ~10 MB of parsed objects alive would be pure waste.
_snap_wanted = False
# Monotonic time of the last invalidate_pw_snapshot(): the graph mirror
# (pw_graph_mirror) is bypassed for WRITE_SETTLE seconds after it.
_last_invalidate = float("-inf")


def invalidate_pw_snapshot() -> None:
    """Forget the shared pw-dump snapshot: the graph has (or may have) changed."""
    global _snap_gen, _snap, _last_invalidate
    with _snap_lock:
        _snap_gen += 1
        _snap = None
        _last_invalidate = time.monotonic()


def _is_read_only_pw_call(argv: list[str]) -> bool:
    exe = os.path.basename(argv[0]) if argv else ""
    if exe in ("pw-dump", "pw-top"):
        return True
    rest = argv[1:]
    if exe == "pw-cli":
        rest = [a for a in rest if a != "--"]
        return bool(rest) and rest[0] in ("get-permissions", "ls", "list-objects", "info")
    if exe == "pw-link":
        return bool(rest) and rest[0] in ("-l", "-o", "-i", "-I", "-lI", "-Il", "-io", "-oi")
    return False


# --- WirePlumber < 0.5.18 hiding ASM's nodes (#325) ------------------------
# WirePlumber's node/software-dsp.lua hides the parent of every node a
# `hide-parent` rule matches, from every client but its own, and re-applies
# that to each client that connects afterwards. Up to 0.5.17 it forgets the
# real id when the parent goes away (it reads node["bound-id"] once the proxy
# is unbound), so the id stays in its list; PipeWire hands it to the next new
# object. On SteamOS, which wraps every ALSA node in such a rule, those next
# objects are ASM's Sonar nodes: each pw-link, pw-dump and pw-loopback ASM
# starts is denied them at connect, and no grant on the owners helps since the
# denial is on the caller itself. Restarting WirePlumber does not help either —
# device churn refills the list (#325, 15/10).
#
# The script skips any client carrying `wireplumber.daemon`, and nothing else
# in WirePlumber reads that property from a client, so ASM sets it on the
# PipeWire tools the daemon starts: a client config whose context.properties
# carry it, named by PIPEWIRE_CONFIG_NAME in the daemon's environment.
_SOFTWARE_DSP_FIXED = (0, 5, 18)
_ASM_CLIENT_CONF = (Path.home() / ".local" / "share" / "arctis-sound-manager"
                    / "pipewire" / "client-asm.conf")
_ASM_CLIENT_CONF_TEXT = """\
# Written by Arctis Sound Manager, for the PipeWire tools its daemon starts on a
# system whose WirePlumber (< 0.5.18) would hide ASM's own nodes from them (#325).
# PipeWire's default client.conf, plus wireplumber.daemon.
context.properties = {
    log.level = 0
    wireplumber.daemon = true
}
context.spa-libs = {
    audio.convert.* = audioconvert/libspa-audioconvert
    support.*       = support/libspa-support
}
context.modules = [
    { name = libpipewire-module-rt args = { } flags = [ ifexists nofail ] }
    { name = libpipewire-module-protocol-native }
    { name = libpipewire-module-client-node }
    { name = libpipewire-module-client-device }
    { name = libpipewire-module-adapter }
    { name = libpipewire-module-metadata }
    { name = libpipewire-module-session-manager }
]
"""


def _host_roots() -> list[str]:
    """Where to read the host's files: in a distrobox, the host is /run/host."""
    return ["/run/host", ""] if Path("/run/host/usr").is_dir() else [""]


def wireplumber_version() -> tuple[int, int, int] | None:
    """The session's WirePlumber, from its library file name.

    libwireplumber-0.5.so.0.514.0 is 0.5.14. Read from the file rather than
    asked over PipeWire, which may not be up yet when the daemon starts.
    """
    for root in _host_roots():
        for libdir in ("usr/lib", "usr/lib64", "usr/lib/x86_64-linux-gnu",
                       "usr/lib/aarch64-linux-gnu"):
            d = Path(root or "/") / libdir
            for lib in d.glob("libwireplumber-0.*.so.0.*.*") if d.is_dir() else ():
                m = re.search(r"libwireplumber-0\.(\d+)\.so\.0\.(\d+)\.", lib.name)
                if m:
                    return (0, int(m.group(1)), int(m.group(2)) % 100)
    return None


def _hide_parent_rule_present() -> bool:
    dirs = [Path(root or "/") / d for root in _host_roots()
            for d in ("usr/share/wireplumber", "etc/wireplumber")]
    dirs.append(Path.home() / ".config" / "wireplumber")
    for d in dirs:
        if not d.is_dir():
            continue
        for conf in d.rglob("*.conf"):
            try:
                if "hide-parent" in conf.read_text(errors="replace"):
                    return True
            except OSError:
                continue
    return False


def exempt_from_software_dsp_hiding() -> bool:
    """Make the PipeWire tools this process starts immune to #325, if needed.

    Call once, early, in the daemon: it sets PIPEWIRE_CONFIG_NAME in
    os.environ, which every pw-* spawn inherits. Leaves a config the user set
    alone. Returns whether the exemption is on.
    """
    if os.environ.get("PIPEWIRE_CONFIG_NAME"):
        return False
    version = wireplumber_version()
    if version is None or version >= _SOFTWARE_DSP_FIXED or not _hide_parent_rule_present():
        return False
    try:
        _ASM_CLIENT_CONF.parent.mkdir(parents=True, exist_ok=True)
        if not _ASM_CLIENT_CONF.exists() or _ASM_CLIENT_CONF.read_text() != _ASM_CLIENT_CONF_TEXT:
            _ASM_CLIENT_CONF.write_text(_ASM_CLIENT_CONF_TEXT)
    except OSError as exc:
        logger.warning("WirePlumber %s hides nodes from new clients (#325), but %s "
                       "could not be written: %r", ".".join(map(str, version)),
                       _ASM_CLIENT_CONF, exc)
        return False
    os.environ["PIPEWIRE_CONFIG_NAME"] = str(_ASM_CLIENT_CONF)
    logger.warning("WirePlumber %s with a hide-parent rule: ASM's PipeWire tools run "
                   "with wireplumber.daemon so its stale hidden ids cannot hide "
                   "ASM's nodes from them (#325, fixed in WirePlumber 0.5.18)",
                   ".".join(map(str, version)))
    return True


_LINK_DENIED = "not permitted"

# --- pw-link from inside a container (#181) ------------------------------
# On SteamOS ASM runs in a distrobox while PipeWire runs on the host. There,
# ``pw-link`` inside the container answered "failed to link ports: No such file
# or directory" for every Arctis_*_sink_out -> effect_input.sonar-*-eq link,
# while the very same command typed on the host worked. In pw-link.c ENOENT
# means *its own registry* had no matching port (a server refusal is EPERM):
# the container's pw-link cannot resolve ports that pw-dump and pw-cli can see.
# Port ids are global, so the identical argv run through ``distrobox-host-exec``
# links the same ports. Only ever tried in a container, only after ENOENT, and
# remembered once it has worked.
_LINK_NOT_FOUND = "no such file or directory"
_LINK_EXISTS = "file exists"
# True once a host-side pw-link has succeeded after an in-container ENOENT:
# later links go to the host first instead of failing once more each. Module
# state, so it resets with the daemon like _perm_repair_attempted.
_host_link_works = False
# (out, in) pairs already announced at WARNING; afterwards it is debug.
_host_link_logged: set[tuple[str, str]] = set()


def _link_err(r: subprocess.CompletedProcess) -> str:
    return (r.stderr or b"").decode(errors="replace").strip()


def _link_exists_ok(r: subprocess.CompletedProcess, delete: bool):
    """"File exists" means the link is already there: that is the goal."""
    if not delete and r.returncode != 0 and _LINK_EXISTS in _link_err(r).lower():
        return subprocess.CompletedProcess(r.args, 0, r.stdout, r.stderr)
    return r


def _pw_link(out_port, in_port, delete: bool = False) -> subprocess.CompletedProcess:
    """Run ``pw-link [-d] <out> <in>``, falling back to the host in a container.

    Every pw-link call site goes through here so the #181 SteamOS fix lives in
    one place. Outside a container this is exactly ``_pw_run(["pw-link", ...])``.
    Inside one, an ENOENT (PipeWire tools may print it on stderr and still exit
    0, so stderr is checked, not just the status) is retried once through
    ``distrobox-host-exec``; the host result is final, so a host that fails too
    cannot loop.
    """
    global _host_link_works
    argv = ["pw-link", *(["-d"] if delete else []), str(out_port), str(in_port)]
    kw = dict(check=False, timeout=3, capture_output=True)

    from arctis_sound_manager import container
    prefix = None
    if container.running_in_container():
        prefix = container.host_exec() or None

    if prefix:
        host_argv = [*prefix, *argv]
        # distrobox-host-exec does not carry the environment across: hand the
        # #325 exemption over explicitly (the home folder is shared).
        if os.environ.get("PIPEWIRE_CONFIG_NAME"):
            host_argv = [*prefix, "env",
                         f"PIPEWIRE_CONFIG_NAME={os.environ['PIPEWIRE_CONFIG_NAME']}", *argv]

    if prefix and _host_link_works:
        return _link_exists_ok(_pw_run(host_argv, **kw), delete)

    r = _link_exists_ok(_pw_run(argv, **kw), delete)
    if not prefix or _LINK_NOT_FOUND not in _link_err(r).lower():
        return r

    pair = (str(out_port), str(in_port))
    if pair not in _host_link_logged:
        _host_link_logged.add(pair)
        logger.warning(
            "pw-link inside the container could not see the ports; "
            "linked from the host instead (#181) [%s -> %s]", *pair)
    else:
        logger.debug("pw-link %s -> %s: retrying from the host", *pair)
    try:
        h = _link_exists_ok(_pw_run(host_argv, **kw), delete)
    except Exception as exc:  # noqa: BLE001
        logger.debug("host pw-link could not run: %r", exc)
        return r
    if h.returncode == 0 and _LINK_NOT_FOUND not in _link_err(h).lower():
        _host_link_works = True
        return h
    if h.returncode == 0:  # exit 0 but ENOENT on stderr: still a failure
        return subprocess.CompletedProcess(h.args, 1, h.stdout, h.stderr)
    return h

# When each (out, in) pair was last repaired. Cleared on every daemon start.
#
# This used to be a set — one attempt per pair, for the lifetime of the daemon
# — which quietly ruled out the case it was written for. Ports keep their ids
# for as long as their loopback lives, so once the first attempt had been made
# a channel could never be repaired again: if the grant failed for a reason
# that passes (the session manager still starting, a transient pw-cli error),
# it stayed failed, and the link stayed refused for the rest of the session.
# Retry, but no more often than this, so a system where the grant genuinely
# cannot succeed is not hammered.
_PERM_REPAIR_RETRY_S = 60.0
_perm_repair_attempted: dict[tuple[int, int], float] = {}
# Same debounce, keyed by node.name, for the Props (set-param) repair below —
# ids are ephemeral across filter-chain restarts, the name is not.
_perm_repair_attempted_props: dict[str, float] = {}


# Node names ASM creates itself. Only the clients behind these are ever
# granted anything: raising permissions is not something to do on a client we
# do not own, even within the user's own session.
_ASM_OWNED_NODES = ("Arctis_", "effect_input.sonar-", "effect_output.sonar-",
                    "effect_input.virtual-surround", "effect_output.virtual-surround")


def _node_owner(node_id: int, dump: list | None = None) -> tuple[str | None, str]:
    """(owning client id, node name) for *node_id*.

    The client is None when the daemon owns the node, which also means the
    permission check does not apply to it.
    """
    data = dump if dump is not None else _pw_dump()
    for obj in data:
        if obj.get("type") != "PipeWire:Interface:Node" or obj.get("id") != node_id:
            continue
        props = (obj.get("info") or {}).get("props") or {}
        owner = props.get("client.id")
        return (str(owner) if owner is not None else None,
                props.get("node.name", ""))
    return None, ""


def _port_owner(port_id: int, dump: list | None = None) -> tuple[str | None, str]:
    """(owning client id, node name) for the node a port belongs to."""
    data = dump if dump is not None else _pw_dump()
    for obj in data:
        if obj.get("type") != "PipeWire:Interface:Port" or obj.get("id") != port_id:
            continue
        node_id = ((obj.get("info") or {}).get("props") or {}).get("node.id")
        if node_id is None:
            return None, ""
        try:
            return _node_owner(int(node_id), data)
        except (TypeError, ValueError):
            return None, ""
    return None, ""


def _port_node_id(port_id: int, dump: list) -> int | None:
    """Id of the node a port belongs to, None when the port is unknown."""
    for obj in dump:
        if obj.get("type") == "PipeWire:Interface:Port" and obj.get("id") == port_id:
            try:
                return int(((obj.get("info") or {}).get("props") or {})["node.id"])
            except (KeyError, TypeError, ValueError):
                return None
    return None


def grant_link_permissions(out_port: int, in_port: int) -> bool:
    """Give the clients owning these two ports permission to link (#181).

    PipeWire refuses a link when the client owning one end cannot *see* the
    node at the other end. On most systems the session manager grants that and
    nobody notices, but where clients come up as ``access=restricted`` — seen
    on SteamOS — every link ASM needs is denied, the channels reach nothing,
    and there is no audio. The user hits the same wall running ``pw-link`` by
    hand, so it is not something they can work around either.

    ``pw-cli`` connects to the manager socket, which is unrestricted, so it can
    raise permissions for the clients we own. The ``l`` in ``rwxml`` is the
    flag that specifically allows linking and is *not* part of ``rwxm``:
    omitting it is why such a fix appears to do nothing. The permission is
    passed as a number (see :data:`_PW_PERM_RWXML`), never as letters.

    The ``--`` matters as much as the flags. ``-1`` means "every object", but
    pw-cli runs its arguments through getopt first, which reads it as an option
    and dies with ``invalid option -- '1'`` before the command is ever parsed.
    Without the separator this whole repair could not run at all, on any
    system: it failed instantly, in a debug-level log nobody sees, and the
    caller went on retrying a link that stayed refused (#181).

    ``-1`` alone is not always enough (#181, SteamOS after switching to Game
    Mode): it only changes the client's *default* permission, and
    ``pw_impl_client_update_permissions`` skips every global that already has
    an explicit per-object entry (``if (p->id != PW_ID_ANY) continue``). When
    the session manager has set explicit permissions, the link stays refused
    (``check_owner_permissions`` in impl-link.c) however often ``-1`` is
    granted. So each ASM-owned client is also given ``rwxml`` explicitly on
    the four globals the refused link involves: both ports and both nodes.
    That is the whole set the check looks at; the other end's client object
    is not touched.

    Deliberately narrow. Only the two clients at the ends of a link ASM was
    already trying to make are touched, at most once a minute per port pair,
    and only after a refusal — never pre-emptively. Returns True when something
    was granted and the caller should retry the link.
    """
    key = (out_port, in_port)
    now = time.monotonic()
    last = _perm_repair_attempted.get(key)
    if last is not None and now - last < _PERM_REPAIR_RETRY_S:
        return False
    _perm_repair_attempted[key] = now

    if shutil.which("pw-cli") is None:
        return False
    dump = _pw_dump()

    # Only ever raise permissions for clients behind nodes ASM created. The
    # other end of a link is often the physical sink, owned by WirePlumber:
    # granting it anything would be an elevation on a client we do not own,
    # which is not ours to do even inside the user's own session.
    owners: set[str] = set()
    for port in (out_port, in_port):
        owner, node_name = _port_owner(port, dump)
        if owner is None:
            # Daemon-owned: exempt from the check, nothing to grant.
            continue
        if not node_name.startswith(_ASM_OWNED_NODES):
            logger.debug("not raising permissions for client %s (owns %r, not ours)",
                         owner, node_name)
            continue
        owners.add(owner)
    if not owners:
        return False

    objects = [i for i in (_port_node_id(out_port, dump), _port_node_id(in_port, dump),
                           out_port, in_port) if i is not None]
    granted = _grant_owners_rwxml(owners, context="link", objects=objects)
    if granted:
        logger.warning(
            "Link was refused by PipeWire; granted link permission to client(s) %s "
            "and retrying. This system starts our clients restricted (#181).",
            ", ".join(sorted(owners)),
        )
    return granted


# pw-cli binds a proxy to every global it sees on connecting; objects that go
# away meanwhile (a loopback being recreated, filter-chain restarting) earn one
# "no global N" / "unknown resource N op:M" line each on stderr. That is pw-cli's
# own bookkeeping racing the graph, not the permissions command failing — read
# as a refusal, it threw away grants that had worked and the link was never
# retried, exactly on the busy graphs that need it most (#181).
_PW_CLI_REGISTRY_RACE = re.compile(r"\bno global \d+|\bunknown resource \d+ op:")

# PW_PERM_RWXML (r 0400 | w 0200 | x 0100 | l 0020 | m 0010), in octal.
# pw-cli reads the permission with strtol(arg, NULL, 0) — every version from
# 0.3 to 1.6.9 — so the letters "rwxml" parse as 0. Sent that way, the "grant"
# stripped the client of every permission instead: a default of 0 on ``-1``,
# ``-----`` on each object. From v1.2.33 to v1.6.0 the repair made every
# refused link worse, and tests that only checked the argv could not tell
# (#325, reproduced on PipeWire 1.6.9).
_PW_PERM_RWXML = "0730"

# One "  <id|default>: rwxml" line per entry of ``pw-cli get-permissions``.
_PW_CLI_PERM_LINE = re.compile(r"^\s*(default|\d+):\s*([rwxml-]{5})\s*$")


def _read_permissions(owner: str) -> dict[str, str]:
    """``{object id or "default": "rwxml"-style flags}`` for client *owner*.

    Empty when pw-cli prints nothing usable, which tells nothing either way.
    """
    try:
        r = _pw_run(["pw-cli", "--", "get-permissions", owner],
                    check=False, timeout=5, capture_output=True)
    except Exception as exc:  # noqa: BLE001
        logger.debug("could not read permissions of client %s: %r", owner, exc)
        return {}
    perms = {}
    for line in (r.stdout or b"").decode(errors="replace").splitlines():
        m = _PW_CLI_PERM_LINE.match(line)
        if m:
            perms[m.group(1)] = m.group(2)
    return perms


def _grant_took_effect(owner: str, objects: list[int]) -> bool:
    """Read the permissions back: a grant counts when the owner can now see
    every object. pw-cli exits 0 on a grant the server ignored or that set
    something else than asked, so its exit status proves nothing (#325)."""
    perms = _read_permissions(owner)
    if not perms:
        return True
    missing = [str(o) for o in (objects or ["default"])
               if "r" not in perms.get(str(o), perms.get("default", ""))]
    if missing:
        logger.warning("Permission grant to client %s did not take effect on %s "
                       "(#181)", owner, ", ".join(missing))
        return False
    return True


def _grant_owners_rwxml(owners: set[str], context: str,
                        objects: list[int] | None = None) -> bool:
    """Raise each of *owners* to ``rwxml`` on every object. Shared by
    :func:`grant_link_permissions` and :func:`grant_props_permissions`.

    *objects* are global ids that additionally get an explicit ``rwxml`` entry
    for each owner: the ``-1`` default is ignored for any global that already
    carries an explicit permission (#181). ``pw-cli permissions`` takes a
    single ``<client> <object> <perm>`` triple per call, hence one call per id.
    A successful per-object grant counts as granted too: it is the one that
    matters when the session set explicit entries.

    Returns True if at least one owner was actually granted — pw-cli reports
    a failed grant on stderr while still exiting 0, so the exit status alone
    is not trusted (that previously made a refused grant look like a success
    and the caller would retry the link/set-param for nothing). The result is
    then read back with ``get-permissions``.
    """
    granted = False
    for owner in sorted(owners):
        owner_granted = False
        try:
            r = _pw_run(["pw-cli", "--", "permissions", owner, "-1", _PW_PERM_RWXML],
                        check=False, timeout=5, capture_output=True)
        except Exception as exc:
            logger.warning("could not grant %s permissions to client %s: %r",
                           context, owner, exc)
            continue
        err = "\n".join(
            line for line in (r.stderr or b"").decode(errors="replace").splitlines()
            if line.strip() and not _PW_CLI_REGISTRY_RACE.search(line))
        if r.returncode == 0 and not err:
            owner_granted = True
        else:
            logger.warning("pw-cli permissions %s failed: %s", owner,
                           err or f"exit status {r.returncode}")
        for obj_id in dict.fromkeys(objects or ()):
            try:
                r = _pw_run(["pw-cli", "--", "permissions", owner, str(obj_id),
                             _PW_PERM_RWXML],
                            check=False, timeout=5, capture_output=True)
            except Exception as exc:
                logger.debug("could not grant %s permission on %s to client %s: %r",
                             context, obj_id, owner, exc)
                continue
            err = "\n".join(
                line for line in (r.stderr or b"").decode(errors="replace").splitlines()
                if line.strip() and not _PW_CLI_REGISTRY_RACE.search(line))
            if r.returncode == 0 and not err:
                owner_granted = True
            else:
                logger.debug("pw-cli permissions %s %s failed: %s", owner, obj_id,
                             err or f"exit status {r.returncode}")
        if owner_granted and _grant_took_effect(owner, list(dict.fromkeys(objects or ()))):
            granted = True
    return granted


def grant_props_permissions(node_name: str, dump: list | None = None) -> bool:
    """Give the client owning *node_name* permission to have its Props set (#181).

    Same failure family as :func:`grant_link_permissions`, on the same class
    of system (clients coming up ``access=restricted``, seen on SteamOS), but
    hit from a different call site: ``pw-cli set-param`` on a filter-chain
    node (the Sonar EQ live-apply path in ``set_filter_controls``) rather than
    ``pw-link``. Both are refused with the same "Operation not permitted",
    and the repair is the same — raise the *owning* client to ``rwxml`` and
    retry. Until #325 it sent the permission as letters, which pw-cli reads
    as 0, so neither path had ever worked; the numeric grant is confirmed on
    PipeWire 1.6.9 for links, not yet on a restricted system for Props.

    Only ever raises permissions for a client behind a node ASM created
    (same guard as the link case) and no more than once a minute per node
    name, so a system where the grant genuinely does not help is not
    hammered with retries.
    """
    now = time.monotonic()
    last = _perm_repair_attempted_props.get(node_name)
    if last is not None and now - last < _PERM_REPAIR_RETRY_S:
        return False
    _perm_repair_attempted_props[node_name] = now

    if shutil.which("pw-cli") is None:
        return False
    data = dump if dump is not None else _pw_dump()

    if not node_name.startswith(_ASM_OWNED_NODES):
        logger.debug("not raising Props permissions for %r (not ours)", node_name)
        return False

    node_id: int | None = None
    for obj in data:
        if obj.get("type") != "PipeWire:Interface:Node":
            continue
        if ((obj.get("info") or {}).get("props") or {}).get("node.name") == node_name:
            node_id = obj["id"]
            break
    if node_id is None:
        return False

    owner, _ = _node_owner(node_id, data)
    if owner is None:
        return False

    # Also the node itself, explicitly: a ``-1`` grant skips globals that carry
    # an explicit permission entry (see grant_link_permissions, #181).
    granted = _grant_owners_rwxml({owner}, context="props", objects=[node_id])
    if granted:
        logger.warning(
            "set-param on '%s' was refused by PipeWire; granted permission to "
            "client %s and retrying. This system starts our clients restricted "
            "(#181).", node_name, owner,
        )
    return granted


def apply_force_quantum(quantum: int) -> bool:
    """Set PipeWire's forced quantum (buffer size); 0 releases it.

    The HeSuVi surround chain runs 14 convolvers per sink, and with a large
    HRIR it can miss PipeWire's deadline under ordinary desktop load — audible
    as random crackling with nothing in the UI to explain it. A larger quantum
    gives each cycle more time and makes those xruns stop, at the cost of
    proportionally more latency (#183).

    This is a **global** PipeWire setting: it applies to every application on
    the system, not just ASM's chain. That is why the setting behind it
    defaults to off and is the user's call, and why 0 must be written back on
    the way out rather than left behind for the rest of the session.

    Returns True when the value was written (or when there was nothing to do).
    """
    if shutil.which("pw-metadata") is None:
        logger.debug("pw-metadata not found — cannot set clock.force-quantum")
        return False
    try:
        result = _pw_run(
            ["pw-metadata", "-n", "settings", "0", "clock.force-quantum", str(int(quantum))],
            capture_output=True, text=True, timeout=5,
        )
    except Exception as e:
        logger.warning("Could not set clock.force-quantum=%s: %r", quantum, e)
        return False
    if result.returncode != 0:
        logger.warning("pw-metadata clock.force-quantum=%s failed: %s",
                       quantum, (result.stderr or "").strip())
        return False
    if quantum:
        logger.info("Stability mode: forcing PipeWire quantum to %d (system-wide)", quantum)
    else:
        logger.info("Stability mode off: released PipeWire's forced quantum")
    return True


def get_xrun_counts(name_fragments: tuple[str, ...]) -> dict[str, int]:
    """Cumulative xrun counters for our own nodes, from ``pw-top -b -n 1``.

    An xrun is the graph missing its deadline: the convolvers did not finish in
    time and the user hears a click. The counter is monotonic for the lifetime
    of the node, so callers compare successive samples rather than absolute
    values.

    Only nodes whose name contains one of *name_fragments* are returned — we
    diagnose our own chain, and someone else's DAW dropping frames is not ours
    to report on. Returns {} when pw-top is unavailable or its output cannot be
    parsed; callers treat that as "no information", never as "no xruns".
    """
    if shutil.which("pw-top") is None:
        return {}
    try:
        # -b batch mode, one iteration. The first pass prints counters as they
        # stand, which is all we need since we diff across calls.
        result = _pw_run(["pw-top", "-b", "-n", "1"],
                         capture_output=True, text=True, timeout=10)
    except Exception as e:
        logger.debug("pw-top failed: %r", e)
        return {}
    if result.returncode != 0:
        return {}

    counts: dict[str, int] = {}
    for line in (result.stdout or "").splitlines():
        fields = line.split()
        # Layout: S ID QUANT RATE WAIT BUSY W/Q B/Q ERR FORMAT NAME…
        # ERR is the xrun counter, NAME is everything past the format column.
        if len(fields) < 10:
            continue
        name = fields[-1]
        if not any(frag in name for frag in name_fragments):
            continue
        try:
            counts[name] = int(fields[8])
        except (ValueError, IndexError):
            continue
    return counts


# effect_input sinks are internal filter-chain nodes — apps should never
# target them directly. Remap to the corresponding Arctis virtual sink so a
# stale override still lands the app on a real, user-facing destination.
_EFFECT_REMAP = {
    "effect_input.sonar-game-eq": "Arctis_Game",
    "effect_input.sonar-chat-eq": "Arctis_Chat",
    "effect_input.sonar-media-eq": "Arctis_Media",
}

# application.name is often a generic audio-engine label shared by several
# unrelated Electron apps (e.g. Vesktop and Pear Desktop both report
# "Chromium") rather than the actual program name. Keep in sync with
# gui/home_page.py HomePage._GENERIC_APP_NAMES, which drives the same
# disambiguation for the GUI's app tags.
_GENERIC_APP_NAMES = {
    "WEBRTC VoiceEngine", "AudioStream", "Playback", "audio stream",
    "Chromium", "cras", "libcanberra", "speech-dispatcher",
}


def app_override_key(name: str, binary: str) -> str:
    """Return the dict key used to index routing overrides for a stream.

    ``application.name`` alone is not a reliable identity for apps that
    report a generic audio-engine label (issue #108): two unrelated Electron
    apps (e.g. Vesktop and Pear Desktop) can both set ``application.name`` to
    "Chromium", so keying overrides on that name alone made the router treat
    them as a single app and bounce them between each other's targets.

    When *name* is one of those generic names and *binary* is known, return a
    composite ``"name|binary"`` key so each app gets its own override entry.
    Otherwise return *name* unchanged — this is also the legacy key format
    already used in ``routing_overrides.json`` for every non-generic app.
    """
    if name in _GENERIC_APP_NAMES and binary:
        return f"{name}|{binary}"
    return name


STEELSERIES_VENDOR_ID = "0x1038"


_NICK_SUFFIX = re.compile(r" #\d+$")
_HDMI_NICK = re.compile(r"^HDMI \d+$")


def _is_hdmi_node(node_name: str) -> bool:
    return node_name.startswith("alsa_output.") and "hdmi" in node_name.rpartition(".")[2]


def unstable_nicks(sinks) -> set[str]:
    """The ``node.nick`` values that cannot identify a sink over time.

    WirePlumber names every output of one card alike ("USB Audio") and tells
    them apart by a suffix — "USB Audio", "USB Audio #1", "USB Audio #2" — in
    the order the nodes appear. That order changes between restarts and
    replugs: a setting saved as "USB Audio" meant the speakers one session and
    the S/PDIF jack the next (silence). A nick shared outright (#339) is the
    same problem without the suffix. Any nick whose base several sinks have is
    no identity; those sinks are stored by node.name and listed by their full
    description ("USB Audio S/PDIF Output").

    An HDMI/DisplayPort nick never is one either: the same output is "Q95A"
    when the TV was on as PipeWire created the node and "HDMI 0" when it was
    not, so a choice saved under one name was lost under the other.
    """
    groups: dict[str, int] = {}
    nicks = []
    hdmi: set[str] = set()
    for sink in sinks:
        nick = (getattr(sink, "proplist", None) or {}).get("node.nick", "")
        if nick:
            nicks.append(nick)
            if _HDMI_NICK.match(nick) or _is_hdmi_node(getattr(sink, "name", "") or ""):
                hdmi.add(nick)
            base = _NICK_SUFFIX.sub("", nick)
            groups[base] = groups.get(base, 0) + 1
    return hdmi | {n for n in nicks if groups[_NICK_SUFFIX.sub("", n)] > 1}


def sink_identity(sink, unstable: set[str]) -> str:
    """The id a setting stores for *sink*: its nick when that is stable."""
    node_name = sink.proplist.get("node.name", "") or getattr(sink, "name", "")
    nick = sink.proplist.get("node.nick", "")
    return node_name if (not nick or nick in unstable) and node_name else (nick or node_name)


def migrate_unstable_sink_ids(values: dict[str, str | None], sinks,
                              remembered: dict[str, str] | None = None) -> dict[str, str]:
    """New ids for saved settings that still hold an unstable nick.

    Before unstable_nicks(), a picker stored "USB Audio #2" (or a nick
    several sinks shared) as the setting itself. That value matches no entry
    of the lists any more, so the picker showed nothing chosen. It is pinned
    to the ``node.name`` of the one sink that carries the nick right now —
    the output the daemon was already resolving it to. A nick no sink, or
    several sinks, carry is left alone.

    *remembered* is ``{nick: node.name}`` as ASM last resolved them. It pins an
    HDMI nick that is already stale (the TV was off this time), or whose sink
    is not in the graph yet, as at login.

    Returns ``{setting: node_name}`` for the settings to rewrite.
    """
    unstable = unstable_nicks(sinks)
    out: dict[str, str] = {}
    for key, value in values.items():
        if not value:
            continue
        owners = [s for s in sinks
                  if (getattr(s, "proplist", None) or {}).get("node.nick", "") == value]
        if not owners:
            node_name = (remembered or {}).get(value, "")
            if node_name != value and _is_hdmi_node(node_name):
                out[key] = node_name
            continue
        if value not in unstable:
            continue
        if len(owners) != 1:
            continue
        node_name = owners[0].proplist.get("node.name", "") or getattr(owners[0], "name", "")
        if node_name:
            out[key] = node_name
    return out


def sink_label(sink, unstable: set[str]) -> str:
    """What a picker shows for *sink*: a name that tells siblings apart."""
    props = sink.proplist
    nick = props.get("node.nick", "")
    description = getattr(sink, "description", "") or ""
    if nick in unstable:
        return props.get("node.description", "") or description or nick
    return (props.get("node.description", "") or nick or description
            or props.get("node.name", "") or getattr(sink, "name", ""))


def is_external_output_sink(sink, allow_headset: bool = False) -> bool:
    """Return True if *sink* is a hardware output the user can route a channel to.

    A selectable external output is a real playback device that is not one of
    ASM's own virtual/EQ nodes. Previously only ``alsa_output.*`` sinks
    qualified, which silently hid every Bluetooth speaker/headphone — those
    appear as ``bluez_output.*`` (issue #134). Both node-name families are
    accepted here so the whole app (home page combos, tray routing menu, Sonar
    output override) lists Bluetooth devices consistently.

    *allow_headset* separates the two questions this predicate used to conflate:

    * **What may ASM pick on its own?** The headset must stay excluded. It is
      already the destination of the Game/Chat/Media chains, so auto-selecting
      it as the "external" output would silently duplicate a route the user
      never asked for. This is the default, hence ``allow_headset=False``.
    * **What may the user pick deliberately?** The headset belongs in the list.
      Routing the Output channel to it is a legitimate, requested setup: it
      gives a second path to the headset with its own (typically flat) EQ and
      no spatial processing — useful for video editing or music production
      without swapping EQ profiles (issue #139). The user's routing choice is
      sovereign; only the automatic default stays conservative.

    Accepts any object exposing ``.name`` and a ``.proplist`` mapping, so it
    works with ``pulsectl`` sink objects directly.
    """
    name = getattr(sink, "name", "") or ""
    if not (name.startswith("alsa_output") or name.startswith("bluez_output")):
        return False
    if allow_headset:
        return True
    if "SteelSeries" in name:
        return False
    proplist = getattr(sink, "proplist", None) or {}
    if proplist.get("device.vendor.id", "") == STEELSERIES_VENDOR_ID:
        return False
    return True


# What a node.name looks like once the card's profile is stripped out:
# ``alsa_output.pci-0000_09_00.1.hdmi-stereo`` and ``...hdmi-surround71`` are
# the same HDMI output of the same card. ``(stereo|surround...)`` is the only
# part a profile change rewrites, so it is the only part blanked out; ``-extraN``
# (a different connector of the same card) is kept, since that IS a different
# device.
_PROFILE_WORDS = re.compile(r"(stereo|mono|surround-?\d*|multichannel)")


def profile_family(profile_name: str) -> str:
    """*profile_name* with its channel layout blanked out.

    ``output:hdmi-stereo`` and ``output:hdmi-surround71`` share a family
    (``output:hdmi-*``); ``output:hdmi-stereo-extra1`` (another connector) and
    ``output:iec958-stereo`` do not.
    """
    return _PROFILE_WORDS.sub("*", profile_name)


def device_identity(node_name: str) -> tuple[str, str] | None:
    """(card, connector) of an ALSA/Bluetooth sink name, profile-independent.

    A routing pin stores a sink's ``node.name``, and for an ALSA card that name
    ends in the active profile (``...hdmi-stereo``). Switching the card to
    ``hdmi-surround71`` renames the sink, which silently orphaned every pin made
    before it. The identity is what survives: the card part, plus the profile
    suffix with its channel layout blanked out. ``None`` for anything that is
    not a hardware sink (ASM's own nodes, other apps' virtual sinks): those are
    only ever matched by their exact name.
    """
    if not node_name.startswith(("alsa_output.", "bluez_output.")):
        return None
    card, dot, suffix = node_name.rpartition(".")
    if not dot or not card or not suffix:
        return None
    return card, profile_family(suffix)


def resolve_device_name(target: str, candidates) -> str | None:
    """The present sink *target* refers to, or None.

    *candidates* is an iterable of ``(node.name, node.nick)`` for the sinks in
    the graph. In order: the exact name; a nick (what ``external_output_device``
    stores, stable across profiles); the same card and connector under another
    profile. An ambiguous match answers None rather than guessing a device.
    """
    cands = [(n, k) for n, k in candidates if n]
    if not target:
        return None
    if any(n == target for n, _ in cands):
        return target
    by_nick = [n for n, k in cands if k and k == target]
    if len(by_nick) == 1:
        return by_nick[0]
    ident = device_identity(target)
    if ident is not None:
        same = [n for n, _ in cands if device_identity(n) == ident]
        if len(same) == 1:
            return same[0]
    return None


def sink_candidates(sinks) -> list[tuple[str, str]]:
    """``(name, nick)`` pairs for pulsectl sink objects."""
    return [(s.name, (getattr(s, "proplist", None) or {}).get("node.nick", ""))
            for s in sinks]


def node_candidates(data: list) -> list[tuple[str, str]]:
    """``(name, nick)`` pairs for the Audio/Sink nodes of a pw-dump payload."""
    out = []
    for obj in data or []:
        props = (obj.get("info") or {}).get("props") or {}
        if props.get("media.class") == "Audio/Sink" and props.get("node.name"):
            out.append((props["node.name"], props.get("node.nick", "")))
    return out


def _load_overrides() -> dict:
    if OVERRIDES_FILE.exists():
        try:
            return json.loads(OVERRIDES_FILE.read_text())
        except Exception:
            pass
    return {}


def reapply_routing_overrides(timeout_s: float = 6.0) -> int:
    """Re-apply saved routing overrides after a filter-chain restart.

    When the filter-chain service restarts (EQ preset / profile / mode change),
    the ``effect_input.sonar-*-eq`` nodes — and the ``Arctis_*`` pw-loopback
    sinks that feed them — disappear and reappear with new PipeWire IDs. Apps
    such as Discord (Electron) do not re-enumerate their sink when this happens
    and can fall silent or fall back to the physical output until manually
    reconnected.

    This walks ``routing_overrides.json`` ({app_name: sink_name}), waits (with
    retry up to *timeout_s*) for the target virtual sinks to reappear, then
    moves each app's live PulseAudio sink-input back onto its intended sink.

    It is idempotent and safe to call even when ``asm-router`` is also running:
    moving a stream that is already on the right sink is a no-op. Returns the
    number of streams that were moved.

    Errors (pulsectl missing, sink never returns, …) are logged and skipped so
    the caller is never broken by audio-routing issues.
    """
    overrides = _load_overrides()
    if not overrides:
        return 0

    try:
        import pulsectl  # type: ignore
    except Exception as exc:
        logger.debug("pulsectl unavailable, cannot reapply overrides: %s", exc)
        return 0

    # Resolve each override to the real sink name we want the app on, then wait
    # for those sinks to exist again before attempting any move.
    wanted_sinks = {_EFFECT_REMAP.get(name, name) for name in overrides.values()}

    moved = 0
    try:
        with pulsectl.Pulse("asm-reapply-overrides") as pulse:
            deadline = time.monotonic() + timeout_s
            sinks: list = []
            while True:
                sinks = pulse.sink_list()
                present = {s.name for s in sinks}
                # Only wait on Arctis virtual sinks; a physical/external target
                # that genuinely no longer exists must not block the retry loop.
                pending = {
                    n for n in wanted_sinks
                    if n.startswith("Arctis_") and n not in present
                }
                if not pending or time.monotonic() >= deadline:
                    if pending:
                        logger.warning(
                            "Virtual sinks did not reappear in %.1fs: %s",
                            timeout_s, ", ".join(sorted(pending)),
                        )
                    break
                time.sleep(0.2)

            name_to_index = {s.name: s.index for s in sinks}
            sink_inputs = pulse.sink_input_list()

            # Output passthrough: the Output channel's apps sit on the device
            # itself, so a pin on the Output EQ replays onto the device too —
            # onto the EQ they would only be moved back by the router.
            from arctis_sound_manager.external_output import (
                OUTPUT_EQ_SINK, passthrough_sink_name)
            passthrough_sink = passthrough_sink_name(sinks)

            # Those a game sends to the controller are no part of its pin.
            sink_inputs = [si for si in sink_inputs
                           if asks_for_gamepad(si.proplist, sinks) is None]

            for app_key, sink_name in overrides.items():
                if passthrough_sink and sink_name == OUTPUT_EQ_SINK:
                    sink_name = passthrough_sink
                target_name = _EFFECT_REMAP.get(sink_name, sink_name)
                target_idx = name_to_index.get(target_name)
                if target_idx is None:
                    # A pin on a device made under another card profile (HDMI
                    # moved from stereo to 7.1 renames the sink): same device.
                    renamed = resolve_device_name(target_name, sink_candidates(sinks))
                    if renamed is not None:
                        target_name = renamed
                        target_idx = name_to_index.get(renamed)
                if target_idx is None:
                    logger.warning(
                        "Override target '%s' for '%s' not found — skipping",
                        target_name, app_key,
                    )
                    continue
                # Composite key (issue #108): "name|binary" disambiguates apps
                # that share a generic application.name (e.g. two "Chromium"
                # Electron apps). Legacy keys (no "|") have no binary part.
                app_name, sep, app_binary = app_key.partition("|")
                for si in sink_inputs:
                    si_app = si.proplist.get("application.name", "")
                    si_binary = si.proplist.get("application.process.binary", "")
                    if sep:
                        if si_app != app_name or (app_binary and si_binary != app_binary):
                            continue
                    else:
                        # Match on application.name first; fall back to
                        # application.process.binary for Electron apps
                        # (Discord, Slack, …) that set application.name to
                        # their internal WebRTC node name rather than the
                        # product name.
                        if si_app != app_key and si_binary != app_key:
                            continue
                    if si.sink == target_idx:
                        continue
                    try:
                        pulse.sink_input_move(si.index, target_idx)
                        moved += 1
                        logger.info(
                            "Reapplied override: '%s' -> %s", app_key, target_name,
                        )
                    except Exception as exc:
                        logger.warning(
                            "Failed to move '%s' -> %s: %s",
                            app_key, target_name, exc,
                        )
    except Exception as exc:
        logger.warning("reapply_routing_overrides failed: %s", exc)

    return moved


def _stream_key(props) -> str:
    return app_override_key(props.get("application.name", "") or "",
                            props.get("application.process.binary", "") or "")


def snapshot_channel_streams() -> dict[str, str]:
    """{app key: Arctis_* sink} for every app stream on an ASM channel now.

    Taken just before the channels go away (dongle unplugged, headset off):
    the streams then fall back to another output, and only the pinned ones
    (routing_overrides.json) used to come back. An app left on its channel by
    default — a game on Game — stayed on the monitor speakers (#343).
    """
    try:
        import pulsectl  # type: ignore
    except Exception:
        return {}
    snapshot: dict[str, str] = {}
    try:
        with pulsectl.Pulse("asm-snapshot-streams") as pulse:
            names = {s.index: s.name for s in pulse.sink_list()}
            for si in pulse.sink_input_list():
                props = si.proplist
                if props.get("application.process.binary", "") in ("", "pipewire", "pw-loopback"):
                    continue
                sink = names.get(si.sink, "")
                if sink.startswith("Arctis_"):
                    snapshot[_stream_key(props)] = sink
    except Exception as exc:
        logger.warning("snapshot_channel_streams failed: %s", exc)
    return snapshot


def restore_channel_streams(snapshot: dict[str, str], timeout_s: float = 6.0) -> int:
    """Put the apps of *snapshot* back on their channel once it exists again.

    Only streams sitting outside ASM are moved: an app the user has since sent
    to another ASM channel is theirs to keep there, and a pin in
    routing_overrides.json, replayed separately, has the last word.
    """
    if not snapshot:
        return 0
    try:
        import pulsectl  # type: ignore
    except Exception:
        return 0
    pinned = _load_overrides()
    moved = 0
    try:
        with pulsectl.Pulse("asm-restore-streams") as pulse:
            deadline = time.monotonic() + timeout_s
            while True:
                sinks = pulse.sink_list()
                by_name = {s.name: s.index for s in sinks}
                if all(n in by_name for n in set(snapshot.values())) or time.monotonic() >= deadline:
                    break
                time.sleep(0.2)
            names = {s.index: s.name for s in sinks}
            for si in pulse.sink_input_list():
                key = _stream_key(si.proplist)
                target = snapshot.get(key)
                if target is None or key in pinned or target not in by_name:
                    continue
                if _is_asm_sink(names.get(si.sink, "")) or asks_for_gamepad(si.proplist, sinks):
                    continue
                try:
                    pulse.sink_input_move(si.index, by_name[target])
                    moved += 1
                    logger.info("Restored '%s' to %s after reconnect", key, target)
                except Exception as exc:
                    logger.warning("Failed to restore '%s' -> %s: %s", key, target, exc)
    except Exception as exc:
        logger.warning("restore_channel_streams failed: %s", exc)
    return moved


def _parse_pw_dump_output(text: str) -> list | None:
    """Recover a usable dump from ``pw-dump`` output that failed a plain
    ``json.loads`` (issue: random ASM audio dropouts, diagnosed on PipeWire
    1.0.5, Aug 2026).

    A single non-monitor ``pw-dump`` invocation is documented as printing one
    JSON array, but in practice it can print **more than one**, concatenated
    back-to-back with no separator, when a registry object is added/removed
    while pw-dump is still enumerating the graph. The extra document observed
    here is a tiny one-element "tombstone" array like ``[{"id": N, "info":
    null}]`` — and it can appear *before or after* the real dump, so the
    real dump is not reliably "the first document".

    ``json.loads`` treats any trailing bytes after the first valid document
    as a hard parse error ("Extra data"), so ``_pw_dump()`` used to return
    ``[]`` on every one of these — an apparently *empty* PipeWire graph. The
    loopback watchdog (``core.py: _loopback_watchdog``) reads an empty dump
    as "every loopback/EQ target is gone" and escalates to recreating
    loopbacks and restarting the filter-chain service — tearing down and
    rebuilding the exact audio path that was actually fine. That churn is
    the mechanism behind ASM's random audio dropouts, not any real failure
    of PipeWire or the headset.

    This walks every concatenated JSON document in the output via
    ``JSONDecoder.raw_decode`` and returns the largest list (by object
    count) — the real dump always has hundreds of entries; a tombstone has
    exactly one. Returns ``None`` if nothing parseable was found at all.
    """
    decoder = json.JSONDecoder()
    idx = 0
    n = len(text)
    best: list | None = None
    while idx < n:
        while idx < n and text[idx] in " \t\r\n":
            idx += 1
        if idx >= n:
            break
        try:
            obj, end = decoder.raw_decode(text, idx)
        except Exception:
            break
        if isinstance(obj, list) and (best is None or len(obj) > len(best)):
            best = obj
        idx = end
    return best


def pw_dump_or_none(max_age: float = 0.0) -> list | None:
    """Read the PipeWire graph, or ``None`` when it could not be read.

    *max_age* (seconds, default 0 = always read the live graph) lets a
    display-only caller reuse the last successful dump taken by anyone in this
    process, as long as ASM has not touched the graph since. Healing decisions
    must leave it at 0. The returned list is shared: do not mutate it.

    "The graph is empty" and "I could not read the graph" are different
    facts, and conflating them is expensive (CHA-11). A pw-dump slower than
    the timeout — heavy load, a stalled session manager, a very large graph
    — used to come back as ``[]``, which the loopback watchdog reads as
    "every loopback and EQ target is gone" and answers by recreating the
    loopbacks and restarting the filter-chain: it tears down the audio path
    that was actually fine. That churn is the mechanism behind ASM's random
    audio dropouts, and one producer of an empty dump (concatenated JSON
    documents) was already fixed for exactly this reason — the timeout, the
    non-zero exit and a pw-dump missing from PATH were not.

    Callers that decide whether to intervene must use this function and treat
    ``None`` as "no information, do nothing this tick", the way
    ``get_xrun_counts`` already does. :func:`_pw_dump` keeps the old
    empty-list contract for read-only lookups, where a missing node is
    indistinguishable from an unreadable graph anyway.
    """
    global _snap, _snap_wanted
    if max_age > 0:
        _snap_wanted = True
        with _snap_lock:
            cached = _snap
            if (cached is not None and cached[1] == _snap_gen
                    and time.monotonic() - cached[0] <= max_age):
                return cached[2]
    with _snap_lock:
        gen_before = _snap_gen
    taken_at = time.monotonic()
    data = _read_pw_dump()
    if data is not None:
        with _snap_lock:
            if _snap_gen == gen_before and _snap_wanted:
                _snap = (taken_at, gen_before, data)
    return data


def _read_pw_dump() -> list | None:
    """The graph, from the long-lived monitor when it is synced and ASM has not
    just written to the graph, else from a one-shot ``pw-dump``."""
    from arctis_sound_manager import pw_graph_mirror
    if time.monotonic() - _last_invalidate >= pw_graph_mirror.WRITE_SETTLE:
        data = pw_graph_mirror.get_snapshot()
        if data is not None:
            return data
    return _read_pw_dump_oneshot()


def _read_pw_dump_oneshot() -> list | None:
    try:
        # stdout goes to a file, not a pipe: pw-dump writes its ~1.5 MB in
        # chunks of a couple hundred bytes, and subprocess.communicate()
        # answers each one with a poll+read round trip — ~9000 of them, 50 ms
        # of CPU in the calling thread for a 60 ms dump. A file costs ~1 ms.
        try:
            out = tempfile.TemporaryFile("w+", encoding="utf-8")
        except OSError:
            # Read-only/missing TMPDIR (some containers): the pipe path still
            # works, it is just slower. Only the file creation falls back.
            out = None
        if out is None:
            r = _pw_run(["pw-dump"], capture_output=True, text=True, timeout=3)
            text = r.stdout
        else:
            with out:
                r = _pw_run(["pw-dump"], stdout=out, stderr=subprocess.PIPE,
                            text=True, timeout=3)
                text = r.stdout
                if text is None:
                    out.seek(0)
                    text = out.read()
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            recovered = _parse_pw_dump_output(text)
            if recovered is not None:
                logger.info(
                    "pw-dump: output had concatenated JSON documents "
                    "(%d bytes) — recovered the real dump (%d objects) "
                    "instead of treating the graph as empty",
                    len(text), len(recovered),
                )
                return recovered
            raise
    except Exception as e:
        logger.warning("pw-dump failed: %s", e)
        return None


def _pw_dump() -> list:
    """:func:`pw_dump_or_none` with an unreadable graph flattened to ``[]``."""
    data = pw_dump_or_none()
    return data if data is not None else []


def quiesce_filter_chain() -> int:
    """Unlink ASM's filter-chain nodes so the graph stops processing audio.

    Call this right before stopping/restarting the filter-chain service. PipeWire
    1.6.7 segfaults when the filter-chain process is terminated *while it is
    processing a cycle* (issue #100): the crash is in the audio thread, not in the
    config. Dropping the links first parks the nodes, so the SIGTERM lands on an
    idle process.

    The restart tears these links down anyway — doing it ourselves, a moment
    earlier, only removes the race. ASM's loopback watchdog (ensure_loopback_link)
    rebuilds them once the new nodes appear.

    Returns the number of links destroyed.
    """
    data = _pw_dump()
    if not data:
        return 0

    fc_nodes = {
        o["id"]
        for o in data
        if o.get("type") == "PipeWire:Interface:Node"
        and str(
            (o.get("info", {}).get("props") or {}).get("node.name", "")
        ).startswith(("effect_input.", "effect_output."))
    }
    if not fc_nodes:
        return 0

    destroyed = 0
    for o in data:
        if o.get("type") != "PipeWire:Interface:Link":
            continue
        info = o.get("info", {}) or {}
        if info.get("output-node-id") in fc_nodes or info.get("input-node-id") in fc_nodes:
            try:
                _pw_run(["pw-cli", "destroy", str(o["id"])], capture_output=True, timeout=2)
                destroyed += 1
            except Exception as exc:  # link may already be gone — harmless
                logger.debug("quiesce_filter_chain: destroy %s failed: %s", o["id"], exc)

    if destroyed:
        logger.info("quiesce_filter_chain: unlinked %d link(s) before restart", destroyed)
    return destroyed


def unlink_last_hop_into(target_names: set[str], data: list | None = None) -> int:
    """Destroy every link whose *input* side is one of *target_names* (#180).

    Used to voluntarily park the last hop into the headset's physical output
    when the whole graph has been idle for a while (:mod:`idle_detect`), so
    the physical ALSA sink stops receiving anything and can suspend on its
    own — restoring the hardware auto-off timer without ever marking a node
    ``node.passive`` (the #223/#230 root cause: a per-node passive flag made
    each channel's wake state depend on some other channel, and PipeWire's own
    suspend/resume churn under that crashed the filter-chain convolver). This
    is the opposite direction: one explicit, application-level decision, made
    once, that cuts every channel's path to the physical sink at the same
    time — never a per-channel suspend that could leave channels
    inconsistent with each other.

    Everything upstream of the cut (the loopbacks, the EQ chains, HeSuVi) is
    left running exactly as it was — only the last hop is removed. Restoring
    it is a matter of calling the same idempotent ``ensure_*`` functions that
    already own these links (:func:`~arctis_sound_manager.sonar_to_pipewire.
    ensure_spatial_eq_links`, :func:`~arctis_sound_manager.sonar_to_pipewire.
    ensure_physical_output_links`) — nothing needs to remember what was cut.

    *target_names* should be exactly the physical output node names (the
    headset's own ALSA sinks) — never an external destination (HDMI/TV/
    Bluetooth speaker): those are not ASM's to manage the power state of, and
    cutting them would silence audio nothing asked to have silenced.

    Parameters
    ----------
    data:
        Optional pre-fetched ``pw-dump`` payload, so a caller that already
        fetched one this tick does not pay for a second ``pw-dump`` subprocess.

    Returns the number of links destroyed.
    """
    data = data if data is not None else _pw_dump()
    if not data:
        return 0

    target_names = {n for n in target_names if n}
    if not target_names:
        return 0

    target_ids = {
        o["id"]
        for o in data
        if o.get("type") == "PipeWire:Interface:Node"
        and (o.get("info", {}).get("props") or {}).get("node.name") in target_names
    }
    if not target_ids:
        return 0

    destroyed = 0
    for o in data:
        if o.get("type") != "PipeWire:Interface:Link":
            continue
        info = o.get("info", {}) or {}
        if info.get("input-node-id") in target_ids:
            try:
                _pw_run(["pw-cli", "destroy", str(o["id"])], capture_output=True, timeout=2)
                destroyed += 1
            except Exception as exc:  # link may already be gone — harmless
                logger.debug("unlink_last_hop_into: destroy %s failed: %s", o["id"], exc)

    if destroyed:
        logger.info(
            "unlink_last_hop_into: cut %d link(s) into %s (#180 idle)",
            destroyed, sorted(target_names),
        )
    return destroyed


def set_filter_controls(node_name: str, controls: dict[str, float]) -> bool:
    """Live-apply filter-chain control values in one shot, no restart required.

    *node_name* is the ``node.name`` of the filter-chain's own outer node
    (e.g. ``"effect_input.sonar-game-eq"``) — the individual biquad/LADSPA
    nodes declared inside its ``filter.graph`` (``bq0``, ``macro_basses``,
    ``boost``, …) are NOT separate PipeWire objects with their own id; their
    controls are exposed as ``Props`` params on this one outer node, each
    addressed as ``"<internal-name>:<Control>"`` (e.g. ``"bq0:Gain"``,
    ``"macro_basses:Gain"``, ``"boost:Gain"``).

    Verified against a live Sonar EQ node on PipeWire 1.6.7::

        $ pw-cli enum-params <id> Props | grep bq0
              String "bq0:Freq" / "bq0:Q" / "bq0:Gain" ...
        $ pw-cli set-param <id> Props '{ params = [ "bq0:Freq" 31.25 "bq0:Q" 0.707 "bq0:Gain" 6.0 ] }'
        # readback via enum-params confirms every value took effect immediately

    This sidesteps the SIGTERM-during-DSP race that SEGVs filter-chain on
    PipeWire 1.6.7 when a control value change is instead applied by
    regenerating the config and restarting the service (issue #100/#88).

    The whole batch goes in a single ``set-param``, and the node is resolved
    once for it. That matters: a curve edit routinely moves several controls
    at a time (deleting a band shifts every band below it down a rack slot,
    three controls each, doubled on the stereo channels), and a dump plus a
    ``pw-cli`` spawn per control turned a 25 ms apply into a second and a
    half of "pending" — long enough for the next edit to land on top of it.

    Parameters
    ----------
    node_name:
        ``node.name`` of the filter-chain's capture-side node, resolved to a
        PipeWire object id via a fresh ``pw-dump`` (Correctif — issue #123:
        the lookup goes through ``_pw_dump()``/``_pw_run()``, never a raw
        subprocess spawn).
    controls:
        ``{control_key: value}``, e.g. ``{"bq3:Gain": -2.0, "bq3:Freq": 900.0}``.
        An empty mapping is a no-op and succeeds.

    Returns
    -------
    bool
        True when *node_name* was found in the graph and ``pw-cli set-param``
        exited 0 (after one permission-repair retry if the first attempt was
        refused — see :func:`grant_props_permissions`, #181). False when the
        node is not currently present (filter-chain not up yet, or these
        controls belong to a node that does not exist in the running graph)
        or the call still failed after that retry — the caller must treat
        this as a genuine failure, not silently report success, since the
        conf on disk and the running graph now disagree.
    """
    if not controls:
        return True

    data = _pw_dump()
    node_id: int | None = None
    for obj in data:
        if not obj.get("type", "").endswith("Node"):
            continue
        props = obj.get("info", {}).get("props", {})
        if props.get("node.name") == node_name:
            node_id = obj["id"]
            break

    if node_id is None:
        logger.debug("set_filter_controls: node '%s' not in graph", node_name)
        return False

    params = " ".join(f'"{key}" {value}' for key, value in controls.items())
    try:
        r = _pw_run(
            ["pw-cli", "set-param", str(node_id), "Props",
             f'{{ params = [ {params} ] }}'],
            capture_output=True, text=True, timeout=3,
        )
        err = (r.stderr or "").strip()

        # Same failure family as ensure_loopback_link (#181): on a system
        # that starts our clients restricted, PipeWire refuses set-param the
        # same way it refuses pw-link. Raise the owning client's permission
        # once and retry before giving up — see grant_props_permissions().
        # Unlike pw-link, pw-cli exits 0 when a command fails and only prints
        # the error on stderr, so the returncode alone never saw a refusal:
        # every preset looked applied while the graph kept the old curve.
        if _LINK_DENIED in err.lower():
            if grant_props_permissions(node_name, data):
                r = _pw_run(
                    ["pw-cli", "set-param", str(node_id), "Props",
                     f'{{ params = [ {params} ] }}'],
                    capture_output=True, text=True, timeout=3,
                )
                err = (r.stderr or "").strip()

        if r.returncode != 0 or "error" in err.lower():
            logger.warning(
                "set_filter_controls: pw-cli set-param on '%s' (%s) failed: %s",
                node_name, params, err,
            )
            return False
        return True
    except Exception as exc:
        logger.warning(
            "set_filter_controls: exception setting '%s' (%s): %s",
            node_name, params, exc,
        )
        return False


def set_filter_gain(node_name: str, control: str, value: float) -> bool:
    """Live-apply one filter-chain control. See :func:`set_filter_controls`."""
    return set_filter_controls(node_name, {control: value})


def pw_node_exists(name: str, data: list | None = None) -> bool:
    """Return True if a PipeWire node with ``node.name == name`` is currently
    present in the graph.

    Used by the loopback watchdog (Correctif 3, issue #88) to detect when the
    filter-chain EQ nodes have disappeared (dead or crash-looping filter-chain
    service) so the watchdog can call ``ensure_filter_chain_healthy()`` instead
    of endlessly recreating orphan loopbacks to a non-existent target.

    Parameters
    ----------
    name:
        ``node.name`` to search for (e.g. ``"effect_input.sonar-game-eq"``).
    data:
        Optional pre-fetched ``pw-dump`` payload.  When *None*, a fresh
        ``pw-dump`` is executed.
    """
    if data is None:
        data = _pw_dump()
    for obj in data:
        if not obj.get("type", "").endswith("Node"):
            continue
        props = obj.get("info", {}).get("props", {})
        if props.get("node.name") == name:
            return True
    return False


# ASM's own PipeWire nodes that are, structurally, output streams: the
# filter-chain outputs (effect_output.sonar-*-eq, effect_output.virtual-
# surround-*) and the playback half of each channel loopback
# (Arctis_<Channel>_sink_out). None of them carries application.name.
# node.name prefix of the clip recorder's own capture streams (clip_capture
# names them asm-clip-game/chat/media/mic). They are ASM reading its own
# channels, one stream per channel by design — not a recorder to be steered.
CLIP_STREAM_PREFIX = "asm-clip-"

_ASM_STREAM_PREFIXES = ("effect_output.", "effect_input.", CLIP_STREAM_PREFIX)
_ASM_STREAM_NAMES = frozenset(
    f"Arctis_{ch}_sink_out" for ch in ("Game", "Chat", "Media", "Aux"))
# Not ASM's, but plumbing all the same: SteamOS's WirePlumber wraps every ALSA
# device in a loopback pair, and the alsa_loopback_stream.* half is what
# actually feeds the headset. It carries no application.name either (#181).
_SYSTEM_STREAM_PREFIXES = ("alsa_loopback_stream.", "alsa_loopback_device.")


def is_asm_internal_stream(node_name: str) -> bool:
    """Whether *node_name* is one of ASM's own chain nodes, not an app.

    They must never be treated as applications. The media router learns
    "manual moves" from where a stream sits and writes them back as
    overrides, and on a machine with a Bluetooth headset it learned
    ``effect_output.sonar-chat-eq -> bluez_output…`` the moment WirePlumber
    moved everything to the new default — and, worse, ``effect_output.sonar-
    output-eq -> Arctis_Media``: the end of the chain fed back into its own
    start. Every clip and every game then stuttered, and cleaning the
    override file was the only way out. Mirrors home_page's
    ``_is_asm_internal_node`` for the mixer cards.

    The clip recorder's capture streams are here too: the router's capture
    pass (#225) steers every stream found reading a monitor onto the Game
    monitor, and took the recorder's Chat and Media streams with it — every
    clip then carried three copies of Game and no Discord or music at all.

    SteamOS's device loopbacks are here too (#181): the router learned
    ``alsa_loopback_stream.<headset> -> Arctis_Media``, which feeds the
    headset's own output back into a channel that plays into it. WirePlumber
    cannot activate that cycle, so the headset received nothing at all.
    """
    return (node_name.startswith(_ASM_STREAM_PREFIXES + _SYSTEM_STREAM_PREFIXES)
            or node_name in _ASM_STREAM_NAMES)


def get_native_streams(data: list | None = None) -> list[dict]:
    """
    Return native PipeWire audio output streams (not PulseAudio clients).
    Each entry: {id, app_name, pid, sink_name, sink_id}
    """
    if data is None:
        data = _pw_dump()

    # Build maps
    sinks: dict[int, str] = {}          # node-id -> node.name
    streams: dict[int, dict] = {}       # node-id -> props

    for obj in data:
        info  = obj.get("info", {})
        props = info.get("props", {})
        oid   = obj.get("id", -1)
        mc    = props.get("media.class", "")

        if mc == "Audio/Sink":
            sinks[oid] = props.get("node.name", "")

        if mc == "Stream/Output/Audio":
            # Skip PulseAudio clients — pulsectl handles them
            if props.get("client.api") == "pipewire-pulse":
                continue
            # A raw ALSA/native PipeWire client (issue #243: SMAPI-launched
            # Stardew Valley, a .NET/Mono app) routinely never sets
            # application.name at all — only node.name (which is what
            # bug_reporter._audio_graph already falls back to when printing
            # this exact node, so a report and this scan must not disagree
            # on whether the app is even there). Skipping on an empty
            # application.name silently dropped the stream from every
            # channel card: it kept playing (whatever sink WirePlumber
            # picked), just invisible and undraggable in the mixer.
            # Never ASM's own chain nodes, whatever names they carry: the
            # node.name fallback below is exactly what turned them into
            # "apps" the router would route (see is_asm_internal_stream).
            if is_asm_internal_stream(props.get("node.name", "")):
                continue
            app = (
                props.get("application.name")
                or props.get("application.process.binary")
                or props.get("node.name")
                or ""
            )
            if not app:
                continue
            streams[oid] = {
                "id":       oid,
                "app_name": app,
                "pid":      str(props.get("application.process.id", "0")),
                "props":    props,
            }

    # PipeWire's ALSA plugin names the program and its process on the client
    # object only: a Wine game playing through it ("PipeWire ALSA
    # [wine64-preloader]") could not be told from any other app and stayed on
    # the default channel, and so did native Steam games. Found by @Denkiyaa
    # (#485).
    clients = {obj.get("id"): obj.get("info", {}).get("props", {})
               for obj in data if obj.get("type") == "PipeWire:Interface:Client"}
    for s in streams.values():
        client = clients.get(s["props"].get("client.id")) or {}
        missing = {key: client[key]
                   for key in ("application.process.binary",
                               "application.process.id", "pipewire.sec.pid")
                   if client.get(key) and not s["props"].get(key)}
        if missing:
            s["props"] = {**s["props"], **missing}
            s["pid"] = str(s["props"].get("application.process.id", "0"))

    # Resolve connected sink via links
    for obj in data:
        if obj.get("type") != "PipeWire:Interface:Link":
            continue
        info   = obj.get("info", {})
        src_id = info.get("output-node-id", -1)
        dst_id = info.get("input-node-id", -1)
        if src_id in streams and dst_id in sinks:
            streams[src_id]["sink_name"] = sinks[dst_id]
            streams[src_id]["sink_id"]   = dst_id

    for s in streams.values():
        s.setdefault("sink_name", None)
        s.setdefault("sink_id", None)

    return list(streams.values())


_CHANNEL_SINKS = {
    "Arctis_Game": "game",
    "Arctis_Chat": "chat",
    "Arctis_Media": "media",
    "Arctis_Aux": "aux",
    "effect_input.sonar-output-eq": "output",
}


def playing_channels(data: list | None = None, max_age: float = 0.0) -> set[str] | None:
    """Return the ASM channels ("game", "chat", ...) an app is playing into.

    A channel counts when at least one app stream — native or pipewire-pulse,
    unlike :func:`get_native_streams` — is linked to its sink and running.
    The virtual sinks themselves are always running (the loopback drives
    them), so only the app side says whether anything is actually heard.
    Output has no virtual sink: an app played straight into an external
    device (the same ones the Output card lists) counts as Output too.
    A paused/corked stream is ``"paused"``/``"idle"`` and does not count.

    ``None`` when the graph could not be read. *max_age* is forwarded to
    :func:`pw_dump_or_none` (display callers only).
    """
    if data is None:
        data = pw_dump_or_none(max_age)
        if data is None:
            return None

    sinks: dict[int, str] = {}      # node-id -> channel
    running: set[int] = set()       # running app stream node-ids
    for obj in data:
        if obj.get("type") != "PipeWire:Interface:Node":
            continue
        info = obj.get("info") or {}
        props = info.get("props") or {}
        mc = props.get("media.class", "")
        name = props.get("node.name", "")
        if mc == "Audio/Sink" and name in _CHANNEL_SINKS:
            sinks[obj.get("id", -1)] = _CHANNEL_SINKS[name]
        elif mc == "Audio/Sink" and is_external_output_sink(
                SimpleNamespace(name=name, proplist=props)):
            sinks[obj.get("id", -1)] = "output"
        elif (mc == "Stream/Output/Audio" and info.get("state") == "running"
              and not is_asm_internal_stream(name)):
            running.add(obj.get("id", -1))

    channels: set[str] = set()
    for obj in data:
        if obj.get("type") != "PipeWire:Interface:Link":
            continue
        info = obj.get("info") or {}
        if info.get("output-node-id") in running:
            ch = sinks.get(info.get("input-node-id"))
            if ch:
                channels.add(ch)
    return channels


def loopback_link_target(playback_name: str, data: list | None = None) -> str | None:
    """Return the node.name of the node currently linked as the input of *playback_name*.

    In other words: given the ``node.name`` of the playback side of a
    ``pw-loopback`` (e.g. ``"Arctis_Game_sink_out"``), return the name of the
    downstream node that PipeWire has actually wired it to
    (e.g. ``"effect_input.sonar-game-eq"`` when correctly linked, or
    ``"alsa_output.usb-SteelSeries_..."`` when WirePlumber has mis-routed it).

    Parameters
    ----------
    playback_name:
        ``node.name`` of the loopback playback node to inspect.
    data:
        Optional pre-fetched ``pw-dump`` payload (list of objects).  When
        *None*, a fresh ``pw-dump`` is executed.

    Returns
    -------
    str | None
        The ``node.name`` of the linked input node, or *None* if the loopback
        is not currently linked to anything, *playback_name* is ambiguous
        (see below), or an error occurred.

    Ambiguity handling (CHA-1, read-only counterpart):
        Resolving *which* node produced a link matters just as much here as
        it does in :func:`ensure_loopback_link` — if two nodes share
        *playback_name*, iterating the dump and returning on the first
        matching Link answers about *whichever one happened to be found
        first*, not about the one the caller (the loopback watchdog, or a
        diagnostics view) actually means. That is silently misleading in
        exactly the way CHA-1 warns about, even though this function never
        touches the graph.

        So *playback_name* is resolved through the same
        :func:`_index_nodes_by_name` / :func:`_resolve_unique_node_id` path
        the write-side siblings use, and an ambiguous name returns *None*
        with a loud ``ERROR`` log — same sentinel as "not linked yet". This
        is deliberately *not* the same as those siblings' "refuse to act"
        behaviour: refusing to link protects a mutation, but a query has
        nothing to protect by refusing — it would only turn a transient,
        self-healing bit of uncertainty into a dead end for whoever reads
        the answer. The existing caller contract already treats *None* as
        "leave it alone, don't act on this tick" (see
        ``core.py``'s ``_loopback_watchdog``), which is exactly the right
        response to "I can't currently tell which node this is" — safer
        than guessing, and it resolves itself the moment the duplicate goes
        away.

        The downstream side (the node the link actually points *at*) needs
        no such treatment: once *playback_name* resolves to one concrete
        node id, the link is looked up by that id, and the reported input
        node is identified by its own id too — a duplicate name on that side
        cannot make this function point at the wrong node, it can only make
        the string it returns collide with another node's name (which is
        already true of node.name in general, and orthogonal to what this
        function is answering).
    """
    try:
        if data is None:
            data = _pw_dump()

        # Build id → node.name map for all Node objects (used to name the
        # downstream/input side of the link once found).
        node_names: dict[int, str] = {}
        for obj in data:
            obj_type = obj.get("type", "")
            if not obj_type.endswith("Node"):
                continue
            props = obj.get("info", {}).get("props", {})
            node_name = props.get("node.name", "")
            if node_name:
                node_names[obj["id"]] = node_name

        # Resolve playback_name to exactly one node id, refusing ambiguity
        # (CHA-1) instead of guessing which same-named node the caller meant.
        nodes_by_name = _index_nodes_by_name(data)
        playback_id = _resolve_unique_node_id(nodes_by_name, playback_name, "loopback_link_target")
        if playback_id is None:
            return None

        # Find the Link whose output node is playback_id.
        for obj in data:
            obj_type = obj.get("type", "")
            if not obj_type.endswith("Link"):
                continue
            props = obj.get("info", {}).get("props", {})
            output_node_id = props.get("link.output.node")
            input_node_id = props.get("link.input.node")
            if output_node_id is None or input_node_id is None:
                continue
            if output_node_id == playback_id:
                return node_names.get(input_node_id)

        # No link found for this playback node — orphan / not yet linked.
        return None
    except Exception as e:
        logger.warning("loopback_link_target failed: %s", e)
        return None


def relink_loopback_playback(playback_name: str, target_name: str, data: list | None = None) -> bool:
    """Relink the playback side of a pw-loopback to *target_name* via pw-metadata.

    Instructs WirePlumber to reconnect *playback_name* to *target_name* by
    writing ``target.node`` in PipeWire metadata — no process is killed or
    restarted.  This keeps the corresponding PA sink (e.g. ``Arctis_Chat``)
    alive in applications like Discord that enumerate devices once at startup.

    Returns True when the pw-metadata command succeeds, False if either node
    is not found or the command fails.
    """
    try:
        if data is None:
            data = _pw_dump()

        # Resolve both names through the ambiguity-refusing lookup (CHA-1).
        # A duplicate name matters more here than anywhere else: the second
        # pw-metadata write below stores target.object *by name*, so a node
        # impersonating the target would keep the hijack across
        # filter-chain restarts and reboots, not just for this tick.
        nodes_by_name = _index_nodes_by_name(data)
        playback_id = _resolve_unique_node_id(
            nodes_by_name, playback_name, "relink_loopback_playback")
        target_id = _resolve_unique_node_id(
            nodes_by_name, target_name, "relink_loopback_playback target")

        if playback_id is None:
            logger.warning("relink_loopback_playback: '%s' not found in pw-dump", playback_name)
            return False
        if target_id is None:
            logger.warning("relink_loopback_playback: target '%s' not found in pw-dump", target_name)
            return False

        _pw_run(
            ["pw-metadata", str(playback_id), "target.node", str(target_id)],
            check=True, timeout=3, capture_output=True,
        )
        # WirePlumber >= 0.5 resolves target.object (by node.name or
        # object.serial) with priority over the deprecated target.node (node ID).
        # Write target.object using the node name — WirePlumber accepts it and
        # it survives filter-chain restarts that change node IDs.
        # We do not use object.serial here because it requires an extra pw-dump
        # lookup and would add complexity without meaningful benefit: node.name
        # is stable within a PipeWire session and is already used by loopback_manager.
        _pw_run(
            ["pw-metadata", str(playback_id), "target.object", target_name],
            check=True, timeout=3, capture_output=True,
        )
        logger.info(
            "relink_loopback_playback: '%s' → '%s' (node %d → %d)",
            playback_name, target_name, playback_id, target_id,
        )
        return True
    except Exception as exc:
        logger.warning("relink_loopback_playback failed: %s", exc)
        return False


def _node_ports(data: list, node_id: int, direction: str) -> dict[str, int]:
    """Map ``audio.channel`` → global port id for the ports of *node_id*.

    *direction* is the PipeWire ``port.direction`` ("in" or "out"). Ports with
    no ``audio.channel`` (control/monitor ports) are skipped. When a node has
    two ports sharing a channel (should not happen for our loopbacks) the last
    one wins — the caller only needs one link per channel.
    """
    ports: dict[str, int] = {}
    for obj in data:
        if not obj.get("type", "").endswith("Port"):
            continue
        props = obj.get("info", {}).get("props", {})
        if props.get("node.id") != node_id:
            continue
        if props.get("port.direction") != direction:
            continue
        channel = props.get("audio.channel")
        if not channel or channel == "UNK":
            continue
        ports[channel] = obj["id"]
    return ports


def node_input_channel_count(name: str, data: list | None = None) -> int | None:
    """How many audio channels the sink *name* takes, from its input ports.

    None when the node is not in the graph (or the name is ambiguous), so a
    caller can tell "unknown" from a real count.
    """
    if data is None:
        data = _pw_dump()
    node_id = _resolve_unique_node_id(_index_nodes_by_name(data), name, "node_input_channel_count")
    if node_id is None:
        return None
    return len(_node_ports(data, node_id, "in")) or None


def sink_has_multichannel_stream(sink_name: str, data: list | None = None) -> bool:
    """True when something plays 5.1 or more into the sink *sink_name*.

    Read from each stream's negotiated Format, not its ports: a stream linked
    into a 7.1 sink shows 8 ports even when it carries stereo.
    """
    if data is None:
        data = _pw_dump()
    sink_id = _resolve_unique_node_id(_index_nodes_by_name(data), sink_name,
                                      "sink_has_multichannel_stream")
    if sink_id is None:
        return False
    sources = {
        obj["info"].get("output-node-id") for obj in data
        if obj.get("type", "").endswith("Link")
        and (obj.get("info") or {}).get("input-node-id") == sink_id
    }
    for obj in data:
        if obj.get("id") not in sources:
            continue
        for fmt in ((obj.get("info") or {}).get("params") or {}).get("Format") or []:
            if isinstance(fmt, dict) and (fmt.get("channels") or 0) > 2:
                return True
    return False


# Canonical channel ordering used by the positional fallback below. Only the
# relative order matters (not the exact set of names PipeWire may ever emit).
_CANONICAL_CHANNEL_ORDER = ("FL", "FR", "FC", "LFE", "RL", "RR", "SL", "SR", "RC", "MONO")

#: Pairs whose positional fallback has already been reported, so it is said
#: once instead of on every watchdog pass.
#:
#: The fallback is a property of two nodes, not of a pass: an 8ch positioned
#: source into an AUX-named pro-audio sink resolves positionally the first
#: time and every time after. Logged unconditionally, it produced three or four
#: INFO lines every five seconds for as long as the daemon ran — on a Nova Pro
#: it is *every* loopback, since the headset's sink names its ports AUX0/AUX1.
#: `journalctl -n 100` then reaches about two minutes back, so bug reports from
#: exactly the devices that need investigating carried nothing else: no device
#: init, no HID error, nothing (#219).
_POSITIONAL_FALLBACK_SEEN: set[tuple[str, str]] = set()


def _log_positional_fallback(what: str, out_name: str, in_name: str,
                             out_ports, in_ports) -> None:
    """Say it the first time for this pair, then keep it at debug level."""
    key = (out_name, in_name)
    first = key not in _POSITIONAL_FALLBACK_SEEN
    _POSITIONAL_FALLBACK_SEEN.add(key)
    logger.log(
        logging.INFO if first else logging.DEBUG,
        "%s: positional fallback: '%s' -> '%s' (no shared channel names; out=%s in=%s)",
        what, out_name, in_name, list(out_ports), list(in_ports),
    )


def _channel_sort_key(channel: str) -> tuple:
    """Deterministic sort key for a PipeWire ``audio.channel`` name.

    Ranking (lower sorts first):

    0. Positioned channels from :data:`_CANONICAL_CHANNEL_ORDER`, in that
       canonical order (FL, FR, FC, LFE, RL, RR, SL, SR, RC, MONO).
    1. ``AUXn`` ports — the port names a PipeWire pro-audio profile exposes
       for a headset's physical output/input (issue #129) — ordered
       *numerically* by ``n`` (AUX0 < AUX1 < ... < AUX10), never
       lexicographically (which would sort AUX10 before AUX2).
    2. Anything else, ordered alphabetically as a last resort so the result
       stays fully deterministic even for unrecognised channel names.
    """
    if channel in _CANONICAL_CHANNEL_ORDER:
        return (0, _CANONICAL_CHANNEL_ORDER.index(channel), channel)
    if channel.startswith("AUX") and channel[3:].isdigit():
        return (1, int(channel[3:]), channel)
    return (2, 0, channel)


_SURROUND_FOLD = {"SL": "RL", "SR": "RR", "RL": "SL", "RR": "SR"}


def _resolve_channel_pairs(
    out_ports: dict[str, int], in_ports: dict[str, int],
) -> list[tuple[int, int]]:
    """Resolve which output port links to which input port.

    Prefers channel-**name** matching (FL→FL, FR→FR, …) — this is what every
    shipped loopback/EQ/HeSuVi node uses today and must keep working exactly
    as before. Only when **no** channel name is shared between the two sides
    (e.g. a positioned 8ch source, like the Sonar Media EQ output, feeding a
    pro-audio headset sink whose ports are named ``AUX0``/``AUX1`` instead of
    ``FL``/``FR`` — issue #129) does this fall back to **positional**
    matching: source channels sorted into canonical order (FL, FR, FC, …)
    zipped against target ports in their natural order (AUX0, AUX1, …),
    paired up to the shorter side.

    Returns a list of ``(out_port_id, in_port_id)`` pairs. Returns an empty
    list if either side has no ports at all.
    """
    if not out_ports or not in_ports:
        return []

    common = [channel for channel in out_ports if channel in in_ports]
    if common:
        pairs = [(out_ports[channel], in_ports[channel]) for channel in common]
        # A 5.1 receiver has one surround pair, named either side or rear;
        # 7.1 has both. The pair it lacks folds into the pair it has (two
        # links into one input port sum), as a 7.1 → 5.1 downmix does,
        # rather than being dropped.
        for channel, partner in _SURROUND_FOLD.items():
            if channel in out_ports and channel not in in_ports and partner in in_ports:
                pairs.append((out_ports[channel], in_ports[partner]))
        return pairs

    # No shared channel name — positional fallback (issue #129).
    src = [out_ports[channel] for channel in sorted(out_ports, key=_channel_sort_key)]
    dst = [in_ports[channel] for channel in sorted(in_ports, key=_channel_sort_key)]
    return list(zip(src, dst))


SONAR_OUTPUT_NODE = "effect_output.sonar-output-eq"


def retarget_output(target_name: str, data: list | None = None) -> bool:
    """Point the Sonar Output chain at *target_name* without restarting anything.

    Switching the Output channel's device used to go through a full
    filter-chain/loopback recreate, which kills the ``pw-loopback`` process —
    and that process *is* the virtual sink. Destroying it orphans every stream
    playing to it: PipeWire scatters them onto whatever sink it can find, a new
    sink appears with a new id, and ASM then has to chase the streams back. The
    audible result is exactly what switching between a Bluetooth headset and
    the Arctis produces — sound that does not come back, and channels that end
    up on the wrong device.

    Re-linking avoids all of it. The virtual sink never leaves the graph, so no
    stream is ever orphaned; only the link downstream of the equaliser moves.
    :func:`ensure_loopback_link` already tears down links to any node other
    than the requested target, so this is a complete switch rather than an
    additional destination.
    """
    if not target_name:
        return False
    return ensure_loopback_link(SONAR_OUTPUT_NODE, target_name, data=data)


def _index_nodes_by_name(data: list) -> dict[str, list[int]]:
    """Group every Node's id by its ``node.name``.

    PipeWire does not enforce uniqueness of ``node.name`` — nothing stops an
    unrelated (or actively hostile) process from creating a node that shares
    the name of one ASM owns (issue CHA-1, reproduced live: a
    ``pw-loopback`` started with
    ``node.name=effect_input.sonar-media-eq`` hijacked the real Sonar Media
    EQ's link). A plain ``dict[str, int]`` built by iterating the dump is
    last-writer-wins — whichever node happens to appear last silently
    becomes "the" node of that name. Returning every id per name instead
    lets the caller (:func:`_resolve_unique_node_id`) detect and refuse the
    ambiguous case rather than guess.
    """
    index: dict[str, list[int]] = {}
    for obj in data:
        if not obj.get("type", "").endswith("Node"):
            continue
        props = obj.get("info", {}).get("props", {})
        name = props.get("node.name", "")
        if name:
            index.setdefault(name, []).append(obj["id"])
    return index


def _resolve_unique_node_id(
    nodes_by_name: dict[str, list[int]], name: str, caller: str,
) -> int | None:
    """Resolve *name* to exactly one node id, refusing ambiguity outright.

    Returns ``None`` both when *name* is absent (the ordinary "not up yet"
    case, left to the caller to log at debug level) and when it is
    ambiguous. The ambiguous case is logged here, loudly, because it is
    never a benign race the way a missing node is: a duplicate ASM node
    name in the graph is always a fault — either a bug spawning the same
    node twice, or another process impersonating one of ours — and picking
    either candidate would silently link the wrong one.
    """
    ids = nodes_by_name.get(name, [])
    if len(ids) > 1:
        logger.error(
            "%s: refusing to link '%s' — %d nodes share this name in the "
            "graph (ids=%s); a duplicate node.name is always a fault, "
            "never a legitimate race — investigate what created it",
            caller, name, len(ids), sorted(ids),
        )
        return None
    return ids[0] if ids else None


def ensure_loopback_link(
    playback_name: str, target_name: str, data: list | None = None,
    outcome: dict | None = None,
) -> bool:
    """Ensure the playback side of a ``pw-loopback`` is linked to *target_name*.

    The loopbacks run with ``node.autoconnect=false`` (issue #100), so
    WirePlumber never links their playback node and no competing output device
    (a second USB DAC such as a Creative Pebble Nova, the physical headset, the
    user's default sink…) can ever steal it. ASM owns the link and creates it
    here, matched channel-for-channel (FL→FL, FR→FR, …). The operation is
    idempotent: correct links already present are left untouched, missing ones
    are created, and any link from the playback node to a node *other* than
    *target_name* is torn down.

    Parameters
    ----------
    playback_name:
        ``node.name`` of the loopback playback node (e.g. ``Arctis_Media_sink_out``).
    target_name:
        ``node.name`` of the downstream EQ input (e.g. ``effect_input.sonar-media-eq``).
    data:
        Optional pre-fetched ``pw-dump`` payload; a fresh dump is executed when
        *None*. May be reused across channels within one watchdog tick — links
        for different channels are independent, so slightly stale data is safe.
    outcome:
        Optional dict, filled in with ``created``, ``total`` and ``denied``
        (how many channels PipeWire refused on permissions). A caller that only
        knows "this did not link" cannot tell a refusal from a missing node,
        and those need opposite responses: recreating the loopback fixes the
        second and makes the first worse, since the new client starts just as
        restricted while the recreation drops whatever audio was flowing (#181).

    Returns
    -------
    bool
        True when every source channel that also exists on the target is linked
        to it. False when either node is absent from the graph (the loopback is
        not up yet, or the filter-chain that owns *target_name* is dead) or no
        channel could be matched, so the caller can retry or escalate.
    """
    try:
        if data is None:
            data = _pw_dump()

        nodes_by_name = _index_nodes_by_name(data)
        playback_id = _resolve_unique_node_id(nodes_by_name, playback_name, "ensure_loopback_link")
        target_id = _resolve_unique_node_id(nodes_by_name, target_name, "ensure_loopback_link")
        if playback_id is None:
            logger.debug(
                "ensure_loopback_link: playback '%s' not in graph (or "
                "ambiguous — see any error above)", playback_name,
            )
            return False
        if target_id is None:
            logger.debug(
                "ensure_loopback_link: target '%s' not in graph (or "
                "ambiguous — see any error above)", target_name,
            )
            return False

        out_ports = _node_ports(data, playback_id, "out")
        in_ports = _node_ports(data, target_id, "in")
        if not out_ports or not in_ports:
            logger.warning(
                "ensure_loopback_link: no matchable ports for '%s'→'%s' (out=%s in=%s)",
                playback_name, target_name, list(out_ports), list(in_ports),
            )
            return False

        # Index links whose OUTPUT node is the playback node: keep the ones that
        # already point at the target, and collect any stray links to remove.
        existing: set[tuple[int, int]] = set()
        stray: list[tuple[int, int]] = []
        for obj in data:
            if not obj.get("type", "").endswith("Link"):
                continue
            props = obj.get("info", {}).get("props", {})
            if props.get("link.output.node") != playback_id:
                continue
            pair = (props.get("link.output.port"), props.get("link.input.port"))
            if props.get("link.input.node") == target_id:
                existing.add(pair)
            else:
                stray.append(pair)

        # Tear down any link to a node other than the intended target. With
        # autoconnect=false there should be none, but this keeps the graph clean
        # if a stray link was created before the flag took effect or by a user.
        for out_port, in_port in stray:
            _pw_link(out_port, in_port, delete=True)

        # Resolve which output port links to which input port: channel-NAME
        # matching first (FL→FL, FR→FR, …); only if no name is shared between
        # the two sides does this fall back to positional matching (e.g. an
        # 8ch positioned source into an AUX0/AUX1-named pro-audio sink —
        # issue #129).
        pairs = _resolve_channel_pairs(out_ports, in_ports)
        if not pairs:
            # A source channel the target does not expose at all (e.g. a 2ch
            # loopback into a hypothetical 8ch EQ would leave FC/LFE/… unfed).
            # All shipped EQ nodes are stereo or match 1:1, so this is
            # defensive only.
            return False
        if not any(channel in in_ports for channel in out_ports):
            _log_positional_fallback("ensure_loopback_link", playback_name,
                                     target_name, out_ports, in_ports)

        out_port_to_channel = {port_id: channel for channel, port_id in out_ports.items()}

        ok = True
        linked_any = False
        created = 0
        denied = 0
        for out_port, in_port in pairs:
            channel = out_port_to_channel.get(out_port, "?")
            if (out_port, in_port) in existing:
                linked_any = True
                continue
            r = _pw_link(out_port, in_port)
            err = (r.stderr or b"").decode(errors="replace").strip()

            # A refused link is not a broken graph: on systems that start our
            # clients restricted, PipeWire denies it on permissions alone and
            # every channel ends up reaching nothing (#181). Raise the
            # permission for the two clients involved and try once more, rather
            # than reporting a failure the user cannot act on.
            if r.returncode != 0 and _LINK_DENIED in err.lower():
                if grant_link_permissions(out_port, in_port):
                    r = _pw_link(out_port, in_port)
                    err = (r.stderr or b"").decode(errors="replace").strip()

            if r.returncode == 0:
                linked_any = True
                created += 1
            else:
                ok = False
                if _LINK_DENIED in err.lower():
                    denied += 1
                logger.warning(
                    "ensure_loopback_link: pw-link %s→%s (%s) failed: %s",
                    out_port, in_port, channel, err,
                )

        if created:
            logger.info(
                "ensure_loopback_link: '%s' → '%s' (%d/%d channels linked)",
                playback_name, target_name, created, len(pairs),
            )
        if outcome is not None:
            outcome.update({"created": created, "total": len(pairs),
                            "denied": denied})
        return linked_any and ok
    except Exception as exc:
        logger.warning("ensure_loopback_link failed: %s", exc)
        return False


def object_props(obj: dict) -> dict:
    """Properties of a pw-dump object, {} for one listed without its info."""
    return (obj.get("info") or {}).get("props") or {}


def _capture_links(data: list, capture_id: int):
    """Yield the upstream node and port pair for each link into this capture."""
    for obj in data:
        if not obj.get("type", "").endswith("Link"):
            continue
        props = object_props(obj)
        if props.get("link.input.node") == capture_id:
            yield (props.get("link.output.node"), props.get("link.output.port"),
                   props.get("link.input.port"), obj["info"].get("state"))


def _is_capture_monitor(data: list, source_id: int) -> bool:
    return any(obj.get("id") == source_id
               and object_props(obj).get("media.class") == "Audio/Sink"
               for obj in data)


def _check_capture(source_name, source_id, capture_name, capture_id, pairs, *, complete) -> bool:
    """Verify the previous input is gone, then verify every new link."""
    invalidate_pw_snapshot()
    data = pw_dump_or_none()
    if data is None:
        data = pw_dump_or_none()
    if not data:
        return False
    names = _index_nodes_by_name(data)
    if (names.get(source_name) != [source_id] or names.get(capture_name) != [capture_id]
            or _is_capture_monitor(data, source_id)):
        return False
    # PipeWire can recycle a port ID while the previous mic is being removed.
    fresh = _resolve_channel_pairs(_node_ports(data, source_id, "out"),
                                   _node_ports(data, capture_id, "in"))
    if set(fresh) != set(pairs):
        return False
    linked = set()
    for upstream, out, inp, state in _capture_links(data, capture_id):
        if upstream != source_id or state in ("error", "unlinked"):
            return False
        linked.add((out, inp))
    return not complete or linked.issuperset(pairs)


def capture_route(data: list, capture: str) -> set[tuple[str, str, str]]:
    """Remember a patch by node and channel names, never by reusable IDs."""
    nodes = _index_nodes_by_name(data)
    capture_id = _resolve_unique_node_id(nodes, capture, "capture_route")
    if capture_id is None:
        raise ValueError("Missing or ambiguous microphone capture")
    sources = {ids[0]: name for name, ids in nodes.items() if len(ids) == 1}
    inputs = {pid: ch for ch, pid in _node_ports(data, capture_id, "in").items()}
    route = set()
    for source, out, inp, state in _capture_links(data, capture_id):
        if state not in ("error", "unlinked"):
            outputs = {pid: ch for ch, pid in _node_ports(data, source, "out").items()}
            if source not in sources or out not in outputs or inp not in inputs:
                raise ValueError("Cannot identify the previous microphone connections")
            route.add((sources[source], outputs[out], inputs[inp]))
    return route


def restore_capture_route(capture: str, attempted: str, route: set[tuple[str, str, str]]) -> bool:
    """Undo a failed switch without guessing which ports a manual patch used."""
    try:
        invalidate_pw_snapshot()
        data = _pw_dump()
        nodes = _index_nodes_by_name(data)
        capture_id = _resolve_unique_node_id(nodes, capture, "restore_capture_route")
        if capture_id is None:
            return False
        # A partial switch may have left a live input even when the previous
        # manual route was empty. Leave unrelated user edits alone.
        attempted_id = _resolve_unique_node_id(nodes, attempted, "restore_capture_route")
        for source, out, inp, _ in _capture_links(data, capture_id):
            if source == attempted_id and _pw_link(out, inp, delete=True).returncode:
                return False
        invalidate_pw_snapshot()
        data = _pw_dump()
        current = capture_route(data, capture)
        if current - route:
            return False
        nodes = _index_nodes_by_name(data)
        inputs = _node_ports(data, nodes[capture][0], "in")
        for name, out, inp in route - current:
            source = _resolve_unique_node_id(nodes, name, "restore_capture_route")
            if source is None or _is_capture_monitor(data, source):
                return False
            outputs = _node_ports(data, source, "out")
            if _pw_link(outputs[out], inputs[inp]).returncode:
                return False
        invalidate_pw_snapshot()
        return capture_route(_pw_dump(), capture) == route
    except Exception as exc:
        logger.warning("Could not restore manual microphone routing: %s", exc)
        return False


def ensure_capture_link(
    source_name: str, capture_name: str, data: list | None = None,
) -> bool:
    """Ensure the ASM-owned capture side of a filter-chain is fed by *source_name*.

    Input-side counterpart of :func:`ensure_loopback_link` (issue #127): the
    Sonar Micro EQ's capture node (``effect_input.sonar-micro-eq``) runs with
    ``node.autoconnect = false`` / ``state.restore-target = false`` (the same
    issue #100 "ASM owns this link" pattern, applied to the input side), so
    WirePlumber never links or moves it. Every filter-chain restart triggered
    by a micro EQ edit recreates this node with nothing linked into it, and
    without an explicit enforcement pass WirePlumber can (and does, per issue
    #127) route it to whatever it considers the current default source — a
    second microphone — instead of the Arctis. This function is what
    (re)establishes and enforces the Arctis → micro-EQ link, channel-matched,
    exactly like ``ensure_loopback_link`` does for playback.

    Teardown scope is intentionally **inverted** compared to
    ``ensure_loopback_link``: *source_name* here is a shared physical device
    (the Arctis microphone) that may legitimately feed other consumers too
    (a voice recorder, OBS, a second capture app, …) — tearing down "stray"
    links found on the *source*'s output ports would silently sever those.
    So only links landing on *capture_name*'s input ports are inspected: any
    such link whose upstream is not *source_name* is a mis-route (e.g. a
    competing mic WirePlumber wired in instead) and is torn down; every other
    link leaving *source_name* toward a different destination is left
    completely untouched.

    Parameters
    ----------
    source_name:
        ``node.name`` of the physical microphone source (e.g. the Arctis
        ALSA capture PCM returned by ``sonar_to_pipewire._get_physical_in()``).
    capture_name:
        ``node.name`` of the ASM-owned filter-chain capture node
        (``effect_input.sonar-micro-eq``).
    data:
        Optional pre-fetched ``pw-dump`` payload; a fresh dump is executed
        when *None*. May be reused across a watchdog tick alongside
        ``ensure_loopback_link``/``ensure_spatial_eq_links``. Standalone callers
        also verify changes against the live graph before reporting success.

    Returns
    -------
    bool
        True when every source channel that also exists on the capture node
        is linked to it. False when either node is absent from the graph
        (mic unplugged, filter-chain not up yet) or no channel could be
        matched, so the caller can retry later.
    """
    try:
        standalone = data is None
        if standalone:
            invalidate_pw_snapshot()
            data = _pw_dump()

        nodes_by_name = _index_nodes_by_name(data)
        source_id = _resolve_unique_node_id(nodes_by_name, source_name, "ensure_capture_link")
        capture_id = _resolve_unique_node_id(nodes_by_name, capture_name, "ensure_capture_link")
        if source_id is None:
            logger.debug(
                "ensure_capture_link: source '%s' not in graph (or ambiguous "
                "— see any error above)", source_name,
            )
            return False

        # A sink's "output" ports are its monitor: linking one here does not
        # feed the microphone chain with a microphone, it feeds it with
        # everything the user is listening to, and every app reading the ASM
        # mic then transmits their desktop audio. Refused outright rather than
        # trusted to the callers — this is the one mistake on the input side
        # that is inaudible to the person making it.
        #
        # Looked up by the already-resolved source_id, not by name: a second
        # name→media.class dict would carry the exact same last-writer-wins
        # hazard _resolve_unique_node_id exists to close (issue CHA-1).
        if _is_capture_monitor(data, source_id):
            logger.error(
                "ensure_capture_link: refusing to feed '%s' from '%s' — that is "
                "an output, and its monitor would be transmitted as the "
                "microphone", capture_name, source_name)
            return False
        if capture_id is None:
            logger.debug(
                "ensure_capture_link: capture '%s' not in graph (or ambiguous "
                "— see any error above)", capture_name,
            )
            return False

        out_ports = _node_ports(data, source_id, "out")
        in_ports = _node_ports(data, capture_id, "in")
        if not out_ports or not in_ports:
            logger.warning(
                "ensure_capture_link: no matchable ports for '%s'->'%s' (out=%s in=%s)",
                source_name, capture_name, list(out_ports), list(in_ports),
            )
            return False

        # Index links whose INPUT node is the capture node (the ASM-owned
        # side): keep the ones that already originate from source_id, and
        # collect any stray link — one coming from some OTHER node, e.g. a
        # competing mic WirePlumber mis-routed here — for removal. We never
        # inspect, let alone tear down, links leaving source_id toward some
        # other destination: the physical mic may legitimately feed other
        # consumers and those must be left alone (see docstring).
        existing: set[tuple[int, int]] = set()
        stray: list[tuple[int, int]] = []
        for upstream, out_port, in_port, state in _capture_links(data, capture_id):
            if upstream == source_id and state not in ("error", "unlinked"):
                existing.add((out_port, in_port))
            else:
                stray.append((out_port, in_port))

        # Resolve which output port links to which input port: channel-NAME
        # matching first; only if no name is shared between the two sides
        # does this fall back to positional matching (issue #129 fallback,
        # applied here for consistency with ensure_loopback_link even though
        # a positioned mic feeding an AUX-named capture is not the reported
        # scenario).
        pairs = _resolve_channel_pairs(out_ports, in_ports)
        if not pairs:
            # The capture node does not expose any of the source channels at
            # all (e.g. a stereo mic feeding a mono capture) — nothing to link.
            return False
        if not any(channel in in_ports for channel in out_ports):
            _log_positional_fallback("ensure_capture_link", source_name,
                                     capture_name, out_ports, in_ports)

        # Never connect a second mic on top of a failed disconnect. Another
        # client may have removed the same link, so consult the live graph
        # after a disconnect even if the caller supplied a watchdog snapshot.
        for out_port, in_port in stray:
            if _pw_link(out_port, in_port, delete=True).returncode:
                if not standalone:
                    return False
                break
        if stray and not _check_capture(
                source_name, source_id, capture_name, capture_id, pairs, complete=False):
            return False

        out_port_to_channel = {port_id: channel for channel, port_id in out_ports.items()}

        ok = True
        linked_any = False
        created = 0
        for out_port, in_port in pairs:
            channel = out_port_to_channel.get(out_port, "?")
            if (out_port, in_port) in existing:
                linked_any = True
                continue
            r = _pw_link(out_port, in_port)
            if r.returncode == 0:
                linked_any = True
                created += 1
            else:
                ok = False
                logger.warning(
                    "ensure_capture_link: pw-link %s->%s (%s) failed: %s",
                    out_port, in_port, channel,
                    (r.stderr or b"").decode(errors="replace").strip(),
                )

        if created:
            logger.info(
                "ensure_capture_link: '%s' -> '%s' (%d/%d channels linked)",
                source_name, capture_name, created, len(pairs),
            )
        if standalone and (created or stray):
            return _check_capture(source_name, source_id, capture_name, capture_id,
                                  pairs, complete=True)
        return linked_any and ok
    except Exception as exc:
        logger.warning("ensure_capture_link failed: %s", exc)
        return False


def _is_asm_sink(name: str) -> bool:
    """Return True if *name* (a PulseAudio sink name) belongs to ASM.

    Covers both the virtual ``Arctis_*`` pw-loopback sinks created by ASM
    (Game/Chat/Media/…) and the physical headset sink itself, whose
    ``node.name`` on the ALSA card is something like
    ``alsa_output.usb-SteelSeries_Arctis_Nova_Pro_Wireless-...``.
    """
    if not name:
        return False
    if name.startswith("Arctis_"):
        return True
    return "SteelSeries" in name or "Arctis" in name


def reclaim_misrouted_streams() -> tuple[int, list[str]]:
    """Move application streams that are playing on a non-ASM output device
    (HDMI, S/PDIF, another DAC…) back onto the default ASM headset sink.

    Real-world trigger: an app (e.g. Firefox) ends up routed to a S/PDIF or
    HDMI output — silence, since the user is wearing the headset — and this
    one-shot brings it back without the user hunting through pavucontrol.

    Returns (count_moved, [app display names moved]). Never raises — logs and
    returns (0, []) on any failure (pulsectl missing, no ASM sink found, …).
    """
    try:
        import pulsectl  # type: ignore
    except Exception as exc:
        logger.debug("pulsectl unavailable, cannot reclaim streams: %s", exc)
        return 0, []

    moved = 0
    names: list[str] = []
    try:
        from arctis_sound_manager import shared_pulse
        with shared_pulse.connection() as pulse:
            sinks = pulse.sink_list()
            sink_inputs = pulse.sink_input_list()

            # Pick the target ASM sink: prefer the current default if it is
            # already an ASM sink, then the Game virtual sink, then any
            # physical headset sink.
            target = None
            default_name = pulse.server_info().default_sink_name
            if default_name and _is_asm_sink(default_name):
                target = next((s for s in sinks if s.name == default_name), None)
            if target is None:
                target = next((s for s in sinks if s.name == "Arctis_Game"), None)
            if target is None:
                target = next((s for s in sinks if _is_asm_sink(s.name)), None)

            if target is None:
                logger.warning("reclaim_misrouted_streams: no ASM sink found — skipping")
                return 0, []

            sinks_by_index = {s.index: s for s in sinks}

            for si in sink_inputs:
                props = si.proplist
                binary = props.get("application.process.binary", "")
                app_name = props.get("application.name", "")
                media_name = props.get("media.name", "")

                # Skip ASM's own internal nodes (filter-chain EQ, virtual
                # surround, Sonar loopbacks) — never move those.
                if not binary or binary in ("pipewire", "pw-loopback"):
                    continue
                if any(tag in media_name for tag in ("EQ output", "Virtual Surround", "Sonar")):
                    continue
                if not app_name or asks_for_gamepad(props, sinks):
                    continue

                current_sink = sinks_by_index.get(si.sink)
                if current_sink is None:
                    continue
                if _is_asm_sink(current_sink.name):
                    continue  # already on the headset

                try:
                    pulse.sink_input_move(si.index, target.index)
                    moved += 1
                    names.append(app_name or binary)
                    logger.info(
                        "reclaim_misrouted_streams: moved '%s' from '%s' to '%s'",
                        app_name or binary, current_sink.name, target.name,
                    )
                except Exception as exc:
                    logger.warning(
                        "reclaim_misrouted_streams: failed to move '%s': %s",
                        app_name or binary, exc,
                    )
    except Exception as exc:
        logger.warning("reclaim_misrouted_streams failed: %s", exc)
        return 0, []

    return moved, names


def move_native_stream(stream_node_id: int, target_sink_name: str, data: list | None = None) -> bool:
    """Move a native PipeWire stream to target_sink_name using pw-metadata."""
    if data is None:
        data = _pw_dump()

    # Find target sink node-id
    target_id = None
    for obj in data:
        props = obj.get("info", {}).get("props", {})
        if props.get("media.class") == "Audio/Sink" and props.get("node.name", "") == target_sink_name:
            target_id = obj["id"]
            break

    if target_id is None:
        logger.warning("Sink %s not found", target_sink_name)
        return False

    try:
        _pw_run(
            ["pw-metadata", str(stream_node_id), "target.node", str(target_id)],
            check=True, timeout=3, capture_output=True
        )
        logger.info("Moved native stream %d -> %s (id=%d)", stream_node_id, target_sink_name, target_id)
        return True
    except Exception as e:
        logger.warning("pw-metadata failed: %s", e)
        return False
