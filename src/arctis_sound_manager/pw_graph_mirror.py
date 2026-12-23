# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""A per-process mirror of the PipeWire graph, kept up to date by one
long-lived ``pw-dump --monitor``.

Why: every graph read in ASM used to spawn a ``pw-dump`` (daemon ~32/min, media
router ~12/min at idle). Each spawn is a PipeWire client that connects and
disconnects, visible to every other client (Discord, issue #469), plus ~1.5 MB
of JSON parsed each time. With the mirror, ``pw_utils._read_pw_dump`` serves
the objects the monitor has already streamed.

What ``pw-dump --monitor`` prints (src/tools/pw-dump.c, PipeWire 1.6.x):

* The first batch is the complete graph, in the same shape as a one-shot dump:
  ``[ {id, type, version, permissions, info|props: {...}}, ... ]`` followed by
  a newline (``dump_objects``, called when the core sync completes).
* Later batches carry each *changed* object **whole** (``info`` already merged
  by libpipewire's ``pw_*_info_update``), so a merge is "replace by id".
* A removal is ``{"id": N, "info": null}`` (``{"id": N, "props": null}`` for
  classes without ``info``): no ``type`` key. Removals are only emitted from
  PipeWire 0.3.51 on, so older pw-dump (Ubuntu 22.04 ships 0.3.48) would leave
  dead objects in the mirror forever: the mirror is not used below 0.3.52.
* Stdout is line buffered; colours are only on a tty, ``-N`` is passed anyway.
* pw-dump does not exit on a closed pipe by itself: it dies with SIGPIPE on its
  next write (CPython restores SIGPIPE to default in the posix_spawn child), so
  an orphan outlives a SIGKILLed parent only until the next graph change.
  A clean exit goes through :func:`stop` (atexit).

Correctness rules (the mirror must never be *less* right than a one-shot):

* Not synced, unhealthy, process dead: ``get()`` returns ``None`` and the caller
  falls back to the one-shot ``pw-dump`` exactly as before. If both fail the
  caller returns ``None`` (audio_health failure semantics are unchanged).
* After ASM's own writes (``pw_utils.invalidate_pw_snapshot``: pw-link,
  loopback start/stop, service restart) the mirror may lag a few ms, and
  healing code reads right afterwards with ``max_age=0``. For
  ``WRITE_SETTLE`` seconds after such a write ``pw_utils`` bypasses the mirror.
  At idle no write happens, so idle reads spawn nothing.
* WirePlumber < 0.5.18 with a ``hide-parent`` rule (#325) re-applies stale
  hidden ids to each *new* client and a long-lived client would keep them: the
  mirror is only used when the ``wireplumber.daemon`` exemption is active (the
  monitor then inherits it) or the problem cannot occur.

Kill switch: ``ASM_PW_MONITOR=0``. Also off when pw-dump is too old, lacks
``--monitor``, or when the process cannot be started repeatedly.
"""

from __future__ import annotations

import atexit
import codecs
import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
from typing import Callable

logger = logging.getLogger(__name__)

# Seconds after one of ASM's own graph writes during which reads bypass the
# mirror and use a one-shot pw-dump.
WRITE_SETTLE = 2.0
# Restart delays after the monitor died, by consecutive failure count.
BACKOFF = (1.0, 2.0, 5.0, 10.0, 30.0)
# A monitor that ran this long is considered healthy: the failure count resets.
STABLE_AFTER = 30.0
# Give up on a stream that never completes a document (garbage).
MAX_BUFFER = 256 * 1024 * 1024
# First pw-dump with removal events.
MIN_PIPEWIRE = (0, 3, 52)
# Unparseable/instant-exit starts tolerated before disabling for the process.
MAX_UNSUPPORTED = 3

_USAGE_ERRORS = ("unrecognized option", "invalid option", "unknown option")


def _enabled_by_env() -> bool:
    return os.environ.get("ASM_PW_MONITOR", "1").strip().lower() not in (
        "0", "false", "no", "off")


def _is_device_node(obj: dict | None) -> bool:
    """A node backed by real hardware (ALSA, bluez): it carries ``device.id``.

    ASM's own nodes (pw-loopback, filter-chain) have none, so their churn is
    never mistaken for the world moving.
    """
    if not isinstance(obj, dict) or obj.get("type") != "PipeWire:Interface:Node":
        return False
    props = (obj.get("info") or {}).get("props") or {}
    return "device.id" in props


def _device_nodes_changed(objects: dict, batch: list) -> bool:
    """True when *batch* adds or removes a hardware node (read before applying it).

    A TV switching on or a display hotplug recreates its HDMI sink; ASM then
    re-routes the Output channel. The behaviour watch must see that as an
    outside event, or the reaction reads as activity "while idle".
    """
    for obj in batch:
        if not isinstance(obj, dict):
            continue
        oid = obj.get("id")
        if not isinstance(oid, int):
            continue
        if "type" not in obj and obj.get("info") is None and obj.get("props") is None:
            if _is_device_node(objects.get(oid)):
                return True
        elif oid not in objects and _is_device_node(obj):
            return True
    return False


def _apply_batch(objects: dict, batch: list) -> None:
    for obj in batch:
        if not isinstance(obj, dict):
            continue
        oid = obj.get("id")
        if not isinstance(oid, int):
            continue
        if "type" not in obj and ("info" in obj or "props" in obj) and (
                obj.get("info") is None and obj.get("props") is None):
            objects.pop(oid, None)          # {"id": N, "info": null}
        else:
            objects[oid] = obj


class GraphMirror:
    def __init__(self, argv: list[str] | None = None,
                 popen: Callable | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 version_ok: Callable[[], bool] | None = None):
        self._argv = argv
        self._popen = popen or subprocess.Popen
        self._clock = clock
        self._version_ok = version_ok
        self._lock = threading.Lock()
        self._objects: dict[int, dict] = {}
        self._synced = False
        self._proc = None
        self._thread: threading.Thread | None = None
        self._stderr = None
        self._failures = 0
        self._next_start = 0.0
        self._started_at = 0.0
        self._disabled = False
        self._stopped = False
        self._unsupported = 0
        self._atexit = False
        self.last_event_monotonic = 0.0
        self.spawn_count = 0

    # -- public ---------------------------------------------------------------

    @property
    def synced(self) -> bool:
        return self._synced

    @property
    def disabled(self) -> bool:
        return self._disabled

    def get(self) -> list | None:
        """The current graph as a new list, or ``None`` if the mirror cannot say."""
        if self._disabled or self._stopped:
            return None
        self._ensure_started()
        proc = self._proc
        with self._lock:
            if not self._synced or proc is None or proc.poll() is not None:
                return None
            return list(self._objects.values())

    def stop(self) -> None:
        """Terminate the monitor; no restart afterwards."""
        self._stopped = True
        self._terminate()

    # -- lifecycle ------------------------------------------------------------

    def _ensure_started(self) -> None:
        with self._lock:
            proc = self._proc
            if proc is not None and proc.poll() is None:
                return
            if self._clock() < self._next_start:
                return
        if proc is not None:
            self._on_exit(proc)
            if self._disabled or self._clock() < self._next_start:
                return
        self._start()

    def _on_exit(self, proc) -> None:
        with self._lock:
            if self._proc is not proc:
                return
            self._proc = None
            self._synced = False
            self._objects = {}
            ran = self._clock() - self._started_at
            self._failures = 0 if ran >= STABLE_AFTER else self._failures + 1
            delay = BACKOFF[min(max(self._failures - 1, 0), len(BACKOFF) - 1)]
            self._next_start = self._clock() + delay
            err = self._read_stderr()
            if any(m in err.lower() for m in _USAGE_ERRORS):
                self._unsupported += 1
                if self._unsupported >= MAX_UNSUPPORTED:
                    self._disabled = True
                    logger.warning("pw-dump --monitor is not supported here "
                                   "(%s): graph mirror disabled", err.strip()[:120])
            logger.info("pw-dump --monitor exited (rc=%s after %.1fs); restart in %.0fs",
                        proc.poll(), ran, delay)

    def _read_stderr(self) -> str:
        f, self._stderr = self._stderr, None
        if f is None:
            return ""
        try:
            f.seek(0)
            return f.read(2000).decode("utf-8", "replace")
        except Exception:
            return ""
        finally:
            try:
                f.close()
            except Exception:
                pass

    def _start(self) -> None:
        if self._version_ok is not None and not self._version_ok():
            self._disabled = True
            return
        argv = self._argv
        if argv is None:
            from arctis_sound_manager import pw_utils
            argv = [pw_utils._abs_exe("pw-dump"), "-m", "-N"]
        try:
            err = tempfile.TemporaryFile("w+b")
        except OSError:
            err = None
        try:
            # Same spawn rules as pw_utils._pw_run: absolute exe, no fork from
            # the libusb process (#123).
            proc = self._popen(argv, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE,
                               stderr=err if err is not None else subprocess.DEVNULL,
                               close_fds=False)
        except Exception as e:
            logger.warning("pw-dump --monitor could not start: %s", e)
            with self._lock:
                self._failures += 1
                self._next_start = self._clock() + BACKOFF[
                    min(self._failures - 1, len(BACKOFF) - 1)]
            if err is not None:
                err.close()
            return
        with self._lock:
            self._proc = proc
            self._stderr = err
            self._synced = False
            self._objects = {}
            self._started_at = self._clock()
            self.spawn_count += 1
        if not self._atexit:
            self._atexit = True
            atexit.register(self.stop)
        t = threading.Thread(target=self._reader, args=(proc,),
                             name="pw-graph-mirror", daemon=True)
        self._thread = t
        t.start()

    def _terminate(self) -> None:
        with self._lock:
            proc, self._proc = self._proc, None
            self._synced = False
            self._objects = {}
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                except Exception:
                    proc.kill()
                    proc.wait(timeout=1.0)
        except Exception:
            pass
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except Exception:
            pass

    # -- stream parsing -------------------------------------------------------

    def _reader(self, proc) -> None:
        decoder = json.JSONDecoder()
        text = codecs.getincrementaldecoder("utf-8")("replace")
        buf = ""
        try:
            while True:
                chunk = proc.stdout.read1(65536) if hasattr(proc.stdout, "read1") \
                    else proc.stdout.read(65536)
                if not chunk:
                    break
                buf += text.decode(chunk)
                buf = self._consume(decoder, buf, proc)
                if buf is None:
                    break
                if len(buf) > MAX_BUFFER:
                    logger.warning("pw-dump --monitor stream not parseable; dropping it")
                    break
        except Exception as e:
            logger.warning("pw-dump --monitor reader failed: %s", e)
        finally:
            # Unhealthy: forget the graph at once so readers fall back, and kill
            # the process if the stream was merely corrupt.
            with self._lock:
                if self._proc is proc:
                    self._synced = False
                    self._objects = {}
            try:
                if proc.poll() is None:
                    proc.terminate()
            except Exception:
                pass
            try:
                proc.wait(timeout=2.0)
            except Exception:
                pass

    def _consume(self, decoder: json.JSONDecoder, buf: str, proc) -> str | None:
        """Parse every complete document at the front of *buf*; return the rest."""
        while True:
            stripped = buf.lstrip()
            if not stripped:
                return ""
            if stripped[0] != "[":
                logger.warning("pw-dump --monitor: unexpected output %r", stripped[:40])
                return None
            # Batches end with "]\n": do not attempt a parse on a partial line.
            if not buf.endswith("\n"):
                return stripped
            try:
                batch, end = decoder.raw_decode(stripped)
            except json.JSONDecodeError:
                return stripped          # incomplete: wait for more bytes
            buf = stripped[end:]
            if not isinstance(batch, list):
                return None
            with self._lock:
                if self._proc is not proc:
                    return None
                # The first batch is the initial dump, not a change.
                changed = self._synced and _device_nodes_changed(self._objects, batch)
                _apply_batch(self._objects, batch)
                self._synced = True
                self.last_event_monotonic = self._clock()
            if changed:
                try:
                    from arctis_sound_manager.watch.counters import note_event
                    note_event("graph:device-node")
                except Exception:
                    pass


# --- process-wide instance ----------------------------------------------------

_mirror: GraphMirror | None = None
_mirror_lock = threading.Lock()
_gate: bool | None = None


def _pipewire_version() -> tuple[int, int, int] | None:
    from arctis_sound_manager import pw_utils
    try:
        r = pw_utils._pw_run(["pw-dump", "--version"], capture_output=True,
                             text=True, timeout=3)
    except Exception:
        return None
    m = re.search(r"Linked with libpipewire (\d+)\.(\d+)\.(\d+)", r.stdout or "")
    return tuple(int(x) for x in m.groups()) if m else None  # type: ignore[return-value]


def _environment_ok() -> bool:
    """Version gate + #325 gate, evaluated once per process."""
    ver = _pipewire_version()
    if ver is None or ver < MIN_PIPEWIRE:
        logger.info("pw-dump %s has no usable --monitor: graph mirror off", ver)
        return False
    from arctis_sound_manager import pw_utils
    wp = pw_utils.wireplumber_version()
    if (wp is not None and wp < pw_utils._SOFTWARE_DSP_FIXED
            and pw_utils._hide_parent_rule_present()
            and os.environ.get("PIPEWIRE_CONFIG_NAME") != str(pw_utils._ASM_CLIENT_CONF)):
        logger.info("WirePlumber < 0.5.18 with hide-parent rule and no #325 "
                    "exemption: graph mirror off")
        return False
    return True


def _gate_ok() -> bool:
    global _gate
    if _gate is None:
        _gate = _environment_ok()
    return _gate


def get_snapshot() -> list | None:
    """The mirrored graph, or ``None`` (disabled, not synced, unhealthy)."""
    global _mirror
    if not _enabled_by_env():
        return None
    with _mirror_lock:
        if _mirror is None:
            _mirror = GraphMirror(version_ok=_gate_ok)
        m = _mirror
    return m.get()


def stop() -> None:
    with _mirror_lock:
        m = _mirror
    if m is not None:
        m.stop()


def _reset_for_tests() -> None:
    global _mirror, _gate
    with _mirror_lock:
        m, _mirror, _gate = _mirror, None, None
    if m is not None:
        m.stop()
