# SPDX-License-Identifier: GPL-3.0-or-later
"""The xrun watcher spawns pw-top only while one of our nodes is running (oracle S1)."""
import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import patch

from arctis_sound_manager.core_status import StatusMixin


def _node(name, state):
    return {"type": "PipeWire:Interface:Node",
            "info": {"state": state, "props": {"node.name": name}}}


def _fake():
    f = SimpleNamespace(logger=logging.getLogger("t"), _stopping=False,
                        general_settings=SimpleNamespace(pipewire_quantum=0),
                        _XRUN_NODE_FRAGMENTS=StatusMixin._XRUN_NODE_FRAGMENTS,
                        _XRUN_MIN_PER_SAMPLE=3, _XRUN_CONSECUTIVE=3)
    f._chain_is_running = lambda: StatusMixin._chain_is_running(f)
    return f


def test_chain_is_running_reads_graph_not_pw_top():
    f = _fake()
    with patch("arctis_sound_manager.pw_graph_mirror.get_snapshot",
               return_value=[_node("effect_input.sonar-game-eq", "suspended")]):
        assert StatusMixin._chain_is_running(f) is False
    with patch("arctis_sound_manager.pw_graph_mirror.get_snapshot",
               return_value=[_node("effect_input.sonar-game-eq", "running")]):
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
