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
    # The one-time 1.7.14 repair has run: a muted device is the user's.
    (tmp_path / "arctis_manager").mkdir()
    (tmp_path / "arctis_manager" / "legacy-mute-healed").touch()
    monkeypatch.setattr(cl.shutil, "which",
                        lambda n: {"pactl": "/usr/bin/pactl", "systemd-run": "/usr/bin/systemd-run",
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


def _shutdown_env(monkeypatch, game="b"):
    monkeypatch.setattr(cl.device_state, "get_physical_out_game", lambda: game)
    monkeypatch.setattr(cl.device_state, "get_physical_out_chat", lambda: "")


def test_shutdown_unmute_scheduled_outside_the_unit_cgroup(env, monkeypatch):
    # The unmute must go through systemd-run (user manager), never a detached
    # child that KillMode=control-group would kill with the daemon.
    monkeypatch.setattr(cl.device_state, "get_physical_out_game", lambda: "it's")
    monkeypatch.setattr(cl.device_state, "get_physical_out_chat", lambda: "")
    monkeypatch.setattr(cl.subprocess, "Popen", env.popen)
    e = Eng()
    e._hush_outputs_for_shutdown()
    env.popen.assert_not_called()
    argv, kw = [c for c in env.calls if "systemd-run" in c[0][0]][0]
    assert argv[:3] == ["/usr/bin/systemd-run", "--user", "--quiet"]
    assert "--on-active=3" in argv
    assert "--timer-property=AccuracySec=100ms" in argv
    assert "'it'\"'\"'s'" in argv[-1] and "/usr/bin/pactl" in argv[-1]
    assert kw["close_fds"] is False
    for bad in ("preexec_fn", "start_new_session", "cwd", "pass_fds"):
        assert bad not in kw
    assert env.state.exists()  # recovery net until the timer has fired


def test_shutdown_without_systemd_run_skips_mute(env, monkeypatch):
    monkeypatch.setattr(cl.shutil, "which", lambda n: "/usr/bin/pactl" if n == "pactl" else None)
    _shutdown_env(monkeypatch)
    e = Eng()
    e._hush_outputs_for_shutdown()
    assert env.calls == []


def test_shutdown_timer_failure_unmutes_now(env, monkeypatch):
    _shutdown_env(monkeypatch)
    real = cl.subprocess.run

    def run(argv, **kw):
        if "systemd-run" in argv[0]:
            env.calls.append((argv, kw))
            return SimpleNamespace(stdout="", returncode=1)
        return real(argv, **kw)
    monkeypatch.setattr(cl.subprocess, "run", run)
    Eng()._hush_outputs_for_shutdown()
    assert env.calls[-1][0] == ["/usr/bin/pactl", "set-sink-mute", "b", "0"]
    assert not env.state.exists()


def test_shutdown_while_rebuild_hush_pending_stays_recoverable(env, monkeypatch):
    _shutdown_env(monkeypatch)
    e = Eng()
    e._hush_outputs_while_rebuilding({"b"})
    assert e._hushed == {"b"}
    e._hush_outputs_for_shutdown()
    assert e._hushed == set()
    assert json.loads(env.state.read_text()) == ["b"]
    assert any("systemd-run" in c[0][0] for c in env.calls)


def test_startup_recovery(env):
    env.state.parent.mkdir(parents=True, exist_ok=True)
    env.state.write_text(json.dumps(["x", "y"]))
    Eng()._recover_hushed_outputs()
    sets = [c[0] for c in env.calls if c[0][1] == "set-sink-mute"]
    assert sets == [["/usr/bin/pactl", "set-sink-mute", d, "0"] for d in ("x", "y")]
    assert all(c[1]["close_fds"] is False for c in env.calls)
    assert not env.state.exists()


def test_startup_recovery_no_file(env):
    Eng()._recover_hushed_outputs()
    assert env.calls == []


def test_shutdown_hush_recovered_by_next_start_even_if_timer_never_fires(env, monkeypatch):
    """Daemon stops (timer killed/never fires), next daemon recovers."""
    _shutdown_env(monkeypatch)
    sinks = {"b": False}

    def run(argv, **kw):
        env.calls.append((argv, kw))
        if argv[1] == "get-sink-mute":
            return SimpleNamespace(stdout="Mute: yes" if sinks[argv[2]] else "Mute: no")
        if argv[1] == "set-sink-mute":
            sinks[argv[2]] = argv[3] == "1"
        return SimpleNamespace(stdout="", returncode=0)
    monkeypatch.setattr(cl.subprocess, "run", run)
    Eng()._hush_outputs_for_shutdown()
    assert sinks["b"] is True
    # next start: recovery, then the rebuild hush sees the device
    e2 = Eng()
    e2._recover_hushed_outputs()
    assert sinks["b"] is False and not env.state.exists()
    e2._hush_outputs_while_rebuilding({"b"})
    assert sinks["b"] is True
    e2._unhush_outputs()
    assert sinks["b"] is False and not env.state.exists()


def test_failed_recovery_is_adopted_and_ends_unmuted(env, monkeypatch):
    """Sink not ready at start: recovery keeps ownership, rebuild hush skips
    it as 'already muted', the timer unmute still frees it."""
    sinks = {"b": True}
    ready = {"v": False}

    def run(argv, **kw):
        env.calls.append((argv, kw))
        if argv[1] == "get-sink-mute":
            return SimpleNamespace(stdout="Mute: yes" if sinks[argv[2]] else "Mute: no")
        if argv[1] == "set-sink-mute" and (ready["v"] or argv[3] == "1"):
            sinks[argv[2]] = argv[3] == "1"
        return SimpleNamespace(stdout="", returncode=0)
    monkeypatch.setattr(cl.subprocess, "run", run)
    env.state.parent.mkdir(parents=True, exist_ok=True)
    env.state.write_text(json.dumps(["b"]))
    e = Eng()
    e._recover_hushed_outputs()
    assert sinks["b"] is True and e._hushed == {"b"}
    assert json.loads(env.state.read_text()) == ["b"]
    e._hush_outputs_while_rebuilding({"b"})  # sees "yes" but already ours
    e._main_event_loop.call_later.assert_called()
    ready["v"] = True
    e._unhush_outputs()
    assert sinks["b"] is False and not env.state.exists()


def test_user_muted_device_untouched(env, monkeypatch):
    # "a" is muted by the user and absent from the state file: neither the
    # rebuild hush nor recovery nor the unhush may unmute it.
    _shutdown_env(monkeypatch, game="a")
    e = Eng()
    e._hush_outputs_for_shutdown()
    e._hush_outputs_while_rebuilding({"a"})
    e._recover_hushed_outputs()
    e._unhush_outputs()
    assert not [c for c in env.calls if c[0][1] == "set-sink-mute"]


def test_double_shutdown_keeps_recovery_record(env, monkeypatch):
    _shutdown_env(monkeypatch)
    sinks = {"b": False}

    def run(argv, **kw):
        env.calls.append((argv, kw))
        if argv[1] == "get-sink-mute":
            return SimpleNamespace(stdout="Mute: yes" if sinks[argv[2]] else "Mute: no")
        if argv[1] == "set-sink-mute":
            sinks[argv[2]] = argv[3] == "1"
        return SimpleNamespace(stdout="", returncode=0)
    monkeypatch.setattr(cl.subprocess, "run", run)
    e = Eng()
    e._hush_outputs_for_shutdown()
    n = len(env.calls)
    e._hush_outputs_for_shutdown()
    assert len(env.calls) == n
    assert sinks["b"] is True and json.loads(env.state.read_text()) == ["b"]
    # even a fresh engine finding our own mute must not shrink the record
    Eng()._hush_outputs_while_rebuilding({"b"})
    assert json.loads(env.state.read_text()) == ["b"]


def _legacy(env):
    marker = env.state.with_name("legacy-mute-healed")
    marker.unlink()
    return marker


def test_legacy_mute_adopted_once_then_unmuted(env):
    # 1.7.14 left "a" muted with no record: the first rebuild of a newer
    # version takes it as its own and unmutes it after the window.
    marker = _legacy(env)
    e = Eng()
    e._hush_outputs_while_rebuilding({"a", "b"})
    assert e._hushed == {"a", "b"}
    assert json.loads(env.state.read_text()) == ["a", "b"]
    assert marker.exists()
    mutes = [c[0][2:] for c in env.calls if c[0][1] == "set-sink-mute"]
    assert mutes == [["b", "1"]]  # "a" is already muted: not muted again
    e._unhush_outputs()
    unmutes = sorted(c[0][2] for c in env.calls if c[0][1:] and c[0][-1] == "0")
    assert unmutes == ["a", "b"]


def test_legacy_repair_runs_only_once(env):
    _legacy(env)
    Eng()._hush_outputs_while_rebuilding({"b"})  # nothing muted: still consumes the repair
    e = Eng()
    e._hush_outputs_while_rebuilding({"a"})
    assert e._hushed == set()
    assert not [c for c in env.calls if c[0][1] == "set-sink-mute" and c[0][2] == "a"]


def test_legacy_repair_waits_for_a_readable_sink(env, monkeypatch):
    # Sink absent (pactl answers nothing usable): the repair is not spent.
    marker = _legacy(env)
    monkeypatch.setattr(cl.subprocess, "run",
                        lambda argv, **kw: SimpleNamespace(stdout="", returncode=1))
    Eng()._hush_outputs_while_rebuilding({"a"})
    assert not marker.exists()
