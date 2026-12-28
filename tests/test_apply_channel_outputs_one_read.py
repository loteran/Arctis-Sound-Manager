# SPDX-License-Identifier: GPL-3.0-or-later
"""Switching a channel's device reads the graph once, not about twenty times."""
import asyncio
from unittest.mock import MagicMock

from arctis_sound_manager import dbus_service, pw_utils, sonar_to_pipewire


def test_one_graph_read_is_shared_by_every_step(monkeypatch):
    graph, seen = [{"id": 1}], []
    dump = MagicMock(return_value=graph)
    monkeypatch.setattr(pw_utils, "pw_dump_or_none", dump)
    for name in ("ensure_spatial_eq_links", "ensure_physical_output_links"):
        monkeypatch.setattr(sonar_to_pipewire, name, lambda data=None: seen.append(data))
    service = MagicMock()
    service.core_engine.retarget_simple_loopbacks.side_effect = lambda data: seen.append(data) or []

    cls = next(c for c in vars(dbus_service).values()
               if isinstance(c, type) and "apply_channel_outputs" in vars(c))
    handler = vars(cls)["apply_channel_outputs"].__dict__["__DBUS_METHOD"].fn
    assert asyncio.run(handler(service)) is True

    assert dump.call_count == 1
    assert len(seen) == 3 and all(data is graph for data in seen)
