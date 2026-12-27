# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""Reports said "PipeWire: pipewire" instead of a version (#490)."""
from types import SimpleNamespace
from unittest.mock import patch

from arctis_sound_manager import bug_reporter as br

_OUT = "pipewire\nCompiled with libpipewire 1.6.11\nLinked with libpipewire 1.6.12\n"


def test_version_is_parsed():
    assert br._parse_pipewire_version(_OUT) == "1.6.12"
    assert br._parse_pipewire_version("") == "unknown"


def test_a_container_reports_the_host_too():
    def run(argv, **kw):
        out = _OUT if argv[0] == "host-exec" else _OUT.replace("1.6.12", "1.6.9")
        return SimpleNamespace(returncode=0, stdout=out)

    with patch.object(br.subprocess, "run", run), \
         patch("arctis_sound_manager.container.host_exec", lambda: ["host-exec"]):
        assert br._pipewire_version() == "1.6.12 (host), 1.6.9 (container)"
