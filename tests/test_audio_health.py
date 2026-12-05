# SPDX-License-Identifier: GPL-3.0-or-later
import json
from unittest.mock import MagicMock

from arctis_sound_manager.audio_health import AudioHealth
from arctis_sound_manager.core import CoreEngine


def _health(results=None):
    calls = []

    def restart(what):
        calls.append(what)
        return True

    return AudioHealth(restart_fn=restart, wall_clock=lambda: 0), calls


def _fail(h, n, t0, step=5.0, auto=True):
    plans = []
    for i in range(n):
        plans.append(h.record_pw_dump(False, t0 + i * step, auto_repair=auto))
    return plans


def test_stalls_after_three_failures_and_repairs_filter_chain_first():
    h, _ = _health()
    assert _fail(h, 2, 0) == [None, None]
    assert h.state == "ok"
    assert h.record_pw_dump(False, 10) == "filter-chain"
    assert h.state == "repairing"


def test_wireplumber_after_two_more_failing_ticks_never_pipewire():
    h, _ = _health()
    plans = _fail(h, 8, 0)
    assert plans[2] == "filter-chain"
    assert plans[3] is None
    assert plans[4] == "wireplumber"
    assert "pipewire" not in plans
    assert h.state == "stalled"


def test_recovery_returns_to_ok():
    h, _ = _health()
    _fail(h, 3, 0)
    h.record_pw_dump(True, 20)
    assert h.state == "ok" and h.consecutive_failures == 0


def test_cooldown_and_hourly_limit():
    h, _ = _health()
    assert "filter-chain" in _fail(h, 3, 0)
    h.record_pw_dump(True, 20)
    # inside the 10 minute cooldown: no new repair
    assert _fail(h, 4, 100) == [None] * 4
    h.record_pw_dump(True, 200)
    # after cooldown: second repair allowed
    assert "filter-chain" in _fail(h, 3, 1000)
    h.record_pw_dump(True, 1100)
    # third within the hour: refused
    assert _fail(h, 4, 2000) == [None] * 4
    h.record_pw_dump(True, 2100)
    # an hour after the first one it is allowed again
    assert "filter-chain" in _fail(h, 3, 3700)


def test_auto_repair_disabled_only_reports_stalled():
    h, calls = _health()
    assert _fail(h, 5, 0, auto=False) == [None] * 5
    assert h.state == "stalled" and calls == []


def test_pulse_timeout_lowers_the_threshold():
    h, _ = _health()
    h.record_pulse_timeouts(1, 0)
    assert h.record_pw_dump(False, 1) is None
    assert h.record_pw_dump(False, 2) == "filter-chain"


def test_run_step_records_last_repair_and_repair_now_bypasses_limits():
    h, calls = _health()
    _fail(h, 3, 0)
    res = h.repair_now()
    assert res == {"ok": True, "steps": [{"what": "filter-chain", "ok": True},
                                         {"what": "wireplumber", "ok": True}],
                   "error": None}
    assert calls == ["filter-chain", "wireplumber"]
    assert h.last_repair_json()["auto"] is False
    assert h.last_repair_json()["what"] == "wireplumber"


def test_repair_now_reports_failure():
    h = AudioHealth(restart_fn=lambda w: w != "wireplumber")
    res = h.repair_now()
    assert res["ok"] is False and "wireplumber" in res["error"]


def test_health_json_shape():
    engine = MagicMock()
    engine.get_audio_health.return_value = AudioHealth()
    engine.device_config = None
    engine.usb_device = None
    engine.usb_transport_active = "libusb"
    engine._filter_chain_state = "ok"
    engine._settings_findings = ["x"]
    data = json.loads(CoreEngine.audio_health_json(engine))
    assert set(data) == {"pipewire", "filter_chain", "transport", "headset",
                         "consecutive_failures", "last_repair", "settings_findings"}
    assert data["headset"] == "absent" and data["transport"] == "libusb"
    assert data["pipewire"] == "ok" and data["settings_findings"] == ["x"]


def test_dbus_get_health_returns_core_json():
    from arctis_sound_manager.dbus_service import ArctisManagerDbusStatusService
    core = MagicMock()
    core.audio_health_json.return_value = '{"pipewire": "ok"}'
    svc = ArctisManagerDbusStatusService(core)
    assert json.loads(svc.health_json()) == {"pipewire": "ok"}
