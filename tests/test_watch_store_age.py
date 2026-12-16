# SPDX-License-Identifier: GPL-3.0-or-later
"""Findings older than a day are no longer shown (they stay in the file)."""
from arctis_sound_manager.watch import store


def test_old_findings_are_hidden_but_kept(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    now = 1_000_000.0
    store.append("daemon", {"type": "finding", "t": now - 2 * 86400, "rule": "S1",
                            "kind": "spawn", "key": "old"})
    store.append("daemon", {"type": "finding", "t": now - 3600, "rule": "S1",
                            "kind": "spawn", "key": "new"})
    keys = [f["key"] for f in store.summary(now=now)["roles"]["daemon"]["findings"]]
    assert keys == ["new"]
    assert len(store.read("daemon")) == 2
