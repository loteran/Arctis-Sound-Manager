"""Writes parity.json: what scripts/setup.py (asm-setup) prints, the commands
it would run (argv) and every file it leaves behind, on a set of fake
systems. Nothing real is touched: subprocess.run, shutil.which, the init
system, os.geteuid, time.sleep, the udev checker and the package resources
are fakes, $HOME is a temporary directory, and every other absolute path is
redirected into a temporary "root". No network: curl/wget are fakes that
write a file.

Run from the repo root: python3 go/internal/setup/testdata/gen_parity.py
"""
import base64
import contextlib
import importlib
import importlib.resources
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time

BASE = tempfile.mkdtemp(prefix='asm-setup-parity-')
HOME = os.path.join(BASE, 'home')
ROOT = os.path.join(BASE, 'root')
PKG = os.path.join(BASE, 'pkg')
PYEXE = '/usr/bin/python3'
os.makedirs(HOME)
os.environ['HOME'] = HOME
os.environ.pop('XDG_CONFIG_HOME', None)

_RealPath = pathlib.Path


class RPath(type(_RealPath())):
    """Path whose absolute paths outside BASE land under ROOT."""

    def __new__(cls, *args):
        p = _RealPath(*args)
        s = str(p)
        if p.is_absolute() and not (s == BASE or s.startswith(BASE + '/')):
            return _RealPath(ROOT + s)
        return p


sys.path.insert(0, 'src')
pathlib.Path = RPath
try:
    setup = importlib.import_module('arctis_sound_manager.scripts.setup')
    from arctis_sound_manager import (autostart, bug_reporter, constants,  # noqa: E402
                                      device_override_reconcile, init_system,
                                      service_control, udev_checker)
finally:
    pathlib.Path = _RealPath

RIFF_BIG = 'RIFF' + 'x' * 10001
RIFF_SMALL = 'RIFF' + 'x' * 100


def expand(s):
    return s.replace('@RIFF_BIG@', RIFF_BIG).replace('@RIFF_SMALL@', RIFF_SMALL)


DEV_A = 'device:\n  name: A\n  vendor_id: 0x1038\n'
DEV_B = 'device:\n  name: B\n'
HESUVI = 'context.modules = [ { args = { filename = "${HRIR_DIR}/hrir.wav" } } ]\r\n'
SHARE_PW = {
    '/usr/share/arctis-sound-manager/pipewire/sink-virtual-surround-7.1-hesuvi.conf': HESUVI,
    '/usr/share/arctis-sound-manager/pipewire/10-arctis-virtual-sinks.conf': 'sinks\n',
    '/usr/share/arctis-sound-manager/pipewire/20-other.conf': 'other\r\n',
    '/usr/share/arctis-sound-manager/pipewire/surround-extra.conf': 'plain surround\n',
    '/usr/share/arctis-sound-manager/pipewire/README': 'not a conf',
}
OLD_UNIT = '[Unit]\nDescription=old\n[Service]\nExecStart=/usr/bin/pipewire -c filter-chain.conf\n'
RULES_OLD = ('SUBSYSTEM=="usb", ATTRS{idVendor}=="1038", ATTRS{idProduct}=="12aa|12bb", TAG+="uaccess"\n'
             '# SUBSYSTEM=="usb", ATTRS{idVendor}=="1038", ATTRS{idProduct}=="12cc", TAG+="uaccess"\n')

SYSTEMD_WHICH = ['systemctl', 'asm-cli', 'curl', 'wget', 'asm-gui']
DINIT_WHICH = ['dinitctl', 'asm-cli', 'asm-daemon', 'asm-gui', 'pgrep', 'curl']

CASES = [
    {'name': 'root', 'euid': 0},
    {
        'name': 'systemd_fresh',
        'init': 'systemd', 'which': SYSTEMD_WHICH, 'env': {'XDG_CURRENT_DESKTOP': 'KDE'},
        'files': dict(SHARE_PW, **{
            '~/.config/pipewire/pipewire.conf.d/10-arctis-virtual-sinks.conf': 'old',
            '~/.config/pipewire/pipewire.conf.d/sink-virtual-surround-7.1-hesuvi.conf': 'stale',
            '~/.config/arctis_manager/crash_report.json': '{}',
        }),
        'cmds': [{'match': 'curl ', 'write': '@RIFF_BIG@'}],
    },
    {
        'name': 'systemd_existing_migrate',
        'init': 'systemd', 'which': SYSTEMD_WHICH + ['dinitctl'], 'env': {'XDG_CURRENT_DESKTOP': 'GNOME:Unity'},
        'files': dict(SHARE_PW, **{
            '/usr/share/arctis-sound-manager/filter-chain.service': '[Unit]\nDescription=packaged\n',
            '~/.config/systemd/user/filter-chain.service': OLD_UNIT,
            '~/.config/pipewire/filter-chain.conf.d/sink-virtual-surround-7.1-hesuvi.conf': 'mine',
            '~/.config/pipewire/pipewire.conf.d/20-other.conf': 'mine too',
            '~/.local/share/pipewire/hrir_hesuvi/hrir.wav': '@RIFF_BIG@',
            '/etc/udev/rules.d/91-steelseries-arctis.rules': RULES_OLD,
            '~/.config/arctis_manager/devices/a.yaml': DEV_A,
            '~/.config/arctis_manager/devices/b.yaml': DEV_B + '  edited: true\n',
            '~/.config/arctis_manager/devices/mine.yaml': DEV_B,
            '~/.config/arctis_manager/devices/broken.yaml': 'device: [\n',
            '~/.config/arctis_manager/devices/nodevice.yaml': 'other: 1\n',
            '~/.config/arctis_manager/devices/list.yaml': '- device\n',
            '~/.config/arctis_manager/devices/empty.yaml': '',
            '~/.config/arctis_manager/devices/multi.yaml': 'device: 1\n---\ndevice: 2\n',
            '~/.config/arctis_manager/devices/notes.txt': 'x',
        }),
        'packaged': {'a.yaml': DEV_A, 'b.yaml': DEV_B, 'c.yaml': DEV_B},
        'udev_valid': True, 'expected_pids': [0x12aa, 0x12cc, 0x12bb, 0x1300, 0x12cc],
        'cmds': [
            {'match': 'systemctl --user list-unit-files filter-chain.service',
             'stdout': 'UNIT FILE STATE\nfilter-chain.service enabled\n'},
            {'match': '/usr/bin/asm-cli desktop write', 'rc': 1},
            {'match': '/usr/bin/asm-cli udev', 'rc': 0},
            {'match': 'systemctl --user restart', 'rc': 1, 'stderr': ' Unit pipewire-pulse.service not found. \n'},
            {'match': '/usr/bin/systemctl --user is-enabled', 'stdout': 'enabled\n'},
        ],
    },
    {
        'name': 'systemd_same_version_edited',
        'init': 'systemd', 'which': ['systemctl', 'asm-cli'],
        'files': {
            '~/.config/systemd/user/filter-chain.service': '# ASM-UNIT-VERSION: 2\n[Unit]\nmine\n',
            '/etc/udev/rules.d/91-steelseries-arctis.rules': RULES_OLD,
        },
        'udev_valid': True, 'expected_pids': [0x12aa, 0x12bb],
        'hrir_assets': {'b.wav': '@RIFF_SMALL@', 'a.wav': '@RIFF_BIG@'},
        'cmds': [{'match': 'systemctl --user list-unit-files filter-chain.service',
                  'stdout': 'filter-chain.service static\n'}],
    },
    {
        'name': 'systemd_up_to_date_unit',
        'init': 'systemd', 'which': ['systemctl', 'asm-cli', 'asm-gui'], 'env': {'XDG_CURRENT_DESKTOP': 'XFCE'},
        'files': {'~/.config/systemd/user/filter-chain.service': '# ASM-UNIT-VERSION: 2\n@UNIT@'},
        'hrir_assets': {'a.wav': '@RIFF_SMALL@'},
        'cmds': [
            {'match': 'systemctl --user list-unit-files filter-chain.service', 'stdout': 'filter-chain.service\n'},
            {'match': 'curl', 'exc': 'notfound'},
            {'match': 'wget', 'write': '@RIFF_SMALL@'},
            {'match': 'systemctl --user is-system-running', 'exc': 'timeout'},
        ],
        'udev_valid': True,
    },
    {
        'name': 'systemd_pipewire_fc_name',
        'init': 'systemd', 'which': ['systemctl', 'asm-cli', 'wget'],
        'files': {'~/.config/systemd/user/arctis-gui.service':
                  '[Service]\n  ExecStart=~HOME~/.local/bin/asm-gui --systray\nExecStart=/x\n'},
        'cmds': [
            {'match': 'systemctl --user list-unit-files pipewire-filter-chain.service',
             'stdout': 'pipewire-filter-chain.service\n'},
            {'match': 'wget', 'rc': 4},
        ],
    },
    {
        'name': 'gui_service_binary_present',
        'init': 'systemd', 'which': ['systemctl'],
        'files': {
            '~/.config/systemd/user/arctis-gui.service': '[Service]\nExecStart=/usr/bin/asm-gui --systray\n',
            '/usr/bin/asm-gui': '#!/bin/sh\n',
            '~/.local/share/pipewire/hrir_hesuvi/hrir.wav': '@RIFF_SMALL@',
        },
        'cmds': [{'match': 'curl', 'exc': 'notfound'}, {'match': 'wget', 'exc': 'notfound'}],
    },
    {
        'name': 'no_init',
        'init': 'unknown', 'which': ['asm-cli', 'curl'],
        'files': {'~/.xprofile': 'xrdb ~/.Xresources'},
        'cmds': [{'match': 'curl', 'write': '@RIFF_BIG@'}, {'match': '/usr/bin/asm-cli udev', 'rc': 2}],
    },
    {
        'name': 'dinit_fresh',
        'init': 'dinit', 'which': DINIT_WHICH,
        'files': {
            '~/.config/dinit.d/arctis-gui': 'type = process\n',
            '/usr/share/pipewire/filter-chain.conf': '# fc\n',
            '/etc/pipewire/filter-chain.conf': '# fc etc\n',
        },
        'cmds': [
            {'match': '/usr/bin/dinitctl disable arctis-gui', 'exc': 'oserror'},
            {'match': '/usr/bin/dinitctl status arctis-video-router', 'stdout': 'State: STARTED\n'},
            {'match': '/usr/bin/dinitctl status arctis-stream-guard', 'exc': 'timeout'},
            {'match': '/usr/bin/dinitctl status pipewire-filter-chain', 'rc': 1, 'stdout': 'started? no\n'},
            {'match': '/usr/bin/dinitctl reload', 'exc': 'notfound'},
            {'match': '/usr/bin/pgrep -f asm-daemon', 'rc': 0},
            {'match': '/usr/bin/dinitctl enable arctis-video-router', 'rc': 1, 'stderr': ' no boot \n'},
            {'match': '/usr/bin/dinitctl enable arctis-stream-guard', 'rc': 1},
            {'match': '/usr/bin/dinitctl start pipewire-filter-chain', 'rc': 1, 'stderr': 'boom\n'},
            {'match': 'curl', 'write': '@RIFF_BIG@'},
        ],
    },
    {
        'name': 'dinit_no_dinitctl',
        'init': 'dinit', 'which': ['asm-cli'], 'env': {'XDG_CURRENT_DESKTOP': 'GNOME'},
        'files': {
            '~/.config/dinit.d/boot': 'type = internal\n',
            '~/.config/pipewire/filter-chain.conf': '# mine\n',
            '~/.xprofile': '#!/bin/sh\n# arctis-sound-manager-autostart\n[ -x "/usr/bin/asm-gui" ] && "/usr/bin/asm-gui" --systray &\nexport A=1\n',
            '~/.local/share/pipewire/hrir_hesuvi/hrir.wav': '@RIFF_BIG@',
        },
        'cmds': [{'match': '/usr/bin/asm-cli udev', 'rc': 0}],
    },
    {
        'name': 'dinit_pgrep_not_running',
        'init': 'dinit', 'which': ['dinitctl', 'pgrep', 'dex'],
        'files': {
            '/usr/share/pipewire/filter-chain.conf': '# fc\n',
            '~/.local/share/pipewire/hrir_hesuvi/hrir.wav': '@RIFF_BIG@',
            '~/.config/arctis_manager/devices/ok.yaml': DEV_B,
        },
        'cmds': [
            {'match': '/usr/bin/pgrep', 'rc': 1},
            {'match': '/usr/bin/dinitctl restart pipewire', 'rc': 1},
            {'match': '/usr/bin/dinitctl status arctis-manager', 'stdout': 'State: STARTED\n'},
        ],
    },
    {
        'name': 'curl_timeout_crash',
        'init': 'systemd', 'which': ['systemctl', 'asm-cli', 'curl'],
        'cmds': [{'match': 'curl', 'exc': 'timeout'}],
    },
    {
        'name': 'curl_invalid_then_wget_ok',
        'init': 'systemd', 'which': ['systemctl', 'asm-cli', 'curl', 'wget'],
        'cmds': [{'match': 'curl', 'write': 'not riff' + 'x' * 20000},
                 {'match': 'wget', 'write': '@RIFF_BIG@'}],
    },
]


def resolve(path):
    if path.startswith('~/'):
        return os.path.join(HOME, path[2:])
    return ROOT + path


def build(case):
    for d in (HOME, ROOT, PKG):
        shutil.rmtree(d, ignore_errors=True)
        os.makedirs(d)
    os.makedirs(os.path.join(PKG, 'devices'))
    for path, content in case.get('files', {}).items():
        p = resolve(path)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        content = expand(content).replace('~HOME~', HOME).replace('@UNIT@', setup._FILTER_CHAIN_SERVICE)
        with open(p, 'wb') as f:
            f.write(content.encode())
    for name, content in case.get('packaged', {}).items():
        with open(os.path.join(PKG, 'devices', name), 'w') as f:
            f.write(content)
    if 'hrir_assets' in case:
        os.makedirs(os.path.join(PKG, 'hrir_assets'))
        for name, content in case['hrir_assets'].items():
            with open(os.path.join(PKG, 'hrir_assets', name), 'w') as f:
                f.write(expand(content))


def norm(s):
    return s.replace(ROOT, '').replace(HOME, '~HOME~')


def snapshot():
    out = {}
    for top, label in ((HOME, '~'), (ROOT, '')):
        for dirpath, _, files in os.walk(top):
            for fn in files:
                full = os.path.join(dirpath, fn)
                with open(full, 'rb') as f:
                    data = f.read()
                try:
                    text = data.decode()
                except UnicodeDecodeError:
                    text = 'b64:' + base64.b64encode(data).decode()
                if text in (RIFF_BIG, RIFF_SMALL):
                    text = '@RIFF_BIG@' if text == RIFF_BIG else '@RIFF_SMALL@'
                out[label + full[len(top):]] = norm(text)
    return out


def run_case(case):
    build(case)
    calls, sleeps = [], []
    rules = case.get('cmds', [])
    which = set(case.get('which', []))

    def fake_run(argv, **kw):
        argv = list(argv)
        joined = norm(' '.join(argv))
        calls.append({'argv': [norm(a) for a in argv], 'capture': bool(kw.get('capture_output')),
                      'timeout': kw.get('timeout')})
        if os.path.basename(argv[0]) not in which and argv[0] != PYEXE:
            raise FileNotFoundError(2, 'No such file or directory', argv[0])
        rule = next((r for r in rules if joined.startswith(r['match'])), {})
        exc = rule.get('exc')
        if exc == 'notfound':
            raise FileNotFoundError(2, 'No such file or directory', argv[0])
        if exc == 'timeout':
            raise subprocess.TimeoutExpired(argv, kw.get('timeout'))
        if exc == 'oserror':
            raise PermissionError(13, 'Permission denied', argv[0])
        if 'write' in rule:
            for flag in ('-o', '-O'):
                if flag in argv:
                    with open(argv[argv.index(flag) + 1], 'w') as f:
                        f.write(expand(rule['write']))
        rc = rule.get('rc', 0)
        if kw.get('check') and rc != 0:
            raise subprocess.CalledProcessError(rc, argv)
        cap = kw.get('capture_output')
        return subprocess.CompletedProcess(argv, rc, rule.get('stdout', '') if cap else None,
                                           rule.get('stderr', '') if cap else None)

    def fake_which(name, *a, **k):
        return f'/usr/bin/{name}' if name in which else None

    init = case.get('init', 'systemd')
    pids = case.get('expected_pids', [])
    patches = [
        (subprocess, 'run', fake_run), (shutil, 'which', fake_which),
        (time, 'sleep', lambda s: sleeps.append(s)),
        (os, 'geteuid', lambda: case.get('euid', 1000)),
        (sys, 'executable', PYEXE),
        (init_system, 'detect_init', lambda: init), (setup, 'detect_init', lambda: init),
        (service_control, 'detect_init', lambda: init),
        (udev_checker, 'is_udev_rules_valid', lambda: case.get('udev_valid', False)),
        (udev_checker, '_expected_pids', lambda: [(0x1038, p) for p in pids]),
        (constants, 'SRC_CONFIG_FOLDER', _RealPath(PKG) / 'devices'),
        (importlib.resources, 'files', lambda pkg: _RealPath(PKG)),
    ]
    saved = [(m, a, getattr(m, a)) for m, a, _ in patches]
    for m, a, v in patches:
        setattr(m, a, v)
    service_control._ABS_EXE_CACHE.clear()
    env_saved = dict(os.environ)
    for k in ('XDG_CURRENT_DESKTOP', 'HYPRLAND_INSTANCE_SIGNATURE', 'SWAYSOCK', 'XDG_CONFIG_HOME'):
        os.environ.pop(k, None)
    os.environ.update(case.get('env', {}))
    out, err = io.StringIO(), io.StringIO()
    code = 0
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            setup.main()
    except SystemExit as e:
        code = e.code
    except Exception:  # uncaught: traceback, exit 1
        code = 1
    finally:
        for m, a, v in saved:
            setattr(m, a, v)
        os.environ.clear()
        os.environ.update(env_saved)
    stderr = err.getvalue() if case.get('euid') == 0 else None
    return {'name': case['name'], 'case': case, 'stdout': norm(out.getvalue()), 'stderr': stderr,
            'exit': code, 'calls': calls, 'sleeps': sleeps, 'files': snapshot()}


results = [run_case(c) for c in CASES]
shutil.rmtree(BASE, ignore_errors=True)
here = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(here, 'parity.json'), 'w') as f:
    json.dump({'riff_big_len': len(RIFF_BIG), 'unit': setup._FILTER_CHAIN_SERVICE, 'cases': results},
              f, indent=1, ensure_ascii=False)
print(f'{len(results)} cases')
