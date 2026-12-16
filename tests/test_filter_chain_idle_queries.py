"""Idle means quiet (oracle rule S1): the init system is asked about the
filter-chain only when the graph shows a problem."""
import asyncio
from unittest.mock import MagicMock, patch

import arctis_sound_manager.sonar_to_pipewire as stp
from arctis_sound_manager.core_health import HealthMixin


def _graph(*names):
    return [{"type": "PipeWire:Interface:Node", "info": {"props": {"node.name": n}}}
            for n in names]


def _conf(tmp_path, monkeypatch, *confs):
    monkeypatch.setattr(stp, "_filter_chain_safe_mode", False)
    monkeypatch.setattr(stp, "_CONF_DIR", tmp_path)
    for c in confs:
        (tmp_path / c).write_text("# dummy")


def test_graph_healthy_when_every_conf_has_its_node(tmp_path, monkeypatch):
    _conf(tmp_path, monkeypatch, "sonar-game-eq.conf", "sonar-micro-eq.conf")
    assert stp.filter_chain_graph_healthy(
        _graph("effect_input.sonar-game-eq", "effect_input.sonar-micro-eq"))
    assert not stp.filter_chain_graph_healthy(_graph("effect_input.sonar-game-eq"))
    assert not stp.filter_chain_graph_healthy(None)
    assert not stp.filter_chain_graph_healthy([])


def test_graph_healthy_is_false_without_any_conf(tmp_path, monkeypatch):
    _conf(tmp_path, monkeypatch)
    assert not stp.filter_chain_graph_healthy(_graph("effect_input.sonar-game-eq"))


def test_healthy_graph_never_asks_the_init_system(tmp_path, monkeypatch):
    _conf(tmp_path, monkeypatch, "sonar-game-eq.conf")
    g = _graph("effect_input.sonar-game-eq")
    with patch("arctis_sound_manager.service_control.is_active") as act, \
         patch("arctis_sound_manager.service_control.nrestarts") as nre:
        for _ in range(50):
            assert stp.ensure_filter_chain_healthy(g) is True
    assert act.call_count == 0 and nre.call_count == 0


def test_missing_node_consults_is_active_and_nrestarts(tmp_path, monkeypatch):
    _conf(tmp_path, monkeypatch, "sonar-game-eq.conf")
    with patch("arctis_sound_manager.service_control.is_active", return_value=True) as act, \
         patch("arctis_sound_manager.service_control.nrestarts", return_value=0) as nre:
        assert stp.ensure_filter_chain_healthy(_graph("other")) is True
    assert act.call_count == 1 and nre.call_count == 1


def test_no_graph_still_queries(tmp_path, monkeypatch):
    _conf(tmp_path, monkeypatch, "sonar-game-eq.conf")
    with patch("arctis_sound_manager.service_control.is_active", return_value=True) as act, \
         patch("arctis_sound_manager.service_control.nrestarts", return_value=0):
        stp.ensure_filter_chain_healthy()
    assert act.call_count == 1


def test_crash_loop_still_arms_safe_mode_when_a_node_is_missing(tmp_path, monkeypatch):
    _conf(tmp_path, monkeypatch, "sonar-game-eq.conf")
    monkeypatch.setattr(stp, "_SAFE_MODE_MARKER", tmp_path / "marker.json")
    monkeypatch.setattr(stp, "_CONF_DIR_DISABLED", tmp_path.parent / "fc_disabled_idle")
    with patch("arctis_sound_manager.service_control.is_active", return_value=True), \
         patch("arctis_sound_manager.service_control.nrestarts", return_value=5), \
         patch("arctis_sound_manager.service_control.restart", return_value=True):
        assert stp.ensure_filter_chain_healthy(_graph()) is False
    assert stp._filter_chain_safe_mode is True
    stp._filter_chain_safe_mode = False


class _Eng(HealthMixin):
    def __init__(self):
        self.logger = MagicMock()
        self.general_settings = MagicMock(auto_repair_audio=True)
        self.device_config = None
        self.usb_device = None

    def get_audio_health(self):
        h = MagicMock()
        h.record_pw_dump.return_value = None
        return h


def _ticks(eng, graph, n, pw_ok=True):
    async def run():
        for _ in range(n):
            await eng._audio_health_tick(pw_ok, graph)
    asyncio.run(run())


def test_health_tick_healthy_graph_does_not_probe(tmp_path, monkeypatch):
    _conf(tmp_path, monkeypatch, "sonar-micro-eq.conf")
    eng = _Eng()
    with patch("arctis_sound_manager.audio_actions.get_queue") as q, \
         patch("arctis_sound_manager.core_health.get_queue", q), \
         patch("arctis_sound_manager.service_control.is_active") as act:
        q.return_value.stats.return_value = (0, 0)
        _ticks(eng, _graph("effect_input.sonar-micro-eq"), 20)
    assert act.call_count == 0
    assert eng._filter_chain_state == "ok"


def test_health_tick_missing_nodes_probes(tmp_path, monkeypatch):
    _conf(tmp_path, monkeypatch, "sonar-micro-eq.conf")
    eng = _Eng()
    with patch("arctis_sound_manager.core_health.get_queue") as q, \
         patch("arctis_sound_manager.service_control.is_active", return_value=False) as act:
        q.return_value.stats.return_value = (0, 0)
        _ticks(eng, _graph(), 1)
    assert act.call_count == 1
    assert eng._filter_chain_state == "down"


def test_hop_escalation_passes_its_graph(monkeypatch):
    from arctis_sound_manager.core_watchdog import WatchdogMixin
    eng = MagicMock()
    eng.logger = MagicMock()
    eng._hop_result_ok = WatchdogMixin._hop_result_ok
    healthy = MagicMock()
    fails = {}
    with patch("arctis_sound_manager.pw_utils.pw_dump_or_none", return_value=["fresh"]), \
         patch("arctis_sound_manager.sonar_to_pipewire.ensure_filter_chain_healthy", healthy):
        asyncio.run(WatchdogMixin._enforce_link_hop(
            eng, "hop", lambda d: False, (), ["shared"], fails, 1))
    healthy.assert_called_once_with(["fresh"])
