"""Writes parity.json: what scripts/diag_dinit.py prints (and which commands
it would run) on a set of fake systems. Never runs a real command: the
subprocess layer, PATH, environment and package metadata are fakes, $HOME is
a temporary directory and every other absolute path is redirected into a
temporary "root".

Run from the repo root: python3 go/internal/diagdinit/testdata/gen_parity.py
"""
import base64
import contextlib
import importlib
import importlib.metadata
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

BASE = tempfile.mkdtemp(prefix='asm-diag-parity-')
HOME = os.path.join(BASE, 'home')
ROOT = os.path.join(BASE, 'root')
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
    diag = importlib.import_module('arctis_sound_manager.scripts.diag_dinit')
finally:
    pathlib.Path = _RealPath

DINIT_FC = ('type = process\ncommand = /usr/bin/pipewire -c ~HOME~/.config/pipewire/filter-chain.conf\n'
            'restart = true\n# Adjust depends-on if PipeWire has a different service name on your distro.\n'
            'depends-on = pipewire\nlogfile = /tmp/pipewire-filter-chain.log\n')
DINIT_AM = ('type = process\ncommand = /usr/bin/asm-daemon\nrestart = true\n'
            'depends-on = pipewire\nlogfile = /tmp/arctis-manager.log\n')
DINIT_VR = ('type = process\ncommand = /usr/bin/asm-router\nrestart = true\n'
            'depends-on = arctis-manager\nlogfile = /tmp/arctis-video-router.log\n')

STARTED = {'rc': 0, 'stdout': 'Service: x\n    State: STARTED\n'}
STOPPED = {'rc': 1, 'stdout': '    State: STOPPED\n'}
ALL_BINS = ['dinitctl', 'asm-daemon', 'asm-gui', 'asm-router', 'asm-stream-guard', 'asm-clipd',
            'asm-cli', 'asm-diag-dinit', 'lsusb', 'dbus-send', 'pactl', 'wpctl']
PACTL = ('Server String: /run/user/1000/pulse/native\r\nLibrary Protocol Version: 35\n'
         'Server Name: PulseAudio (on PipeWire 1.4.2)\nServer Version: 15.0.0\n')
WPCTL = ('Audio\n ├─ Sinks:\n │  *   45. Arctis_Game [vol: 1.00]\n │      46. Arctis_Chat [vol: 1.00]\n'
         ' │      47. Arctis_Media [vol: 1.00]\n │  48. Arctis_Game monitor\n'
         ' │  49. Arctis_Chat monitor\n │  50. Arctis_Media monitor\n │  51. Arctis_Game extra\n')
LSUSB = ('Bus 001 Device 002: ID 8087:0029 Intel Corp.\n'
         'Bus 003 Device 005: ID 1038:12e0 SteelSeries ApS Arctis Nova Pro Wireless  \n'
         'Bus 003 Device 006: ID 0000:0000 SteelSeries thing\n')

CASES = [
    {'name': 'empty'},
    {
        'name': 'healthy',
        'files': {
            '/proc/1/comm': 'dinit\n',
            '/proc/123/cmdline': '/usr/bin/pipewire\x00-c\x00filter-chain.conf\x00',
            '/proc/self/cmdline': 'pipewire filter-chain',
            '/proc/77/cmdline': 'bash\x00',
            '~/.config/dinit.d/arctis-manager': DINIT_AM,
            '~/.config/dinit.d/arctis-video-router': DINIT_VR,
            '~/.config/dinit.d/arctis-stream-guard': 'type = process\ncommand = /usr/bin/asm-stream-guard\n',
            '~/.config/dinit.d/pipewire-filter-chain': DINIT_FC,
            '~/.config/dinit.d/boot.d/arctis-manager': '',
            '~/.config/dinit.d/boot.d/pipewire-filter-chain': '',
            '/etc/dinit.d/user.waits-for.d/arctis-video-router': '',
            '/usr/lib/dinit.d/README': '',
            '~/.config/pipewire/filter-chain.conf': '# fc\n',
            '~/.config/pipewire/filter-chain.conf.d/sink-virtual-surround-7.1-hesuvi.conf': 'x',
            '~/.config/autostart/arctis-gui-autostart.desktop': '[Desktop Entry]\n',
            '~/.local/share/pipewire/hrir_hesuvi/hrir.wav': 'RIFF....',
            '/etc/udev/rules.d/91-steelseries-arctis.rules': 'SUBSYSTEM=="usb", ATTRS{idVendor}=="1038"\n',
            '/etc/udev/rules.d/70-steelseries-arctis-uaccess.rules': 'x\n',
        },
        'which': ALL_BINS,
        'env': {'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/run/user/1000/bus,guid=0123456789abcdef0123456789abcdef-é-and-more-text'},
        'cmds': {
            'dinitctl --version': {'rc': 0, 'stdout': '  Dinit version 0.19.0.\nCopyright\n'},
            'dinitctl status arctis-manager': STARTED,
            'dinitctl status arctis-video-router': {'rc': 0, 'stdout': 'State: started\n'},
            'dinitctl status arctis-stream-guard': STOPPED,
            'dinitctl status pipewire-filter-chain': STARTED,
            'dinitctl status pipewire': STARTED,
            'pactl info': {'rc': 0, 'stdout': PACTL},
            'wpctl status': {'rc': 0, 'stdout': WPCTL},
            'asm-daemon --version': {'rc': 0, 'stdout': '1.7.15\n'},
            'lsusb': {'rc': 0, 'stdout': LSUSB},
            'dbus-send --session --dest=org.freedesktop.DBus --type=method_call --print-reply '
            '/org/freedesktop/DBus org.freedesktop.DBus.Peer.Ping': {'rc': 0, 'stdout': 'method return\n'},
        },
    },
    {
        'name': 'relative_and_broken',
        'files': {
            '/proc/1/comm': 'systemd\n',
            '~/.config/dinit.d/arctis-manager': 'type = process\ncommand=/usr/bin/asm-daemon\n',
            '~/.config/dinit.d/arctis-video-router': '',
            '~/.config/dinit.d/pipewire-filter-chain': 'command = pipewire -c filter-chain.conf\ndepends-on=pipewire\n',
            '/etc/dinit.d/boot.d/x': '',
            '/etc/udev/rules.d/91-steelseries-arctis.rules': 'nothing here\n',
            '~/.local/share/pipewire/hrir_hesuvi/hrir.wav': '',
            '~/proj/pyproject.toml': '[project]\nname = "x"\n  version = "9.8.7"\nversion = "1"\n',
            '~/.config/pipewire/pipewire.conf.d/10-arctis-virtual-sinks.conf': 'x',
        },
        'which': ['dinitctl', 'lsusb', 'pactl'],
        'env': {'DBUS_SESSION_BUS_ADDRESS': 'short'},
        'cmds': {
            'dinitctl --version': {'rc': 0, 'stdout': ''},
            'dinitctl status arctis-manager': {'rc': 1, 'stdout': 'started? no\n'},
            'dinitctl status pipewire': {'rc': 3, 'stdout': ''},
            'dinitctl status arctis-stream-guard': {'exc': 'timeout'},
            'pactl info': {'rc': 0, 'stdout': 'Server Name: PipeWire\n'},
            'wpctl status': {'rc': 0, 'stdout': 'nothing\n'},
            'asm-daemon --version': {'rc': 0, 'stdout': '  \n'},
            'lsusb': {'rc': 0, 'stdout': 'Bus 001 Device 002: ID 8087:0029 Intel Corp.\n'},
        },
    },
    {
        'name': 'abs_missing_conf_no_c',
        'files': {
            '/proc/1/comm': 'dinit',
            '~/.config/dinit.d/pipewire-filter-chain': 'command = /usr/bin/pipewire -c /nonexistent/fc.conf\n',
            '~/.config/dinit.d/arctis-manager': 'depends-on = dbus\ndepends-on = pipewire\n',
            '~/.config/dinit.d/a.waits-for.d/arctis-stream-guard': '',
            '~/proj/pyproject.toml': 'version="bad"\n',
        },
        'which': ['lsusb', 'dbus-send'],
        'cmds': {
            'dinitctl status pipewire': {'rc': 0, 'stdout': 'nope\n'},
            'lsusb': {'rc': 1, 'stdout': '1038 SteelSeries'},
            'wpctl status': {'exc': 'oserror'},
            'pactl info': {'rc': 0, 'stdout_b64': base64.b64encode(b'Server Version: \xff\n').decode()},
        },
    },
    {
        'name': 'command_without_c',
        'files': {
            '/proc/1/comm': '',
            '~/.config/dinit.d/pipewire-filter-chain': 'command = /usr/bin/pipewire\n',
            '~/proj/pyproject.toml': 'x = 1\n',
        },
        'cmds': {'pactl info': {'rc': 0, 'stdout': 'Server Version : 1.2 : 3\n'}},
    },
    {
        'name': 'command_empty',
        'files': {'~/.config/dinit.d/pipewire-filter-chain': 'command =\n# c\n'},
        'cmds': {'wpctl status': {'rc': 0, 'stdout': ' Arctis_Chat \n'}},
    },
    {
        'name': 'crash_bad_utf8',
        'files_b64': {'/proc/1/comm': base64.b64encode(b'din\xffit').decode()},
    },
]


def resolve(path, home):
    if path.startswith('~/'):
        return os.path.join(home, path[2:])
    return ROOT + path


def build(case):
    for d in (HOME, ROOT):
        shutil.rmtree(d, ignore_errors=True)
        os.makedirs(d)
    os.makedirs(os.path.join(HOME, 'proj'))
    for path, content in case.get('files', {}).items():
        p = resolve(path, HOME)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, 'wb') as f:
            f.write(content.replace('~HOME~', HOME).encode())
    for path, b64 in case.get('files_b64', {}).items():
        p = resolve(path, HOME)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, 'wb') as f:
            f.write(base64.b64decode(b64))


def run_case(case):
    build(case)
    calls = []
    cmds = case.get('cmds', {})
    which = set(case.get('which', []))

    def fake_run(argv, **kw):
        calls.append({'argv': list(argv), 'timeout': kw.get('timeout')})
        r = cmds.get(' '.join(argv))
        if r is None:
            raise FileNotFoundError(2, 'No such file or directory')
        exc = r.get('exc')
        if exc == 'timeout':
            raise subprocess.TimeoutExpired(argv, kw.get('timeout'))
        if exc == 'oserror':
            raise PermissionError(13, 'Permission denied')
        raw = base64.b64decode(r['stdout_b64']) if 'stdout_b64' in r else r.get('stdout', '').encode()
        out = raw.decode('utf-8')  # strict, like text=True
        out = out.replace('\r\n', '\n').replace('\r', '\n')
        return subprocess.CompletedProcess(argv, r.get('rc', 0), out, r.get('stderr', ''))

    def fake_which(name, *a, **k):
        return f'/usr/bin/{name}' if name in which else None

    def no_meta(name):
        raise importlib.metadata.PackageNotFoundError(name)

    env = {k: v for k, v in os.environ.items() if k != 'DBUS_SESSION_BUS_ADDRESS'}
    env.update(case.get('env', {}))
    out = io.StringIO()
    code = 0
    saved = (subprocess.run, shutil.which, importlib.metadata.version, dict(os.environ))
    subprocess.run, shutil.which, importlib.metadata.version = fake_run, fake_which, no_meta
    os.environ.clear()
    os.environ.update(env)
    cwd = os.getcwd()
    os.chdir(os.path.join(HOME, 'proj'))
    try:
        with contextlib.redirect_stdout(out):
            diag.main()
    except Exception as e:  # uncaught exception: traceback, exit 1
        code = 1
        err = type(e).__name__
    else:
        err = None
    finally:
        os.chdir(cwd)
        subprocess.run, shutil.which, importlib.metadata.version = saved[:3]
        os.environ.clear()
        os.environ.update(saved[3])
    text = out.getvalue().replace(ROOT, '').replace(HOME, '~HOME~')
    return {'name': case['name'], 'case': case, 'stdout': text, 'calls': calls, 'exit': code, 'error': err}


results = [run_case(c) for c in CASES]
shutil.rmtree(BASE, ignore_errors=True)
here = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(here, 'parity.json'), 'w') as f:
    json.dump(results, f, indent=1, ensure_ascii=False)
print(f'{len(results)} cases')
