"""Bench-side audio I/O for G6: play a tone into a sink, record a monitor.

Every child process is its own session leader, bounded by a timeout and killed
in ``finally``; client names are unique per call so a stale client of an
earlier call is never mistaken for this one.
"""
from __future__ import annotations

import itertools
import json
import os
import signal
import subprocess
import threading
import time

from . import g6
from .g1 import Graph

_seq = itertools.count(1)


def pw_dump(env: dict, timeout: float = 15.0) -> list[dict]:
    r = subprocess.run(["pw-dump"], env=env, capture_output=True, text=True, timeout=timeout)
    return json.loads(r.stdout or "[]")


def _kill(p: subprocess.Popen | None) -> None:
    if p is None or p.poll() is not None:
        return
    try:
        os.killpg(p.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    try:
        p.wait(timeout=1.5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            p.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            pass


def where_is(dump: list[dict], client: str) -> str | None:
    """Name of the sink the stream of client *client* is linked into."""
    g = Graph(dump)
    sids = [i for i, n in g.nodes.items()
            if n["props"].get("application.name") == client
            and str(n["cls"]).startswith("Stream/Output")]
    for l in g.links:
        if l["out"] in sids and l["in"] in g.nodes:
            return g.nodes[l["in"]]["name"]
    return None


def play_and_record(env: dict, sink: str, monitor: str, ignore_pids: set[int],
                    tone_s: float = 1.0) -> dict:
    """Play the reference tone into *sink* and record *monitor*.

    Returns ``{"samples", "landed_on", "client", "error"}``.
    """
    n = next(_seq)
    client = f"oracle-tone-{os.getpid()}-{n}"
    rec_client = f"oracle-rec-{os.getpid()}-{n}"
    data = g6.tone_bytes(seconds=tone_s)
    chunks: list[bytes] = []
    rec = play = None
    result = {"samples": None, "landed_on": None, "client": client, "error": ""}
    try:
        rec = subprocess.Popen(
            ["parec", "--device", monitor, "--raw", "--format=float32le", "--rate=48000",
             "--channels=2", f"--client-name={rec_client}", "--latency-msec=20"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, start_new_session=True)
        ignore_pids.add(rec.pid)

        def _drain():
            try:
                while True:
                    b = rec.stdout.read(65536)
                    if not b:
                        break
                    chunks.append(b)
            except (OSError, ValueError):
                pass
        th = threading.Thread(target=_drain, daemon=True)
        th.start()
        time.sleep(0.5)
        play = subprocess.Popen(
            ["pacat", "--playback", "--raw", "--format=float32le", "--rate=48000",
             "--channels=2", f"--device={sink}", f"--client-name={client}",
             "--stream-name=oracle-tone", "--latency-msec=20"],
            env=env, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True)
        ignore_pids.add(play.pid)
        try:
            play.stdin.write(data)
            play.stdin.close()
        except (BrokenPipeError, OSError):
            result["error"] = "playback pipe broke"
        time.sleep(min(0.6, tone_s / 2))
        try:
            result["landed_on"] = where_is(pw_dump(env), client)
        except (subprocess.TimeoutExpired, ValueError, OSError):
            pass
        try:
            play.wait(timeout=tone_s + 6.0)
        except subprocess.TimeoutExpired:
            result["error"] = "playback did not finish"
        time.sleep(0.6)
    finally:
        _kill(play)
        _kill(rec)
        for p in (play, rec):
            if p is not None:
                ignore_pids.discard(p.pid)
    raw = b"".join(chunks)
    result["samples"] = g6.samples_from_bytes(raw)
    if not raw and not result["error"]:
        result["error"] = "nothing recorded"
    return result
