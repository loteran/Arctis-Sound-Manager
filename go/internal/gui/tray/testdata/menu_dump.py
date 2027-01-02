"""Dump the Python tray's context menu (QSystrayApp.menu_setup) as JSON, for
the Go parity test.

    HOME=<fixture> XDG_CONFIG_HOME=<fixture>/.config QT_QPA_PLATFORM=offscreen \
        PYTHONPATH=src python3 menu_dump.py <manager_available 0|1> <status json>

The fixture HOME holds the files the menu reads (profiles, EQ mode and
presets, channel outputs, general settings). PulseAudio is replaced by the
sinks in $HOME/sinks.json, the service manager by argv[1]; nothing on the
live session is touched.
"""
import json
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

home = os.environ["HOME"]
with open(os.path.join(home, "sinks.json")) as f:
    _SINKS = json.load(f)


class _Sink:
    def __init__(self, d):
        self.name = d["name"]
        self.proplist = d.get("proplist", {})


class _Pulse:
    def __init__(self, *_a, **_k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False

    def sink_list(self):
        return [_Sink(d) for d in _SINKS]


import pulsectl  # noqa: E402

pulsectl.Pulse = _Pulse  # menu_setup imports it inside the function

from PySide6.QtWidgets import QApplication, QMenu  # noqa: E402

app = QApplication([])

from arctis_sound_manager import service_control as sc  # noqa: E402

sc.manager_available = lambda: sys.argv[1] == "1"

from arctis_sound_manager.gui.systray_app import QSystrayApp  # noqa: E402


class _Fake:
    """Stands in for the QSystrayApp instance: what menu_setup reads, and
    no-op slots for everything it connects."""

    def __init__(self, status):
        import logging
        self.menu = QMenu()
        self.logger = logging.getLogger("SystrayApp")
        self.last_device_status = status
        self._game_preset_watcher = None

    def __getattr__(self, name):
        return lambda *a, **k: None


def dump(menu):
    out = []
    for a in menu.actions():
        if a.isSeparator():
            out.append({"sep": True})
            continue
        e = {"label": a.text(), "enabled": a.isEnabled()}
        if a.isCheckable():
            e["checked"] = a.isChecked()
        if a.menu() is not None:
            e["children"] = dump(a.menu())
        out.append(e)
    return out


fake = _Fake(json.loads(sys.argv[2]))
QSystrayApp.menu_setup(fake)
print(json.dumps(dump(fake.menu), ensure_ascii=False, indent=1))
