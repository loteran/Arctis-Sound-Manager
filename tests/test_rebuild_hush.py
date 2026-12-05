"""Hushing the outputs while the chain is rebuilt (core_loopbacks)."""
import json
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from arctis_sound_manager import core_loopbacks as cl


class Eng(cl.LoopbacksMixin):
    def __init__(self):
        self.logger = logging.getLogger("t")
        self._hushed, self._hush_timer = set(), None
        self._main_event_loop = MagicMock()


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(cl.shutil, "which",
                        lambda n: {"pactl": "/usr/bin/pactl", "setsid": "/usr/bin/setsid",
                                   "sh": "/bin/sh"}.get(n))
    monkeypatch.setattr("arctis_sound_manager.sonar_to_pipewire._load_channel_outputs",
                        lambda: {}, raising=False)
    calls = []
    muted = {"a": True}

    def run(argv, **kw):
        calls.append((argv, kw))
        if argv[1] == "get-sink-mute":
            return SimpleNamespace(stdout="Mute: yes" if muted.get(argv[2]) else "Mute: no")
        return SimpleNamespace(stdout="")
    monkeypatch.setattr(cl.subprocess, "run", run)
    return SimpleNamespace(calls=calls, state=tmp_path / "arctis_manager" / "hush.json",
                           popen=MagicMock())


def test_mutes_only_unmuted_and_state_written(env):
    e = Eng()
    e._hush_outputs_while_rebuilding({"a", "b"})
    sets = [c[0] for c in env.calls if c[0][1] == "set-sink-mute"]
    assert sets == [["/usr/bin/pactl", "set-sink-mute", "b", "1"]]
    assert e._hushed == {"b"}
    assert json.loads(env.state.read_text()) == ["b"]


def test_unmute_after_window_clears_state(env):
    e = Eng()
    e._hush_outputs_while_rebuilding({"b"})
    e._main_event_loop.call_later.assert_called_once()
    assert e._main_event_loop.call_later.call_args[0][0] == e._REBUILD_HUSH_S
    e._unhush_outputs()
    assert env.calls[-1][0] == ["/usr/bin/pactl", "set-sink-mute", "b", "0"]
    assert not env.state.exists() and e._hushed == set()


def test_spawn_kwargs_are_posix_spawn_safe(env):
    e = Eng()
    e._hush_outputs_while_rebuilding({"b"})
    e._unhush_outputs()
    for argv, kw in env.calls:
        assert argv[0] == "/usr/bin/pactl"
        assert kw["close_fds"] is False and kw["timeout"] == 2
        for bad in ("preexec_fn", "start_new_session", "cwd", "pass_fds"):
            assert bad not in kw


def test_missing_pactl_mutes_nothing(env, monkeypatch):
    monkeypatch.setattr(cl.shutil, "which", lambda n: None)
    e = Eng()
    e._hush_outputs_while_rebuilding({"b"})
    assert env.calls == [] and e._hushed == set() and not env.state.exists()


def test_shutdown_detached_unmute(env, monkeypatch):
    monkeypatch.setattr(cl.subprocess, "Popen", env.popen)
    monkeypatch.setattr(cl.device_state, "get_physical_out_game", lambda: "it's")
    monkeypatch.setattr(cl.device_state, "get_physical_out_chat", lambda: "")
    e = Eng()
    e._hush_outputs_for_shutdown()
    argv, kw = env.popen.call_args[0][0], env.popen.call_args[1]
    assert argv[:3] == ["/usr/bin/setsid", "/bin/sh", "-c"]
    assert "'it'\"'\"'s'" in argv[3] and "/usr/bin/pactl" in argv[3]
    assert kw["close_fds"] is False
    for bad in ("preexec_fn", "start_new_session", "cwd", "pass_fds"):
        assert bad not in kw
    assert env.state.exists()  # cleared by the detached script


def test_shutdown_without_setsid_skips_mute(env, monkeypatch):
    monkeypatch.setattr(cl.shutil, "which", lambda n: "/usr/bin/pactl" if n == "pactl" else None)
    monkeypatch.setattr(cl.device_state, "get_physical_out_game", lambda: "b")
    monkeypatch.setattr(cl.device_state, "get_physical_out_chat", lambda: "")
    e = Eng()
    e._hush_outputs_for_shutdown()
    assert env.calls == []


def test_startup_recovery(env):
    env.state.parent.mkdir(parents=True)
    env.state.write_text(json.dumps(["x", "y"]))
    Eng()._recover_hushed_outputs()
    assert [c[0] for c in env.calls] == [["/usr/bin/pactl", "set-sink-mute", d, "0"] for d in ("x", "y")]
    assert all(c[1]["close_fds"] is False for c in env.calls)
    assert not env.state.exists()


def test_startup_recovery_no_file(env):
    Eng()._recover_hushed_outputs()
    assert env.calls == []
