# SPDX-License-Identifier: GPL-3.0-or-later
import threading
import time

import pytest

from arctis_sound_manager.audio_actions import (AudioActionQueue,
                                                AudioActionTimeout, get_queue)


def test_fifo_order_and_result():
    q = AudioActionQueue()
    out = []
    for i in range(5):
        q.submit(out.append, i)
    assert q.run(lambda: "done") == "done"
    assert out == [0, 1, 2, 3, 4]


def test_exception_is_reraised():
    q = AudioActionQueue()
    with pytest.raises(ValueError):
        q.run(lambda: (_ for _ in ()).throw(ValueError("boom")))


def test_reentrant_call_runs_inline():
    q = AudioActionQueue()
    assert q.run(lambda: q.run(lambda: 42, timeout=0.5), timeout=2) == 42


def test_calls_from_many_threads_never_overlap():
    q = AudioActionQueue()
    inside, seen = [0], []

    def job():
        inside[0] += 1
        seen.append(inside[0])
        time.sleep(0.01)
        inside[0] -= 1

    ts = [threading.Thread(target=q.run, args=(job,)) for _ in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert max(seen) == 1


def test_timeout_then_queue_recovers_and_counts():
    q = AudioActionQueue()
    release = threading.Event()
    with pytest.raises(AudioActionTimeout):
        q.run(release.wait, timeout=0.05)
    assert issubclass(AudioActionTimeout, TimeoutError)
    count, last = q.stats()
    assert count == 1 and last is not None
    release.set()
    assert q.run(lambda: "ok", timeout=2) == "ok"


def test_queued_job_dropped_if_caller_gave_up():
    q = AudioActionQueue()
    release, ran = threading.Event(), []
    q.submit(release.wait)
    with pytest.raises(AudioActionTimeout):
        q.run(ran.append, 1, timeout=0.05)
    release.set()
    q.run(lambda: None, timeout=2)
    assert ran == []


def test_shared_instance():
    assert get_queue() is get_queue()
