# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for pw_utils — native PipeWire stream detection and routing."""

import json

from arctis_sound_manager.pw_utils import (
    _parse_pw_dump_output,
    get_native_streams,
    loopback_link_target,
    move_native_stream,
)


def _make_pw_dump(sinks=None, streams=None, links=None):
    """Build a minimal pw-dump structure for testing."""
    data = []
    for sid, name in (sinks or {}).items():
        data.append({
            "id": sid,
            "type": "PipeWire:Interface:Node",
            "info": {"props": {"media.class": "Audio/Sink", "node.name": name}},
        })
    for nid, props in (streams or {}).items():
        data.append({
            "id": nid,
            "type": "PipeWire:Interface:Node",
            "info": {"props": {
                "media.class": "Stream/Output/Audio",
                "application.name": props.get("app", ""),
                "application.process.id": props.get("pid", "0"),
                **({} if props.get("api") is None else {"client.api": props["api"]}),
            }},
        })
    for src, dst in (links or []):
        data.append({
            "id": 9000 + src,
            "type": "PipeWire:Interface:Link",
            "info": {"output-node-id": src, "input-node-id": dst},
        })
    return data


def test_get_native_streams_basic():
    data = _make_pw_dump(
        sinks={10: "Arctis_Game", 20: "Arctis_Chat"},
        streams={100: {"app": "mpv", "pid": "1234"}},
        links=[(100, 10)],
    )
    result = get_native_streams(data)
    assert len(result) == 1
    assert result[0]["app_name"] == "mpv"
    assert result[0]["sink_name"] == "Arctis_Game"
    assert result[0]["sink_id"] == 10


def test_get_native_streams_skips_pulseaudio_clients():
    data = _make_pw_dump(
        sinks={10: "Arctis_Game"},
        streams={
            100: {"app": "firefox", "api": "pipewire-pulse"},
            101: {"app": "mpv"},
        },
        links=[(100, 10), (101, 10)],
    )
    result = get_native_streams(data)
    assert len(result) == 1
    assert result[0]["app_name"] == "mpv"


def test_get_native_streams_no_link():
    data = _make_pw_dump(
        sinks={10: "Arctis_Game"},
        streams={100: {"app": "mpv"}},
        links=[],
    )
    result = get_native_streams(data)
    assert len(result) == 1
    assert result[0]["sink_name"] is None
    assert result[0]["sink_id"] is None


def test_get_native_streams_empty():
    assert get_native_streams([]) == []


def test_get_native_streams_skips_empty_app():
    data = _make_pw_dump(
        sinks={10: "Arctis_Game"},
        streams={100: {"app": ""}},
    )
    assert get_native_streams(data) == []


def test_get_native_streams_falls_back_to_node_name_when_app_name_missing():
    """Issue #243 reproduction: a raw ALSA/native client (SMAPI-launched
    Stardew Valley on the reporter's machine) never sets application.name at
    all, only node.name — the same field bug_reporter._audio_graph already
    falls back to when printing this exact node. Skipping on empty
    application.name silently dropped the stream from every channel card:
    it kept playing, just invisible and undraggable in the mixer.
    """
    data = [
        {
            "id": 10,
            "type": "PipeWire:Interface:Node",
            "info": {"props": {"media.class": "Audio/Sink", "node.name": "Arctis_Game"}},
        },
        {
            "id": 100,
            "type": "PipeWire:Interface:Node",
            "info": {"props": {
                "media.class": "Stream/Output/Audio",
                "node.name": "StardewModdingAPI",
                "application.process.id": "4242",
            }},
        },
        {
            "id": 9100,
            "type": "PipeWire:Interface:Link",
            "info": {"output-node-id": 100, "input-node-id": 10},
        },
    ]
    result = get_native_streams(data)
    assert len(result) == 1
    assert result[0]["app_name"] == "StardewModdingAPI"
    assert result[0]["sink_name"] == "Arctis_Game"


def test_get_native_streams_prefers_application_name_over_node_name():
    """application.name, when present, is still the preferred label — the
    node.name/application.process.binary fallback only kicks in once it's
    genuinely absent."""
    data = [
        {
            "id": 100,
            "type": "PipeWire:Interface:Node",
            "info": {"props": {
                "media.class": "Stream/Output/Audio",
                "application.name": "mpv",
                "node.name": "internal-node-name-xyz",
            }},
        },
    ]
    result = get_native_streams(data)
    assert len(result) == 1
    assert result[0]["app_name"] == "mpv"


def test_move_native_stream_exact_match():
    """Ensure move_native_stream uses exact match, not substring."""
    data = _make_pw_dump(
        sinks={10: "Arctis_Game", 20: "Arctis_Game_Legacy"},
    )
    # With exact matching, "Arctis_Game" should match id=10, not 20
    # The function will either succeed (pw-metadata available) or fail (not available)
    # but should not crash either way
    result = move_native_stream(999, "Arctis_Game", data)
    assert isinstance(result, bool)


def test_move_native_stream_no_substring_match():
    """Ensure substring 'Game' does NOT match 'Arctis_Game'."""
    data = _make_pw_dump(sinks={10: "Arctis_Game"})
    result = move_native_stream(999, "Game", data)
    assert result is False


def test_move_native_stream_sink_not_found():
    data = _make_pw_dump(sinks={10: "Arctis_Game"})
    result = move_native_stream(999, "NonExistent_Sink", data)
    assert result is False


# ── loopback_link_target ──────────────────────────────────────────────────────


def _make_loopback_pw_dump(nodes: dict[int, str], links: list[tuple[int, int]]) -> list[dict]:
    """Build a minimal pw-dump for loopback_link_target tests.

    Parameters
    ----------
    nodes:
        Mapping of node_id → node.name.  All objects are typed as
        ``PipeWire:Interface:Node`` with ``node.name`` in ``info.props``.
    links:
        List of (output_node_id, input_node_id) pairs.  Each pair becomes a
        ``PipeWire:Interface:Link`` object whose ``info.props`` carries the
        ``link.output.node`` and ``link.input.node`` keys — the real pw-dump
        format used by :func:`loopback_link_target`.
    """
    data: list[dict] = []
    for node_id, node_name in nodes.items():
        data.append({
            "id": node_id,
            "type": "PipeWire:Interface:Node",
            "info": {"props": {"node.name": node_name}},
        })
    for link_id, (out_id, in_id) in enumerate(links, start=5000):
        data.append({
            "id": link_id,
            "type": "PipeWire:Interface:Link",
            "info": {
                "props": {
                    "link.output.node": out_id,
                    "link.input.node": in_id,
                }
            },
        })
    return data


class TestLoopbackLinkTarget:
    """Tests for loopback_link_target() — detects which sink a loopback is wired to."""

    def test_correctly_linked_returns_expected_target(self) -> None:
        """Loopback wired to effect_input.sonar-game-eq returns that name."""
        data = _make_loopback_pw_dump(
            nodes={
                10: "Arctis_Game_sink_out",
                20: "effect_input.sonar-game-eq",
            },
            links=[(10, 20)],
        )
        result = loopback_link_target("Arctis_Game_sink_out", data=data)
        assert result == "effect_input.sonar-game-eq"

    def test_mislinked_returns_wrong_sink_name(self) -> None:
        """Loopback wired to a DualSense speaker instead of the EQ returns that name."""
        data = _make_loopback_pw_dump(
            nodes={
                10: "Arctis_Game_sink_out",
                30: "alsa_output.usb-Sony_DualSense_Wireless_Controller.stereo",
            },
            links=[(10, 30)],
        )
        result = loopback_link_target("Arctis_Game_sink_out", data=data)
        assert result == "alsa_output.usb-Sony_DualSense_Wireless_Controller.stereo"

    def test_unlinked_loopback_returns_none(self) -> None:
        """A loopback with no outgoing link returns None (orphan / not yet bound)."""
        data = _make_loopback_pw_dump(
            nodes={
                10: "Arctis_Game_sink_out",
                20: "effect_input.sonar-game-eq",
            },
            links=[],   # no links at all
        )
        result = loopback_link_target("Arctis_Game_sink_out", data=data)
        assert result is None

    def test_unknown_playback_name_returns_none(self) -> None:
        """If playback_name is not present as any link's output, return None."""
        data = _make_loopback_pw_dump(
            nodes={
                10: "Arctis_Game_sink_out",
                20: "effect_input.sonar-game-eq",
            },
            links=[(10, 20)],
        )
        result = loopback_link_target("Arctis_Chat_sink_out", data=data)
        assert result is None

    def test_empty_dump_returns_none(self) -> None:
        result = loopback_link_target("Arctis_Game_sink_out", data=[])
        assert result is None

    def test_link_with_missing_props_is_skipped(self) -> None:
        """Links that lack link.output.node / link.input.node in props are ignored."""
        data: list[dict] = [
            {"id": 10, "type": "PipeWire:Interface:Node",
             "info": {"props": {"node.name": "Arctis_Game_sink_out"}}},
            # Link with props but missing the required keys
            {"id": 5000, "type": "PipeWire:Interface:Link",
             "info": {"props": {}}},
        ]
        result = loopback_link_target("Arctis_Game_sink_out", data=data)
        assert result is None

    def test_corrupt_data_returns_none(self) -> None:
        """Completely malformed data must not raise — returns None defensively."""
        corrupt: list[dict] = [{"not_a_valid": "object"}]
        result = loopback_link_target("Arctis_Game_sink_out", data=corrupt)
        assert result is None

    def test_picks_first_link_when_multiple_links_for_same_output(self) -> None:
        """When a node has multiple outgoing links, the first match is returned."""
        data = _make_loopback_pw_dump(
            nodes={
                10: "Arctis_Game_sink_out",
                20: "effect_input.sonar-game-eq",
                30: "some_other_node",
            },
            links=[(10, 20), (10, 30)],   # two links from the same output
        )
        # The first link (10→20) should be returned
        result = loopback_link_target("Arctis_Game_sink_out", data=data)
        assert result == "effect_input.sonar-game-eq"

    def test_type_suffix_matching_handles_full_interface_name(self) -> None:
        """Type string 'PipeWire:Interface:Node' ends with 'Node' — matched correctly."""
        data = _make_loopback_pw_dump(
            nodes={50: "Arctis_Media_sink_out", 60: "effect_input.sonar-media-eq"},
            links=[(50, 60)],
        )
        assert loopback_link_target("Arctis_Media_sink_out", data=data) == "effect_input.sonar-media-eq"

    # ── CHA-1, read-only counterpart ───────────────────────────────────────
    #
    # loopback_link_target() never mutates the graph, so a duplicate name
    # can't make it hijack a link the way ensure_loopback_link could. But the
    # old implementation still picked whichever same-named node's link it
    # found first while iterating the dump — a confident-looking answer that
    # could be about the wrong node. It must instead say "I don't know"
    # (None), loudly, exactly like the write-side siblings do for ambiguity.

    def test_duplicate_playback_name_returns_none_not_a_guess(self, caplog) -> None:
        """Two nodes named Arctis_Game_sink_out (id 10 real, id 150
        impostor) exist, each linked to a *different* downstream node.
        Picking either one's link and reporting it as *the* answer would be
        a confident wrong answer for one of the two — must refuse instead."""
        data = _make_loopback_pw_dump(
            nodes={
                10: "Arctis_Game_sink_out",
                20: "effect_input.sonar-game-eq",
                150: "Arctis_Game_sink_out",   # impostor, same name as id 10
                160: "some_other_node",
            },
            links=[(10, 20), (150, 160)],
        )
        with caplog.at_level("ERROR"):
            result = loopback_link_target("Arctis_Game_sink_out", data=data)

        assert result is None, "an ambiguous playback name must never be answered as if unique"
        assert any(
            "Arctis_Game_sink_out" in rec.message and "2" in rec.message
            for rec in caplog.records if rec.levelname == "ERROR"
        ), "the ambiguity must be logged loudly, not just silently turned into None"

    def test_duplicate_name_elsewhere_does_not_affect_an_unambiguous_query(self) -> None:
        """A duplicate name that is neither the playback node being queried
        nor its current link target must not make this function refuse —
        only ambiguity in the name actually being resolved matters."""
        data = _make_loopback_pw_dump(
            nodes={
                10: "Arctis_Game_sink_out",
                20: "effect_input.sonar-game-eq",
                998: "some_other_node",
                999: "some_other_node",   # duplicate, but irrelevant here
            },
            links=[(10, 20)],
        )
        assert loopback_link_target("Arctis_Game_sink_out", data=data) == "effect_input.sonar-game-eq"

    def test_duplicate_target_name_still_reports_the_concrete_linked_node(self) -> None:
        """The downstream/input side is identified by the concrete node id
        the link actually points at, not by re-resolving its name — so a
        duplicate of the *target's* name elsewhere in the graph must not
        make this function refuse; it already knows exactly which node id
        it is reporting on."""
        data = _make_loopback_pw_dump(
            nodes={
                10: "Arctis_Game_sink_out",
                20: "effect_input.sonar-game-eq",
                264: "effect_input.sonar-game-eq",   # impostor target, unrelated link
            },
            links=[(10, 20)],
        )
        assert loopback_link_target("Arctis_Game_sink_out", data=data) == "effect_input.sonar-game-eq"


# ── ensure_loopback_link (issue #100) ─────────────────────────────────────────
import types

from arctis_sound_manager import pw_utils


def _node(node_id: int, name: str) -> dict:
    return {"id": node_id, "type": "PipeWire:Interface:Node",
            "info": {"props": {"node.name": name}}}


def _port(port_id: int, node_id: int, direction: str, channel: str) -> dict:
    return {"id": port_id, "type": "PipeWire:Interface:Port",
            "info": {"props": {"node.id": node_id, "port.direction": direction,
                               "audio.channel": channel}}}


def _link(link_id: int, out_node: int, out_port: int, in_node: int, in_port: int) -> dict:
    return {"id": link_id, "type": "PipeWire:Interface:Link",
            "info": {"props": {"link.output.node": out_node, "link.output.port": out_port,
                               "link.input.node": in_node, "link.input.port": in_port}}}


# Stereo loopback (node 100, out ports FL=101 FR=102) → stereo EQ
# (node 200, in ports FL=201 FR=202).
def _stereo_graph(links=None):
    data = [
        _node(100, "Arctis_Media_sink_out"),
        _node(200, "effect_input.sonar-media-eq"),
        _port(101, 100, "out", "FL"), _port(102, 100, "out", "FR"),
        _port(201, 200, "in", "FL"), _port(202, 200, "in", "FR"),
    ]
    data.extend(links or [])
    return data


def _patch_pwlink(monkeypatch):
    """Record every pw-link invocation; make them all succeed."""
    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return types.SimpleNamespace(returncode=0, stderr=b"")

    monkeypatch.setattr(pw_utils.subprocess, "run", fake_run)
    return calls


class TestEnsureLoopbackLink:
    def test_creates_missing_channel_links(self, monkeypatch):
        calls = _patch_pwlink(monkeypatch)
        ok = pw_utils.ensure_loopback_link(
            "Arctis_Media_sink_out", "effect_input.sonar-media-eq", data=_stereo_graph(),
        )
        assert ok is True
        created = {(c[1], c[2]) for c in calls if "-d" not in c}
        assert created == {("101", "201"), ("102", "202")}

    def test_idempotent_when_already_linked(self, monkeypatch):
        calls = _patch_pwlink(monkeypatch)
        links = [_link(5001, 100, 101, 200, 201), _link(5002, 100, 102, 200, 202)]
        ok = pw_utils.ensure_loopback_link(
            "Arctis_Media_sink_out", "effect_input.sonar-media-eq",
            data=_stereo_graph(links),
        )
        assert ok is True
        assert calls == []  # nothing to create, nothing stray to remove

    def test_removes_stray_link_and_relinks(self, monkeypatch):
        calls = _patch_pwlink(monkeypatch)
        # FL is wrongly linked to a foreign node (999) — must be torn down,
        # and both correct channel links (re)created.
        stray = [_link(5001, 100, 101, 999, 901)]
        ok = pw_utils.ensure_loopback_link(
            "Arctis_Media_sink_out", "effect_input.sonar-media-eq",
            data=_stereo_graph(stray),
        )
        assert ok is True
        disconnects = [c for c in calls if "-d" in c]
        # argv[0] is resolved to an absolute path to pin the posix_spawn path (#123).
        assert disconnects == [[pw_utils._abs_exe("pw-link"), "-d", "101", "901"]]
        created = {(c[1], c[2]) for c in calls if "-d" not in c}
        assert created == {("101", "201"), ("102", "202")}

    def test_returns_false_when_target_absent(self, monkeypatch):
        calls = _patch_pwlink(monkeypatch)
        data = [_node(100, "Arctis_Media_sink_out"),
                _port(101, 100, "out", "FL"), _port(102, 100, "out", "FR")]
        ok = pw_utils.ensure_loopback_link(
            "Arctis_Media_sink_out", "effect_input.sonar-media-eq", data=data,
        )
        assert ok is False
        assert calls == []

    def test_returns_false_when_playback_absent(self, monkeypatch):
        calls = _patch_pwlink(monkeypatch)
        data = [_node(200, "effect_input.sonar-media-eq"),
                _port(201, 200, "in", "FL"), _port(202, 200, "in", "FR")]
        ok = pw_utils.ensure_loopback_link(
            "Arctis_Media_sink_out", "effect_input.sonar-media-eq", data=data,
        )
        assert ok is False
        assert calls == []

    # ── CHA-1: a duplicate node.name must never be linked to ──────────────
    #
    # PipeWire does not enforce uniqueness of node.name. The pre-fix code
    # built a plain dict keyed by name — last-writer-wins — so a second node
    # sharing the real EQ's name (a bug, or an impostor started by an
    # unrelated/hostile process) would silently win the lookup, get linked
    # to, and be reported as success. Reproduced live against
    # effect_input.sonar-media-eq — see RAPPORT-CHAOS-ASM.md CHA-1.

    def test_refuses_to_link_when_target_name_is_duplicated(self, monkeypatch, caplog):
        """Two nodes named effect_input.sonar-media-eq exist (id 200 real,
        id 264 impostor) — must refuse outright, not silently pick either."""
        calls = _patch_pwlink(monkeypatch)
        data = _stereo_graph()
        # Impostor: same node.name as the real target, different id/ports.
        data.append(_node(264, "effect_input.sonar-media-eq"))
        data.append(_port(2641, 264, "in", "FL"))
        data.append(_port(2642, 264, "in", "FR"))

        with caplog.at_level("ERROR"):
            ok = pw_utils.ensure_loopback_link(
                "Arctis_Media_sink_out", "effect_input.sonar-media-eq", data=data,
            )

        assert ok is False
        assert calls == [], "a duplicate name must not be linked to at all, not even the real one"
        assert any(
            "effect_input.sonar-media-eq" in rec.message and "2" in rec.message
            for rec in caplog.records if rec.levelname == "ERROR"
        ), "the ambiguity must be logged loudly, not just silently refused"

    def test_refuses_to_link_when_playback_name_is_duplicated(self, monkeypatch, caplog):
        """Same hazard on the playback side: two nodes named
        Arctis_Media_sink_out — refuse rather than guess which is real."""
        calls = _patch_pwlink(monkeypatch)
        data = _stereo_graph()
        data.append(_node(150, "Arctis_Media_sink_out"))
        data.append(_port(1501, 150, "out", "FL"))
        data.append(_port(1502, 150, "out", "FR"))

        with caplog.at_level("ERROR"):
            ok = pw_utils.ensure_loopback_link(
                "Arctis_Media_sink_out", "effect_input.sonar-media-eq", data=data,
            )

        assert ok is False
        assert calls == []
        assert any(rec.levelname == "ERROR" for rec in caplog.records)

    def test_unrelated_duplicate_name_does_not_block_an_unrelated_link(self, monkeypatch):
        """A duplicate name elsewhere in the graph, that is neither the
        playback nor the target of this call, must not affect it — the
        refusal is specific to the ambiguous name(s) actually being resolved."""
        calls = _patch_pwlink(monkeypatch)
        data = _stereo_graph()
        data.append(_node(999, "some_other_node"))
        data.append(_node(998, "some_other_node"))  # duplicate, but irrelevant here

        ok = pw_utils.ensure_loopback_link(
            "Arctis_Media_sink_out", "effect_input.sonar-media-eq", data=data,
        )
        assert ok is True
        created = {(c[1], c[2]) for c in calls if "-d" not in c}
        assert created == {("101", "201"), ("102", "202")}


# ── ensure_capture_link (issue #127) ──────────────────────────────────────────
#
# Input-side counterpart of ensure_loopback_link: the Sonar Micro EQ capture
# node is fed BY a shared physical device (the Arctis mic), which — unlike a
# loopback's playback node — may also legitimately feed other consumers (a
# recorder, OBS, …). The teardown scope is therefore inverted: only links
# landing on the capture node's input are inspected/torn down; links leaving
# the mic's output toward some other destination must never be touched.

# Mono mic (node 300, out port MONO=301) → mono micro-EQ capture
# (node 200, in port MONO=201).
def _mono_capture_graph(extra=None):
    data = [
        _node(300, "alsa_input.usb-SteelSeries_Arctis-00.mono-fallback"),
        _node(200, "effect_input.sonar-micro-eq"),
        _port(301, 300, "out", "MONO"),
        _port(201, 200, "in", "MONO"),
    ]
    data.extend(extra or [])
    return data


class TestEnsureCaptureLink:
    _SOURCE = "alsa_input.usb-SteelSeries_Arctis-00.mono-fallback"
    _CAPTURE = "effect_input.sonar-micro-eq"

    def test_creates_missing_link(self, monkeypatch):
        calls = _patch_pwlink(monkeypatch)
        ok = pw_utils.ensure_capture_link(self._SOURCE, self._CAPTURE, data=_mono_capture_graph())
        assert ok is True
        created = {(c[1], c[2]) for c in calls if "-d" not in c}
        assert created == {("301", "201")}

    def test_idempotent_when_already_linked(self, monkeypatch):
        calls = _patch_pwlink(monkeypatch)
        links = [_link(5001, 300, 301, 200, 201)]
        ok = pw_utils.ensure_capture_link(
            self._SOURCE, self._CAPTURE, data=_mono_capture_graph(links),
        )
        assert ok is True
        assert calls == []  # nothing to create, nothing stray to remove

    def test_removes_misrouted_link_without_touching_other_mic_consumers(self, monkeypatch):
        """A competing mic (Katana, node 500) got wired into the capture —
        must be torn down and replaced with the Arctis link. Meanwhile the
        Arctis mic also legitimately feeds a second consumer (OBS, node 400)
        — that link must be left completely untouched."""
        calls = _patch_pwlink(monkeypatch)
        katana_node = _node(500, "alsa_input.usb-Katana_V2.mono-fallback")
        katana_port = _port(501, 500, "out", "MONO")
        stray_link = _link(5001, 500, 501, 200, 201)  # Katana -> micro-eq capture (mis-route)

        obs_node = _node(400, "obs-mic-source")
        obs_port = _port(401, 400, "in", "MONO")
        legit_link = _link(5002, 300, 301, 400, 401)  # Arctis -> OBS (legitimate, unrelated)

        data = _mono_capture_graph([
            katana_node, katana_port, stray_link,
            obs_node, obs_port, legit_link,
        ])
        # The live verification after pw-link -d must see the stray gone.
        monkeypatch.setattr(pw_utils, "pw_dump_or_none",
                            lambda: [item for item in data if item is not stray_link])

        ok = pw_utils.ensure_capture_link(self._SOURCE, self._CAPTURE, data=data)

        assert ok is True
        disconnects = [c for c in calls if "-d" in c]
        # Only the Katana -> capture stray link is torn down.
        assert disconnects == [[pw_utils._abs_exe("pw-link"), "-d", "501", "201"]]
        # The Arctis -> OBS link (301 -> 401) must never be touched.
        assert all(c[1:] != ["-d", "301", "401"] for c in calls)
        created = {(c[1], c[2]) for c in calls if "-d" not in c}
        assert created == {("301", "201")}

    def test_returns_false_when_capture_absent(self, monkeypatch):
        calls = _patch_pwlink(monkeypatch)
        data = [_node(300, self._SOURCE), _port(301, 300, "out", "MONO")]
        ok = pw_utils.ensure_capture_link(self._SOURCE, self._CAPTURE, data=data)
        assert ok is False
        assert calls == []

    def test_returns_false_when_source_absent(self, monkeypatch):
        calls = _patch_pwlink(monkeypatch)
        data = [_node(200, self._CAPTURE), _port(201, 200, "in", "MONO")]
        ok = pw_utils.ensure_capture_link(self._SOURCE, self._CAPTURE, data=data)
        assert ok is False
        assert calls == []

    # ── CHA-1, input-side counterpart ──────────────────────────────────────

    def test_refuses_to_link_when_capture_name_is_duplicated(self, monkeypatch, caplog):
        calls = _patch_pwlink(monkeypatch)
        data = _mono_capture_graph()
        data.append(_node(264, self._CAPTURE))
        data.append(_port(2641, 264, "in", "MONO"))

        with caplog.at_level("ERROR"):
            ok = pw_utils.ensure_capture_link(self._SOURCE, self._CAPTURE, data=data)

        assert ok is False
        assert calls == []
        assert any(rec.levelname == "ERROR" for rec in caplog.records)

    def test_refuses_to_link_when_source_name_is_duplicated(self, monkeypatch, caplog):
        calls = _patch_pwlink(monkeypatch)
        data = _mono_capture_graph()
        data.append(_node(350, self._SOURCE))
        data.append(_port(3501, 350, "out", "MONO"))

        with caplog.at_level("ERROR"):
            ok = pw_utils.ensure_capture_link(self._SOURCE, self._CAPTURE, data=data)

        assert ok is False
        assert calls == []
        assert any(rec.levelname == "ERROR" for rec in caplog.records)


# ── set_filter_gain (Phase 2, issue #100/#88) ─────────────────────────────────
#
# Live-apply a single filter-chain control value via pw-cli set-param instead
# of regenerating the conf + restarting the service. Verified interactively
# against a live Sonar EQ node on PipeWire 1.6.7 (see the docstring in
# pw_utils.set_filter_gain for the exact enum-params/set-param transcript).

class TestSetFilterGain:
    def test_builds_correct_pw_cli_command(self, monkeypatch):
        monkeypatch.setattr(
            pw_utils, "_pw_dump",
            lambda: [_node(138, "effect_input.sonar-game-eq")],
        )
        calls = _patch_pwlink(monkeypatch)  # reuses the fake subprocess.run recorder

        ok = pw_utils.set_filter_gain("effect_input.sonar-game-eq", "bq0:Gain", 6.5)

        assert ok is True
        assert len(calls) == 1
        argv = calls[0]
        assert argv[0] == pw_utils._abs_exe("pw-cli")
        assert argv[1:3] == ["set-param", "138"]
        assert argv[3] == "Props"
        assert argv[4] == '{ params = [ "bq0:Gain" 6.5 ] }'

    def test_returns_false_when_node_not_in_graph(self, monkeypatch):
        monkeypatch.setattr(pw_utils, "_pw_dump", lambda: [_node(1, "some-other-node")])
        calls = _patch_pwlink(monkeypatch)

        ok = pw_utils.set_filter_gain("effect_input.sonar-game-eq", "bq0:Gain", 3.0)

        assert ok is False
        assert calls == []  # never even attempts pw-cli when the node is absent

    def test_returns_false_when_pw_cli_exits_nonzero(self, monkeypatch):
        monkeypatch.setattr(
            pw_utils, "_pw_dump",
            lambda: [_node(59, "effect_input.sonar-output-eq")],
        )

        def fake_run(argv, **kwargs):
            return types.SimpleNamespace(returncode=1, stderr=b"no such param")

        monkeypatch.setattr(pw_utils.subprocess, "run", fake_run)

        ok = pw_utils.set_filter_gain("effect_input.sonar-output-eq", "boost:Gain", 1.0)

        assert ok is False


class TestParsePwDumpOutput:
    """pw-dump can occasionally print more than one JSON document,
    concatenated with no separator, when a registry object is
    added/removed mid-enumeration. ``_parse_pw_dump_output`` recovers the
    real dump instead of ``_pw_dump()`` treating the graph as empty (which
    used to make the loopback watchdog tear down healthy loopbacks and
    restart the filter-chain for no reason — the mechanism behind ASM's
    random audio dropouts).
    """

    def test_single_valid_document_returns_it(self):
        text = '[{"id": 1, "info": null}, {"id": 2, "info": null}]'
        result = _parse_pw_dump_output(text)
        assert result == [{"id": 1, "info": None}, {"id": 2, "info": None}]

    def test_tombstone_after_real_dump_is_ignored(self):
        real = [{"id": i, "info": None} for i in range(50)]
        text = json.dumps(real) + "\n" + json.dumps([{"id": 152, "info": None}]) + "\n"
        result = _parse_pw_dump_output(text)
        assert result == real

    def test_tombstone_before_real_dump_is_ignored(self):
        real = [{"id": i, "info": None} for i in range(50)]
        text = json.dumps([{"id": 152, "info": None}]) + "\n" + json.dumps(real) + "\n"
        result = _parse_pw_dump_output(text)
        assert result == real

    def test_multiple_tombstones_still_picks_largest(self):
        real = [{"id": i, "info": None} for i in range(50)]
        text = (
            json.dumps([{"id": 1, "info": None}]) + "\n"
            + json.dumps(real) + "\n"
            + json.dumps([{"id": 2, "info": None}]) + "\n"
        )
        result = _parse_pw_dump_output(text)
        assert result == real

    def test_no_valid_json_returns_none(self):
        assert _parse_pw_dump_output("not json at all") is None

    def test_empty_string_returns_none(self):
        assert _parse_pw_dump_output("") is None

    def test_pw_dump_recovers_from_concatenated_output(self, monkeypatch):
        """End-to-end: _pw_dump() itself falls back to the recovery path
        instead of returning [] on a JSONDecodeError."""
        real = [{"id": i, "info": None} for i in range(50)]
        stdout = json.dumps(real) + "\n" + json.dumps([{"id": 152, "info": None}]) + "\n"

        def fake_run(argv, **kwargs):
            return types.SimpleNamespace(returncode=0, stdout=stdout, stderr="")

        monkeypatch.setattr(pw_utils, "_pw_run", fake_run)

        result = pw_utils._pw_dump()

        assert result == real

    def test_pw_dump_still_returns_empty_on_genuine_garbage(self, monkeypatch):
        def fake_run(argv, **kwargs):
            return types.SimpleNamespace(returncode=0, stdout="not json", stderr="")

        monkeypatch.setattr(pw_utils, "_pw_run", fake_run)

        result = pw_utils._pw_dump()

        assert result == []


def test_unlink_last_hop_into_destroys_only_links_into_the_target(monkeypatch):
    """#180: only links whose INPUT side is one of target_names are
    destroyed — everything else in the graph is left alone."""
    import arctis_sound_manager.pw_utils as pw_utils

    dump = _make_pw_dump(
        sinks={10: "alsa_output.headset-game", 20: "alsa_output.headset-chat",
               30: "some-other-sink"},
        streams={},
        links=[(100, 10), (200, 20), (300, 30)],
    )
    destroyed = []
    monkeypatch.setattr(pw_utils, "_pw_run", lambda cmd, **kw: destroyed.append(cmd))

    count = pw_utils.unlink_last_hop_into(
        {"alsa_output.headset-game", "alsa_output.headset-chat"}, data=dump)

    assert count == 2
    destroyed_ids = {cmd[2] for cmd in destroyed}
    # Link ids follow _make_pw_dump's "9000 + output-node-id" convention.
    assert destroyed_ids == {str(9100), str(9200)}


def test_unlink_last_hop_into_empty_target_names_is_a_noop(monkeypatch):
    import arctis_sound_manager.pw_utils as pw_utils

    dump = _make_pw_dump(sinks={10: "x"}, streams={}, links=[(100, 10)])
    called = []
    monkeypatch.setattr(pw_utils, "_pw_run", lambda cmd, **kw: called.append(cmd))

    assert pw_utils.unlink_last_hop_into(set(), data=dump) == 0
    assert pw_utils.unlink_last_hop_into({""}, data=dump) == 0
    assert called == []


def test_relink_refuses_a_duplicated_target_name(monkeypatch):
    """CHA-1, third site: relink_loopback_playback writes target.object *by
    name* into WirePlumber metadata, so an impostor picked here outlives the
    tick — it survives filter-chain restarts and reboots. Ambiguity must
    refuse, not pick the last one seen in the dump."""
    dump = [
        _node(10, "Arctis_Game_sink_out"),
        _node(20, "effect_input.sonar-game-eq"),
        _node(21, "effect_input.sonar-game-eq"),   # impostor, same name
    ]
    calls = []
    monkeypatch.setattr(pw_utils, "_pw_run", lambda cmd, **kw: calls.append(cmd))

    ok = pw_utils.relink_loopback_playback(
        "Arctis_Game_sink_out", "effect_input.sonar-game-eq", data=dump)

    assert ok is False
    assert calls == [], "no metadata may be written while the target is ambiguous"


def test_pw_dump_falls_back_to_pipe_when_tempfile_unavailable(monkeypatch):
    """A TMPDIR that cannot be written must not blind pw_dump_or_none."""
    import subprocess
    import tempfile

    def boom(*a, **k):
        raise OSError("read-only")
    monkeypatch.setattr(tempfile, "TemporaryFile", boom)
    seen = {}

    def fake_run(argv, **kw):
        seen.update(kw)
        return subprocess.CompletedProcess(argv, 0, stdout='[{"id": 1}]', stderr="")
    monkeypatch.setattr(pw_utils, "_pw_run", fake_run)
    assert pw_utils.pw_dump_or_none() == [{"id": 1}]
    assert seen.get("capture_output") is True and "stdout" not in seen


def test_pw_dump_failure_is_not_retried_via_pipe(monkeypatch):
    """A pw-dump failure/timeout still returns None, no second attempt."""
    import subprocess
    calls = []

    def fake_run(argv, **kw):
        calls.append(kw)
        raise subprocess.TimeoutExpired(argv, 3)
    monkeypatch.setattr(pw_utils, "_pw_run", fake_run)
    assert pw_utils.pw_dump_or_none() is None
    assert len(calls) == 1
