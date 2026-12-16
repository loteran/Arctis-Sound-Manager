# SPDX-License-Identifier: GPL-3.0-or-later
"""The xrun watcher spawns pw-top only while one of our nodes is running (oracle S1)."""
import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import patch

from arctis_sound_manager.core_status import StatusMixin


def _node(name, state, cls="Stream/Output/Audio", app=None):
    props = {"node.name": name, "media.class": cls}
    if app:
        props["application.name"] = app
    return {"type": "PipeWire:Interface:Node", "info": {"state": state, "props": props}}


def _fake():
    f = SimpleNamespace(logger=logging.getLogger("t"), _stopping=False,
                        general_settings=SimpleNamespace(pipewire_quantum=0),
                        _XRUN_NODE_FRAGMENTS=StatusMixin._XRUN_NODE_FRAGMENTS,
                        _OWN_STREAM_PREFIXES=StatusMixin._OWN_STREAM_PREFIXES,
                        _XRUN_MIN_PER_SAMPLE=3, _XRUN_CONSECUTIVE=3)
    f._chain_is_running = lambda: StatusMixin._chain_is_running(f)
    return f


def test_chain_is_running_reads_graph_not_pw_top():
    f = _fake()
    # At rest on a real session ASM's own nodes stay "running": no sample.
    own = [_node("effect_output.sonar-game-eq", "running"),
           _node("effect_input.sonar-game-eq", "running", cls="Audio/Sink/Internal"),
           _node("Arctis_Game_sink_out", "running"),
           _node("ds5_haptics_playback_game", "running")]
    with patch("arctis_sound_manager.pw_graph_mirror.get_snapshot", return_value=own):
        assert StatusMixin._chain_is_running(f) is False
    # A paused app stream is not audio either.
    with patch("arctis_sound_manager.pw_graph_mirror.get_snapshot",
               return_value=own + [_node("spotify", "idle", app="Spotify")]):
        assert StatusMixin._chain_is_running(f) is False
    with patch("arctis_sound_manager.pw_graph_mirror.get_snapshot",
               return_value=own + [_node("spotify", "running", app="Spotify")]):
        assert StatusMixin._chain_is_running(f) is True
    with patch("arctis_sound_manager.pw_graph_mirror.get_snapshot", return_value=None):
        assert StatusMixin._chain_is_running(f) is False


def test_loop_does_not_spawn_pw_top_at_rest():
    f = _fake()
    f._chain_is_running = lambda: False
    ticks = {"n": 0}
    real_sleep = asyncio.sleep

    async def fake_sleep(_):
        ticks["n"] += 1
        if ticks["n"] > 3:
            f._stopping = True
        await real_sleep(0)

    with patch("arctis_sound_manager.core_status.asyncio.sleep", fake_sleep), \
            patch("arctis_sound_manager.pw_utils.get_xrun_counts") as pw_top:
        asyncio.run(StatusMixin._xrun_watch_loop(f, period=1.0))
    pw_top.assert_not_called()


def test_a_sample_taken_while_an_app_plays_is_explained_to_the_watch():
    """pw-top runs because an app plays: the behaviour watch must not call it
    a spawn at rest (S1)."""
    from arctis_sound_manager.watch import counters
    from arctis_sound_manager.watch.judge import Limits, judge_s1
    f = _fake()
    f._chain_is_running = lambda: True
    ticks = {"n": 0}
    real_sleep = asyncio.sleep

    async def fake_sleep(_):
        ticks["n"] += 1
        if ticks["n"] > 3:
            f._stopping = True
        await real_sleep(0)

    def fake_pw_top(_):
        counters.record("spawn", "pw-top -b -n")
        return {}

    counters._ring.clear()
    with patch("arctis_sound_manager.core_status.asyncio.sleep", fake_sleep), \
            patch("arctis_sound_manager.pw_utils.get_xrun_counts", fake_pw_top):
        asyncio.run(StatusMixin._xrun_watch_loop(f, period=1.0))
    entries = counters.snapshot()
    assert any(e.kind == "spawn" for e in entries)
    import time
    assert judge_s1(entries, time.time(), Limits(s1_min_minutes=1), 600) == []
