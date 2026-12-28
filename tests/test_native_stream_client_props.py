# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""PipeWire's ALSA plugin names the program on the client only (PR #485)."""
import pytest

from arctis_sound_manager.pw_utils import get_native_streams
from arctis_sound_manager.scripts import video_router


def _dump(binary, stream_extra=None):
    app = f"PipeWire ALSA [{binary}]"
    return [
        {"id": 8, "type": "PipeWire:Interface:Node", "info": {"props": {
            "media.class": "Stream/Output/Audio", "application.name": app,
            "client.id": 7, "node.name": f"alsa_playback.{binary}", **(stream_extra or {})}}},
        {"id": 7, "type": "PipeWire:Interface:Client", "info": {"props": {
            "application.name": app, "application.process.binary": binary,
            "application.process.id": 4321, "pipewire.sec.pid": 4321}}},
    ]


@pytest.mark.parametrize("binary,steam,expected", [
    ("wine64-preloader", False, "Arctis_Game"),
    ("tf_linux64", True, "Arctis_Game"),
    ("aplay", False, None),
])
def test_alsa_clients_are_recognised(monkeypatch, binary, steam, expected):
    monkeypatch.setattr(video_router, "_pid_launched_by_steam", lambda pid: steam)
    stream, = get_native_streams(_dump(binary))
    assert stream["pid"] == "4321"
    assert video_router._auto_route(stream["app_name"], stream["props"]) == expected


def test_the_streams_own_properties_win_and_the_dump_is_untouched():
    data = _dump("wine", {"application.process.binary": "mygame"})
    before = dict(data[0]["info"]["props"])
    stream, = get_native_streams(data)
    assert stream["props"]["application.process.binary"] == "mygame"
    assert data[0]["info"]["props"] == before
