# SPDX-License-Identifier: GPL-3.0-or-later
"""Exercise the actual mic switch and capture helper with an in-memory graph."""
from types import SimpleNamespace

import pytest

from arctis_sound_manager import device_cycle as dc
from tests.test_device_cycle import DESK, MIC, audio
from tests.test_pw_utils import _link, _node, _port

_CAPTURE = "effect_input.sonar-micro-eq"
_ensure_capture_link = dc.pw.ensure_capture_link


@pytest.fixture
def mic(audio, monkeypatch):
    # The device_cycle fixture normally stubs the whole helper. Here only
    # the pw-link command is faked, including failures and silent no-ops.
    audio.commands = []
    audio.deny = set()
    audio.ignore = set()

    def link(out, inp, delete=False):
        command = (out, inp, delete)
        audio.commands.append(command)
        if command in audio.deny:
            return SimpleNamespace(returncode=1, stderr=b"denied")
        if command not in audio.ignore:
            if delete:
                audio.graph[:] = [row for row in audio.graph
                                  if row["info"]["props"].get("link.output.port") != out
                                  or row["info"]["props"].get("link.input.port") != inp]
            else:
                node = next(row["info"]["props"]["node.id"] for row in audio.graph
                            if row.get("id") == out)
                audio.graph.append(_link(301, node, out, 2, inp))
        return SimpleNamespace(returncode=0, stderr=b"")

    monkeypatch.setattr(dc.pw, "_pw_link", link)
    monkeypatch.setattr(dc.pw, "ensure_capture_link", _ensure_capture_link)
    return audio


def _pairs(graph):
    return {(p["link.output.port"], p["link.input.port"]) for o in graph
            if o["type"].endswith(":Link") and (p := o["info"]["props"])["link.input.node"] == 2}


@pytest.mark.parametrize("failure", ["deny", "ignore"])
def test_failed_disconnect_never_adds_second_mic(mic, failure):
    getattr(mic, failure).add((100, 200, True))
    with pytest.raises(dc.RemoteError):
        dc.cycle_device("micro", [MIC, DESK])
    assert (101, 200, False) not in mic.commands
    assert _pairs(mic.graph) == {(100, 200)}
    assert mic.settings["general"]["micro_input_source"] == "__auto__"


def test_creation_requires_new_link_in_live_graph(mic):
    mic.ignore.add((101, 200, False))
    with pytest.raises(dc.RemoteError):
        dc.cycle_device("micro", [MIC, DESK])
    assert _pairs(mic.graph) == {(100, 200)}


def test_mixed_capture_after_concurrent_link_is_not_a_success(mic, monkeypatch):
    link = dc.pw._pw_link

    def concurrent(out, inp, delete=False):
        result = link(out, inp, delete)
        if out == 101 and not delete:
            mic.graph.append(_link(500, 0, 100, 2, 200))
        return result

    monkeypatch.setattr(dc.pw, "_pw_link", concurrent)
    with pytest.raises(dc.RemoteError):
        dc.cycle_device("micro", [MIC, DESK])
    assert _pairs(mic.graph) == {(100, 200)}


def test_manual_restore_preserves_virtual_sources_and_exact_ports(mic):
    mic.settings["general"]["micro_input_source"] = "__manual__"
    mic.graph[0]["info"]["props"].update({"node.name": "easyeffects_source",
                                          "media.class": "Audio/Source/Virtual"})
    # The user selected the right channel of a stereo virtual source.
    mic.graph.extend([_port(102, 0, "out", "FR"), _link(302, 0, 102, 2, 200)])
    mic.graph[:] = [o for o in mic.graph if o.get("id") != 300]
    mic.deny.add((101, 200, False))
    with pytest.raises(dc.RemoteError):
        dc.cycle_device("micro", [DESK, MIC])
    assert _pairs(mic.graph) == {(102, 200)}
    assert mic.settings["general"]["micro_input_source"] == "__manual__"


@pytest.mark.parametrize("mode", ["__manual__", "__auto__"])
def test_partial_creation_from_unlinked_capture_is_undone(mic, mode):
    mic.settings["general"]["micro_input_source"] = mode
    mic.graph.pop()
    mic.graph.extend([_port(102, 1, "out", "FR"), _port(201, 2, "in", "FR")])
    mic.deny.add((102, 201, False))
    with pytest.raises(dc.RemoteError):
        dc.cycle_device("micro", [DESK, MIC])
    assert _pairs(mic.graph) == set()


def test_recycled_port_after_deletion_is_not_reconnected(mic, monkeypatch):
    link = dc.pw._pw_link

    def replace(out, inp, delete=False):
        result = link(out, inp, delete)
        if delete and out == 100:
            # The intended source lost its output port during the handoff.
            port = next(o for o in mic.graph if o.get("id") == 101)
            mic.graph.append(_node(500, "unrelated"))
            port["info"]["props"]["node.id"] = 500
        return result

    monkeypatch.setattr(dc.pw, "_pw_link", replace)
    with pytest.raises(dc.RemoteError):
        dc.cycle_device("micro", [MIC, DESK])
    assert (101, 200, False) not in mic.commands


def test_failed_change_does_not_replace_newer_setting(mic, monkeypatch):
    def fail(source, capture):
        assert source == DESK and capture == _CAPTURE
        mic.settings["general"]["micro_input_source"] = "__manual__"
        return False

    monkeypatch.setattr(dc.pw, "ensure_capture_link", fail)
    with pytest.raises(dc.RemoteError):
        dc.cycle_device("micro", [MIC, DESK])
    assert mic.settings["general"]["micro_input_source"] == "__manual__"
    assert len(mic.calls) == 1


def test_previously_silent_input_stays_silent(mic):
    mic.settings["general"]["micro_input_source"] = MIC
    mic.graph.pop()
    mic.deny.add((101, 200, False))
    with pytest.raises(dc.RemoteError):
        dc.cycle_device("micro", [MIC, DESK])
    assert _pairs(mic.graph) == set()


def test_unplug_while_switching(mic, monkeypatch):
    mic.settings["general"]["micro_input_source"] = MIC
    mic.graph.extend([_port(102, 1, "out", "FR"), _port(201, 2, "in", "FR")])
    mic.deny.add((102, 201, False))
    link = dc.pw._pw_link

    def drop_old(out, inp, delete=False):
        result = link(out, inp, delete)
        if out == 101 and not delete:
            mic.graph[:] = [node for node in mic.graph if node.get("id") not in (0, 100)]
        return result

    monkeypatch.setattr(dc.pw, "_pw_link", drop_old)
    with pytest.raises(dc.RemoteError):
        dc.cycle_device("micro", [MIC, DESK])
    assert mic.settings["general"]["micro_input_source"] == MIC
    assert _pairs(mic.graph) == set()


def test_watchdog_must_not_mix_on_noop_delete(mic):
    mic.ignore.add((100, 200, True))
    success = dc.pw.ensure_capture_link(DESK, _CAPTURE, data=mic.graph)
    assert (success, _pairs(mic.graph)) == (False, {(100, 200)})
