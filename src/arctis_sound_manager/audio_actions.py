# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later
"""One queue for every action that talks to the PulseAudio/PipeWire server.

Why: ``pulsectl.Pulse`` is not thread-safe, yet ASM drove one shared connection
from the USB thread, ``threading.Timer`` callbacks and asyncio executors at the
same time. Concurrent default-sink changes and stream moves against the same
graph are what hung PipeWire in #349 and #445. A single worker thread executing
jobs in FIFO order removes the concurrency instead of papering over it with a
lock that every new call site has to remember.

A caller never blocks forever: ``run`` gives up after *timeout* seconds with
:class:`AudioActionTimeout` (a wedged server must not freeze the daemon too).
The worker keeps going, and later jobs run once the stuck one returns. A job
that has not started when its caller gave up is dropped, since acting on a
decision the caller already abandoned (a redirect to a headset that has since
come back) would be worse than not acting.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from concurrent.futures import CancelledError, Future
from concurrent.futures import TimeoutError as _FutTimeout
from typing import Any, Callable

logger = logging.getLogger(__name__)


class AudioActionTimeout(TimeoutError):
    """The audio action did not finish within its timeout."""


class AudioActionQueue:
    def __init__(self, name: str = "asm-audio-actions") -> None:
        self._name = name
        self._jobs: "queue.SimpleQueue[tuple[Future, Callable, tuple, dict] | None]" = queue.SimpleQueue()
        self._thread: threading.Thread | None = None
        self._start_lock = threading.Lock()
        self._stat_lock = threading.Lock()
        self.timeout_count = 0
        self.last_timeout_monotonic: float | None = None

    # -- worker ---------------------------------------------------------
    def _ensure_worker(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        with self._start_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(target=self._loop, name=self._name, daemon=True)
            self._thread.start()

    def _loop(self) -> None:
        while True:
            item = self._jobs.get()
            if item is None:
                return
            fut, fn, args, kwargs = item
            if not fut.set_running_or_notify_cancel():
                continue  # caller timed out before we started: drop it
            try:
                fut.set_result(fn(*args, **kwargs))
            except BaseException as exc:  # noqa: BLE001 - handed back to the caller
                fut.set_exception(exc)

    def in_worker(self) -> bool:
        return self._thread is not None and threading.current_thread() is self._thread

    # -- API ------------------------------------------------------------
    def submit(self, fn: Callable, *args: Any, **kwargs: Any) -> Future:
        """Fire and forget: queue *fn*; the returned future is optional."""
        self._ensure_worker()
        fut: Future = Future()
        self._jobs.put((fut, fn, args, kwargs))
        return fut

    def run(self, fn: Callable, *args: Any, timeout: float = 10.0, **kwargs: Any) -> Any:
        """Run *fn* on the worker and return its result (or re-raise its error).

        Called from the worker itself it runs inline: a queued job that calls
        another queued method would otherwise wait on itself forever.
        """
        if self.in_worker():
            return fn(*args, **kwargs)
        fut = self.submit(fn, *args, **kwargs)
        try:
            return fut.result(timeout=timeout)
        except _FutTimeout:
            fut.cancel()  # no-op if already running; drops it if still queued
            with self._stat_lock:
                self.timeout_count += 1
                self.last_timeout_monotonic = time.monotonic()
            name = getattr(fn, "__qualname__", repr(fn))
            logger.warning("audio action %s did not finish within %.1fs", name, timeout)
            raise AudioActionTimeout(f"{name} timed out after {timeout:.1f}s") from None
        except CancelledError:
            raise AudioActionTimeout("audio action cancelled") from None

    def stats(self) -> tuple[int, float | None]:
        with self._stat_lock:
            return self.timeout_count, self.last_timeout_monotonic


_shared: AudioActionQueue | None = None
_shared_lock = threading.Lock()


def get_queue() -> AudioActionQueue:
    global _shared
    if _shared is None:
        with _shared_lock:
            if _shared is None:
                _shared = AudioActionQueue()
    return _shared
