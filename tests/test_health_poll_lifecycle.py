"""The GetHealth poll thread must only run while its page is shown."""
import os
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
import shiboken6
from PySide6.QtWidgets import QApplication, QWidget

from arctis_sound_manager.gui import dbus_wrapper as dw
from arctis_sound_manager.gui import health_strip as hs


def _health_threads() -> int:
    return sum(1 for t in threading.enumerate()
               if t.name == 'asm-health-poll' and t.is_alive())


def _wait_zero(timeout=2.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if _health_threads() == 0:
            return True
        time.sleep(0.02)
    return _health_threads() == 0


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(dw, 'call_status_method', lambda *a, **k: None)
    app = QApplication.instance() or QApplication([])
    assert _wait_zero()
    yield app
    assert _wait_zero()


def test_unshown_strip_starts_no_thread(app):
    page = QWidget()
    strip = hs.HealthStrip(page)
    assert _health_threads() == 0
    shiboken6.delete(page)
    app.processEvents()
    assert _health_threads() == 0
    assert shiboken6.isValid(strip) is False


def test_show_starts_hide_stops(app):
    page = QWidget()
    hs.HealthStrip(page)
    page.show()
    app.processEvents()
    time.sleep(0.2)
    assert _health_threads() == 1
    page.hide()
    app.processEvents()
    assert _wait_zero(1.0)
    page.show()
    app.processEvents()
    time.sleep(0.2)
    assert _health_threads() == 1
    shiboken6.delete(page)
    app.processEvents()
    assert _wait_zero(1.0)


def test_no_emit_after_stop(app, monkeypatch):
    got = []
    gate = threading.Event()

    def slow(*a, **k):
        gate.wait(2)
        return {'pipewire': 'ok'}
    monkeypatch.setattr(dw, 'call_status_method', slow)
    w = dw.DbusWrapper()
    w.sig_health.connect(got.append)
    w.request_health(1)
    w.stop_health()
    gate.set()
    assert _wait_zero(1.0)
    assert got == []
