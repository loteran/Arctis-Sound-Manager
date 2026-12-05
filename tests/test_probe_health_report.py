"""Probe assistant helpers, health strip mapping, live report snapshot."""
import os
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from arctis_sound_manager import bug_reporter as br
from arctis_sound_manager import cli_tools
from arctis_sound_manager.gui import health_strip as hs
from arctis_sound_manager.gui import probe_dialog as pd


# ── probe summary / hint ─────────────────────────────────────────────────────

ANSWERED = {'name': 'battery', 'sent': '06 b0', 'frames': ['06 b0 07'], 'fields': {'level': 2}}
SILENT = {'name': 'eq', 'sent': '06 32', 'frames': []}


def test_summary_and_hint_all_silent():
    result = {'ok': True, 'replies': [SILENT, dict(SILENT, name='name')]}
    assert cli_tools.probe_unanswered(result)
    assert pd.probe_hint_key(result) == 'probe_none_answered'
    assert pd.summarize_probe(result) == [('eq', False), ('name', False)]


def test_summary_mixed_has_no_hint():
    result = {'ok': True, 'replies': [ANSWERED, SILENT]}
    assert pd.summarize_probe(result) == [('battery', True), ('eq', False)]
    assert pd.probe_hint_key(result) is None
    assert 'no answer' in pd.probe_markdown(result)
    assert '```json' in pd.probe_markdown(result)


def test_hint_when_probe_failed():
    assert pd.probe_hint_key({'ok': False, 'error': 'dbus_timeout'}) == 'probe_failed'


def test_print_probe_prints_hint(capsys):
    cli_tools.print_probe({'replies': [SILENT]})
    assert 'switched off' in capsys.readouterr().out
    cli_tools.print_probe({'replies': [ANSWERED]})
    assert 'switched off' not in capsys.readouterr().out


# ── /proc scanner ────────────────────────────────────────────────────────────

def _fake_proc(root, pid, comm, cmdline, targets):
    d = root / str(pid)
    (d / 'fd').mkdir(parents=True)
    (d / 'comm').write_text(comm + '\n')
    (d / 'cmdline').write_text(cmdline.replace(' ', '\0'))
    for i, t in enumerate(targets):
        os.symlink(t, d / 'fd' / str(i))


def test_scan_hidraw_holders(tmp_path):
    _fake_proc(tmp_path, 100, 'headsetcontrol', 'headsetcontrol -b', ['/dev/hidraw3', '/dev/null'])
    _fake_proc(tmp_path, 101, 'asm-daemon', '/usr/bin/asm-daemon', ['/dev/hidraw3'])
    _fake_proc(tmp_path, 102, 'python3', 'python3 -m arctis_sound_manager.gui', ['/dev/hidraw4'])
    _fake_proc(tmp_path, 103, 'bash', 'bash', ['/dev/pts/0'])
    (tmp_path / 'self').mkdir()          # non-numeric entries are ignored
    (tmp_path / '104').mkdir()           # unreadable process: no comm file
    got = pd.scan_hidraw_holders(tmp_path, own_pids=set())
    assert got == [(100, 'headsetcontrol', '/dev/hidraw3')]


def test_scan_hidraw_missing_proc(tmp_path):
    assert pd.scan_hidraw_holders(tmp_path / 'nope') == []


# ── health strip mapping ─────────────────────────────────────────────────────

def _health(**kw):
    base = {'pipewire': 'ok', 'filter_chain': 'ok', 'transport': 'libusb', 'headset': 'online',
            'consecutive_failures': 0, 'last_repair': None, 'settings_findings': []}
    base.update(kw)
    return base


def _states(view):
    return {i.key: i.state for i in view.items}


def test_health_all_ok():
    v = hs.health_view(_health())
    assert set(_states(v).values()) == {'ok'}
    assert not v.stalled and v.auto_repaired_at is None


def test_health_problems():
    v = hs.health_view(_health(pipewire='stalled', filter_chain='down', transport=None,
                               headset='offline'))
    assert _states(v) == {'pipewire': 'bad', 'filter_chain': 'bad', 'usb': 'unknown', 'headset': 'warn'}
    assert v.stalled
    assert hs.health_view(_health(pipewire='repairing')).repairing
    assert _states(hs.health_view(_health(consecutive_failures=3)))['usb'] == 'warn'
    assert hs.STATE_COLORS['bad'] != hs.STATE_COLORS['ok']


def test_health_recent_auto_repair():
    now = datetime(2026, 12, 5, 12, 0, 0)

    def rep(minutes, auto=True, ok=True):
        return {'at': (now - timedelta(minutes=minutes)).isoformat(), 'what': 'filter-chain',
                'ok': ok, 'auto': auto}
    assert hs.health_view(_health(last_repair=rep(3)), now).auto_repaired_at == '11:57'
    assert hs.health_view(_health(last_repair=rep(30)), now).auto_repaired_at is None
    assert hs.health_view(_health(last_repair=rep(3, auto=False)), now).auto_repaired_at is None
    assert hs.health_view(_health(last_repair=rep(3, ok=False)), now).auto_repaired_at is None
    assert hs.health_view(_health(last_repair={'at': 'garbage', 'auto': True, 'ok': True}), now).auto_repaired_at is None


def test_strip_hides_without_get_health():
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    strip = hs.HealthStrip(poll=False)
    strip.update_health(_health(settings_findings=['x']))
    assert not strip.isHidden()
    strip.update_health(None)
    assert strip.isHidden()


# ── live snapshot in the bug report ──────────────────────────────────────────

def test_describe_playing():
    pulse = MagicMock()
    pulse.sink_list.return_value = [SimpleNamespace(index=1, name='effect_input.game')]
    pulse.server_info.return_value = SimpleNamespace(default_sink_name='effect_input.game')
    pulse.sink_input_list.return_value = [
        SimpleNamespace(sink=1, corked=0, name='x', proplist={'application.name': 'Firefox'}),
        SimpleNamespace(sink=9, corked=1, name='y', proplist={}),
    ]
    out = br._describe_playing(pulse)
    assert '`effect_input.game`' in out
    assert '`Firefox` -> `effect_input.game` (running)' in out
    assert '`y` -> `#9` (corked)' in out


def test_filter_routing_log_keeps_last_50():
    lines = [f'line {i} Redirect' for i in range(80)] + ['unrelated noise']
    out = br.filter_routing_log('\n'.join(lines)).splitlines()
    assert len(out) == 50 and out[-1] == 'line 79 Redirect'
    assert 'unrelated noise' not in out


def test_snapshot_in_report(monkeypatch):
    monkeypatch.setattr(br, 'collect_system_info', lambda: {})
    snap = br.LiveSnapshot('2026-12-05 12:00:00', '- **Default sink**: `a`', 'x Redirect y')
    full = br.format_bug_report(live_snapshot=snap)
    assert 'Taken while the problem was happening: 2026-12-05 12:00:00' in full
    assert '## Playing right now' in full and 'x Redirect y' in full
    short = br.format_bug_report_short(live_snapshot=snap)
    assert 'Taken while the problem was happening' in short and 'x Redirect y' not in short
