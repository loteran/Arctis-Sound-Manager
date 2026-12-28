"""Writes parity.json: bug_reporter.py's output on a fake system.

Every command is answered from a table (subprocess.run / shutil.which are
monkeypatched: nothing real ever runs, nothing is sent anywhere), the
environment is replaced, and every absolute path bug_reporter touches is
re-rooted into a temporary directory holding a fake sysfs/devfs/home tree.
The Go test rebuilds the same tree from the spec and must produce the same
text. Run from the repo root:

    python3 go/internal/bugreport/testdata/gen_parity.py
"""
import base64
import json
import os
import pathlib
import platform
import shutil
import subprocess
import sys
import tempfile
import time
import types
from datetime import datetime
from pathlib import Path

os.environ['TZ'] = 'UTC'
time.tzset()

sys.path.insert(0, 'src')
from arctis_sound_manager import (bug_reporter, clip_capture, constants,  # noqa: E402
                                  diagnose, hidraw_transport, settings,
                                  stream_mix, system_deps_checker,
                                  udev_checker, usb_devices_monitor, utils)
import usb.core  # noqa: E402

OUT = Path(__file__).with_name('parity.json')
REAL_UID, REAL_GID = os.getuid(), os.getgid()
BASE = tempfile.mkdtemp(prefix='asm-bugreport-parity-')
ROOT = ''  # current scenario root


class RP(pathlib.PosixPath):
    """A Path whose absolute paths live under ROOT."""

    def __init__(self, *args):
        if args and isinstance(args[0], str) and args[0].startswith('/') \
                and ROOT and not args[0].startswith(ROOT):
            args = (ROOT + args[0],) + args[1:]
        super().__init__(*args)

    @classmethod
    def home(cls):
        return cls('/home/u')


def unroot(s):
    return s.replace(ROOT, '') if ROOT else s


def norm_ids(s):
    return s.replace(f'uid {REAL_UID} gid {REAL_GID}', 'uid UID gid GID')


# ── fakes ────────────────────────────────────────────────────────────────

RUN = {}
WHICH = set()
EVENTS = []


class _R:
    def __init__(self, rc, out, err, text):
        self.returncode = rc
        self.stdout = out if text else out.encode()
        self.stderr = err if text else err.encode()


def fake_run(argv, **kw):
    argv = [unroot(a) for a in argv]
    EVENTS.append(argv)
    key = json.dumps(argv)
    r = RUN.get(key)
    if r is None:
        raise FileNotFoundError(2, 'No such file or directory', argv[0])
    if r.get('exc') == 'timeout':
        raise subprocess.TimeoutExpired(argv, kw.get('timeout'))
    res = _R(r.get('rc', 0), r.get('stdout', ''), r.get('stderr', ''), kw.get('text', False))
    if kw.get('check') and res.returncode != 0:
        raise subprocess.CalledProcessError(res.returncode, argv)
    return res


def fake_which(name, *a, **k):
    return f'/usr/bin/{name}' if name in WHICH else None


subprocess.run = fake_run
shutil.which = fake_which


class FakeDT(datetime):
    NOW = datetime(2026, 12, 7, 14, 3, 9, 123456)

    @classmethod
    def now(cls, tz=None):
        return cls.NOW


# This machine's own activity is nobody's business.
from arctis_sound_manager.watch import report as _watch_report  # noqa: E402
_watch_report.behaviour_check = lambda: ['(not asked)']
bug_reporter.datetime = FakeDT
bug_reporter.Path = RP
usb_devices_monitor._PYUDEV_AVAILABLE = False


def build_tree(root, tree):
    os.makedirs(root, exist_ok=True)
    for d in tree.get('dirs', []):
        os.makedirs(root + d, exist_ok=True)
    for p, f in tree.get('files', {}).items():
        os.makedirs(os.path.dirname(root + p), exist_ok=True)
        data = base64.b64decode(f['b64']) if 'b64' in f else f['text'].encode()
        with open(root + p, 'wb') as fh:
            fh.write(data)
        os.chmod(root + p, f.get('mode', 0o644))
    for p, target in tree.get('symlinks', {}).items():
        os.makedirs(os.path.dirname(root + p), exist_ok=True)
        os.symlink(target, root + p)


def setup(sc):
    """Point every patched global at scenario *sc*."""
    global ROOT
    ROOT = os.path.join(BASE, sc['name'])
    build_tree(ROOT, sc['tree'])
    RUN.clear()
    RUN.update(sc['run'])
    WHICH.clear()
    WHICH.update(sc['which'])
    os.environ.clear()
    os.environ.update(sc['env'])
    os.environ['TZ'] = 'UTC'
    home = '/home/u'
    cfg = home + '/.config'
    diagnose.SETTINGS_FOLDER = RP(cfg + '/arctis_manager/settings')
    diagnose.HOME_CONFIG_FOLDER = RP(cfg + '/arctis_manager/devices')
    diagnose.INVOKING_USER_CONFIG_FOLDER = None
    bug_reporter.CRASH_REPORT_FILE = RP(cfg + '/arctis_manager/crash_report.json')
    bug_reporter.RUNNING_VERSION = sc['version']
    hidraw_transport.USB_TRANSPORT_STATE_FILE = RP(cfg + '/arctis_manager/usb_transport_state.json')
    stream_mix.STREAM_MIX_FILE = RP(cfg + '/arctis_manager/stream_mix.json')
    g = types.SimpleNamespace(**sc['general'])
    settings.GeneralSettings.read_from_file = staticmethod(lambda *a, **k: g)
    system_deps_checker.clips_enabled = lambda: bool(g.clips_enabled)
    clip_capture.screencast_portal_available = lambda: sc['portal']
    rules = [ROOT + p for p in ORIG_RULES]
    uacc = [ROOT + p for p in ORIG_UACCESS]
    constants.UDEV_RULES_PATHS = udev_checker.UDEV_RULES_PATHS = rules
    constants.UDEV_UACCESS_RULES_PATHS = udev_checker.UDEV_UACCESS_RULES_PATHS = uacc
    udev_checker._expected_pids = lambda: [(0x1038, p) for p in sc['expected_pids']]
    bug_reporter._python_lib_versions = lambda: dict(sc['libs'])
    utils.project_version = lambda: sc['version']
    platform.release = lambda: sc['kernel']
    maj, mi, mic = sc['python'].split('.')
    bug_reporter.sys = types.SimpleNamespace(
        version_info=types.SimpleNamespace(major=maj, minor=mi, micro=mic))
    os.getuid = lambda: sc['uid']
    fake = sc['usb_find']
    usb.core.find = lambda **kw: (types.SimpleNamespace(bus=fake['bus'], port_numbers=tuple(fake['ports']))
                                  if fake else None)
    install_pulse(sc['pulse'])
    bug_reporter.__file__ = '/usr/lib/python3.14/site-packages/arctis_sound_manager/bug_reporter.py'
    # Default arguments were bound to the real /sys and /dev at import.
    bug_reporter._usb_access.__defaults__ = (None, RP(SYS), RP('/dev/bus/usb'))
    bug_reporter._usb_access_info.__defaults__ = (RP(SYS),)


ORIG_RULES = list(constants.UDEV_RULES_PATHS)
ORIG_UACCESS = list(constants.UDEV_UACCESS_RULES_PATHS)
ORIG_GETUID = os.getuid


def install_pulse(spec):
    mod = types.ModuleType('pulsectl')

    class Pulse:
        def __init__(self, *a, **k):
            if spec is None:
                raise Exception('Failed to connect to pulseaudio server')

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def sink_list(self):
            return [types.SimpleNamespace(index=i, name=n) for i, n in spec['sinks']]

        def server_info(self):
            return types.SimpleNamespace(default_sink_name=spec['default'])

        def sink_input_list(self):
            return [types.SimpleNamespace(sink=x['sink'], corked=x['corked'], proplist=x['props'], name=None)
                    for x in spec['inputs']]

    mod.Pulse = Pulse
    sys.modules['pulsectl'] = mod


def pulse_run_entries(spec):
    """What the Go port asks pactl for, built from the same data."""
    if spec is None:
        return {}
    sinks = [{'index': i, 'name': n, 'description': n} for i, n in spec['sinks']]
    info = {'server_name': 'PulseAudio (on PipeWire 1.4.0)', 'default_sink_name': spec['default']}
    inputs = [{'index': 100 + k, 'sink': x['sink'], 'corked': x['corked'], 'properties': x['props']}
              for k, x in enumerate(spec['inputs'])]
    return {
        json.dumps(['pactl', '--format=json', 'list', 'sinks']): {'stdout': json.dumps(sinks)},
        json.dumps(['pactl', '--format=json', 'info']): {'stdout': json.dumps(info)},
        json.dumps(['pactl', '--format=json', 'list', 'sink-inputs']): {'stdout': json.dumps(inputs)},
    }


# ── scenarios ────────────────────────────────────────────────────────────

def txt(s, mode=0o644):
    return {'text': s, 'mode': mode}


def b64(b, mode=0o644):
    return {'b64': base64.b64encode(b).decode(), 'mode': mode}


def C(*argv):
    return json.dumps(list(argv))


SYS = '/sys/bus/usb/devices'
VENDOR_DESC = bytes([0x06, 0xc0, 0xff, 0x09, 0x01, 0xa1, 0x01, 0x85, 0x01, 0x09, 0x01, 0xc0])
CONSUMER_DESC = bytes([0x05, 0x0c, 0x09, 0x01, 0xa1, 0x01, 0x09, 0xe9, 0xc0])

RULES = '''# ASM rules
SUBSYSTEM=="usb", ATTRS{idVendor}=="1038", ATTRS{idProduct}=="12e0|12e5", TAG+="uaccess"
SUBSYSTEM=="hidraw", ATTRS{idVendor}=="1038", ATTRS{idProduct}=="12e0", TAG+="uaccess"
SUBSYSTEM=="hidraw", ATTRS{idVendor}=="1038", ATTRS{idProduct}=="12e5", MODE="0666"
'''
UACCESS = 'SUBSYSTEM=="usb", ATTRS{idVendor}=="1038", ATTRS{idProduct}=="12e0|12e5", TAG+="uaccess"\n'

SETTINGS_YAML = '''theme: dark
weather_city: Paris
weather_lat: 48.85
weather_lon: 2.35
usb_transport: 1
quantum: 0x100
ratio: 1.5e3
spatial: true
hrir_id: null
nested:
  api_token: abc
  depth: 3
  inner: {email: a@b.c, keep: [1, two, 3.0]}
list_of_maps:
  - password: x
"unicode é": "café ☕"
'''

PW_DUMP = [
    {'id': 30, 'type': 'PipeWire:Interface:Client', 'info': {'props': {
        'pipewire.access': 'unrestricted', 'application.process.binary': 'wireplumber',
        'pipewire.sec.pid': 1234, 'pipewire.sec.label': 'unconfined'}}},
    {'id': 31, 'type': 'PipeWire:Interface:Client', 'info': {'props': {
        'pipewire.access': 'default', 'application.name': 'Firefox'}}},
    {'id': 7, 'type': 'PipeWire:Interface:Client', 'info': {}},
    {'id': 40, 'type': 'PipeWire:Interface:Node', 'info': {'state': 'running', 'props': {
        'node.name': 'alsa_output.usb-SteelSeries_Arctis_7_-00.analog-stereo',
        'media.class': 'Audio/Sink', 'node.description': 'Arctis 7+ Analog', 'client.id': 30,
        'node.passive': True}}},
    {'id': 41, 'type': 'PipeWire:Interface:Node', 'info': {'state': 'idle', 'props': {
        'node.name': 'Arctis_Game', 'media.class': 'Audio/Sink', 'node.passive': False,
        'node.pause-on-idle': False, 'client.id': 30, 'target.object': 'effect_input.sonar-game-eq'}}},
    {'id': 42, 'type': 'PipeWire:Interface:Node', 'info': {'state': 'suspended', 'props': {
        'node.name': 'effect_input.sonar-game-eq', 'media.class': 'Audio/Sink', 'client.id': 33}}},
    {'id': 43, 'type': 'PipeWire:Interface:Node', 'info': {'state': 'suspended', 'props': {
        'node.name': 'effect_input.sonar-game-eq', 'media.class': 'Audio/Sink', 'client.id': 34}}},
    {'id': 44, 'type': 'PipeWire:Interface:Node', 'info': {'state': 'running', 'props': {
        'node.name': 'Firefox', 'application.name': 'Firefox', 'media.class': 'Stream/Output/Audio',
        'target.object': 'Arctis_Media', 'client.id': 31}}},
    {'id': 45, 'type': 'PipeWire:Interface:Node', 'info': {'state': 'idle', 'props': {
        'device.name': 'v4l2_dev', 'media.class': 'Video/Source'}}},
    {'id': 46, 'type': 'PipeWire:Interface:Node', 'info': {'props': {
        'media.class': 'Audio/Source', 'node.description': 'Micrô ünïcode'}}},
    {'id': 47, 'type': 'PipeWire:Interface:Node', 'info': None},
    {'id': 50, 'type': 'PipeWire:Interface:Link', 'info': {'state': 'active',
                                                          'output-node-id': 44, 'input-node-id': 41}},
    {'id': 51, 'type': 'PipeWire:Interface:Link', 'info': {'state': 'paused',
                                                          'output-node-id': 41, 'input-node-id': 42}},
    {'id': 52, 'type': 'PipeWire:Interface:Link', 'info': {'output-node-id': 99, 'input-node-id': 40}},
    {'id': 60, 'type': 'PipeWire:Interface:Device', 'info': {'props': {
        'device.name': 'alsa_card.usb-SteelSeries', 'device.vendor.id': '0x1038',
        'device.description': 'SteelSeries Arctis 7+'}}},
    {'id': 61, 'type': 'PipeWire:Interface:Port', 'info': {'props': {'port.name': 'playback_FL'}}},
]

RICH_TREE = {
    'dirs': [SYS.replace('/devices', '/drivers/snd-usb-audio'), SYS.replace('/devices', '/drivers/usbhid'),
             SYS.replace('/devices', '/drivers/hid-steelseries'), '/home/u/.config/arctis_manager/devices'],
    'files': {
        SYS + '/1-6/idVendor': txt('1038\n'),
        SYS + '/1-6/idProduct': txt('12e0\n'),
        SYS + '/1-6/product': txt('Arctis 7+\n'),
        SYS + '/1-6/busnum': txt('1\n'),
        SYS + '/1-6/devnum': txt('5\n'),
        SYS + '/1-6:1.0/bInterfaceNumber': txt('00\n'),
        SYS + '/1-6:1.0/bInterfaceClass': txt('01\n'),
        SYS + '/1-6:1.3/bInterfaceNumber': txt('03\n'),
        SYS + '/1-6:1.3/bInterfaceClass': txt('03\n'),
        SYS + '/1-6:1.3/0003:1038:12E0.0005/report_descriptor': b64(VENDOR_DESC),
        SYS + '/1-6:1.3/0003:1038:12E0.0005/hidraw/hidraw3/dev': txt('240:3\n'),
        SYS + '/1-6:1.4/bInterfaceNumber': txt('04\n'),
        SYS + '/1-6:1.4/bInterfaceClass': txt('03\n'),
        SYS + '/1-6:1.4/0003:1038:12E0.0006/report_descriptor': b64(CONSUMER_DESC),
        SYS + '/1-6:1.4/0003:1038:12E0.0006/hidraw/hidraw4/dev': txt('240:4\n'),
        SYS + '/2-1/idVendor': txt('046d\n'),
        SYS + '/2-1/idProduct': txt('c52b\n'),
        SYS + '/usb1/idVendor': txt('1d6b\n'),
        SYS + '/3-2/idVendor': txt('1038\n'),
        SYS + '/3-2/idProduct': txt('2202\n'),
        SYS + '/3-2/busnum': txt('x\n'),
        '/dev/bus/usb/001/005': txt('', 0o664),
        '/dev/hidraw3': txt('', 0o660),
        '/proc/asound/card0/pcm0p/sub0/status': txt('state: RUNNING\nowner_pid   : 1234\n'),
        '/proc/asound/card1/pcm0c/sub0/status': txt('closed\n'),
        '/proc/asound/card1/pcm0c/sub1/status': txt('\n'),
        '/etc/udev/rules.d/91-steelseries-arctis.rules': txt(RULES, 0o600),
        '/etc/udev/rules.d/70-steelseries-arctis-uaccess.rules': txt(UACCESS),
        '/etc/os-release': txt('NAME="Fake"\nPRETTY_NAME="Fake Linux 42"\n'),
        '/etc/pipewire/pipewire.conf.d/20-loop.conf': txt('context.modules = [ { name = libpipewire-module-loopback } ]\n'),
        '/home/u/.config/pipewire/pipewire.conf.d/10-fc.conf': txt('{ name = libpipewire-module-filter-chain }\n'),
        '/home/u/.config/pipewire/pipewire.conf.d/30-other.conf': txt('nothing\n'),
        '/home/u/.config/pipewire/filter-chain.conf.d/sonar-game-eq.conf': txt('  game eq body\n'),
        '/home/u/.config/pipewire/filter-chain.conf.d/sonar-chat-eq.conf': txt('chat eq\n'),
        '/home/u/.config/pipewire/filter-chain.conf.d/README': txt('not a conf\n'),
        '/home/u/.config/pipewire/filter-chain.conf.d.disabled/sonar-media-eq.conf': txt('media\n'),
        '/home/u/.config/arctis_manager/settings/general_settings.yaml': txt(SETTINGS_YAML),
        '/home/u/.config/arctis_manager/devices/my_override.yaml': txt('device:\n  name: x\n'),
        '/home/u/.config/arctis_manager/devices/b.yaml': txt(''),
        '/home/u/.config/arctis_manager/usb_transport_state.json': txt(json.dumps({
            'active': 'hidraw', 'device': '1038:12e0', 'time': 1765000000.7,
            'fallback_reason': 'EACCES on /dev/hidraw4',
            'nodes': {'3': '/dev/hidraw3', '4': '/dev/hidraw4'}, 'numbered_reports': {'3': True}})),
        '/home/u/.config/arctis_manager/usb_resume_reset_state.json': txt(json.dumps({
            'attempts': 3, 'last_reason': 'resume', 'last_success': True, 'last_attempt_epoch': 1765000000})),
        '/home/u/.config/arctis_manager/filter_chain_safe_mode.json': txt('  {"armed": true}\n'),
        '/home/u/.config/arctis_manager/stream_mix.json': txt('{"game": 80}\n'),
        '/home/u/.local/state/wireplumber/restore-stream': txt(
            '[restore-stream]\nOutput/Audio:media.role:Arctis_Game={"target": "alsa_output.x"}\n'
            'Output/Audio:Firefox={"volume": 1}\nArctis_Chat=alsa_output.y\nArctis_Media=volume\n'),
        '/usr/lib/xdg-desktop-portal-gtk': txt(''),
        '/run/user/1000/bus': txt(''),
    },
    'symlinks': {
        SYS + '/1-6:1.0/driver': '../../drivers/snd-usb-audio',
        SYS + '/1-6:1.3/driver': '../../drivers/usbhid',
        SYS + '/1-6:1.3/0003:1038:12E0.0005/driver': '../../../drivers/hid-steelseries',
        SYS + '/1-6:1.3/0003:1038:12E0.0005/hidraw/hidraw3/device': '../..',
        SYS + '/1-6:1.4/0003:1038:12E0.0006/hidraw/hidraw4/device': '../..',
    },
}

JOURNAL = '\n'.join([
    'Dec 07 10:00:00 host asm-daemon[1]: Redirecting Firefox to Arctis_Media',
    'Dec 07 10:00:01 host asm-daemon[1]: _loopback_watchdog: restarted dead loopback',
    'Dec 07 10:00:02 host asm-daemon[1]: nothing interesting',
    'Dec 07 10:00:03 host asm-daemon[1]: Mislinked Arctis_Game, flapping; backing off',
    'Dec 07 10:00:04 host asm-daemon[1]: default sink changed; orphaned link removed',
    'Dec 07 10:00:05 host asm-daemon[1]: MOVE stream 12',
]) + '\n'

GETSTATUS = json.dumps({'type': 's', 'data': [json.dumps({'z': 1, 'battery': {'level': 80, 'charging': False},
                                                          'a': [3, {'y': 1, 'b': 2.5}], 'name': 'Arctis ✓'})]})

RICH_RUN = {
    C('rpm', '-q', '--qf', '%{VERSION}', 'arctis-sound-manager'): {'rc': 1},
    C('pacman', '-Q', 'arctis-sound-manager'): {'stdout': 'arctis-sound-manager 1.7.15-1\n'},
    C('dpkg-query', '-W', '-f=${Version}', 'arctis-sound-manager'): {'rc': 0, 'stdout': ''},
    C('pipx', 'list', '--short'): {'stdout': 'black 24.1\narctis-sound-manager 1.7.10\n'},
    C('bash', '-c', 'command -v -a asm-daemon'): {'stdout': '/opt/a/bin/asm-daemon\n/opt/b/bin/asm-daemon\n/opt/a/bin/asm-daemon\n'},
    C('lsb_release', '-d'): {'stdout': 'Description:\tFake Linux 42 (Rolling)\n'},
    C('pipewire', '--version'): {'stdout': 'pipewire\nCompiled with libpipewire 1.4.0\n'},
    C('journalctl', '--user', '-u', 'arctis-manager.service', '-n', '100', '--no-pager', '--output=short'): {'stdout': JOURNAL},
    C('journalctl', '--user', '-u', 'arctis-manager.service', '-n', '1000', '--no-pager', '--output=short'): {'stdout': JOURNAL},
    C('asm-cli', 'tools', 'arctis-devices'): {'rc': 1, 'stdout': 'x', 'stderr': '  asm-cli: no device\n'},
    C('busctl', '--user', '--json=short', 'call', 'name.giacomofurlan.ArctisManager.Next',
      '/name/giacomofurlan/ArctisManager/Next/Status', 'name.giacomofurlan.ArctisManager.Next.Status',
      'GetStatus'): {'stdout': GETSTATUS + '\n'},
    C('pactl', 'list', 'cards', 'short'): {'stdout': '52\talsa_card.usb-SteelSeries\talsa\n'},
    C('pactl', 'list', 'sinks', 'short'): {'stdout': '40\talsa_output.usb\tPipeWire\ts16le 2ch 48000Hz\tRUNNING\n'},
    C('pactl', 'list', 'sources', 'short'): {'stdout': '46\tmic\tPipeWire\n'},
    C('pactl', 'get-default-sink'): {'stdout': 'Arctis_Game\n'},
    C('wpctl', 'status'): {'stdout': 'PipeWire \'pipewire-0\' [1.4.0]\n' + 'x' * 3500 + '\nend'},
    C('systemctl', '--user', 'is-active', 'filter-chain'): {'rc': 3, 'stdout': 'failed\n'},
    C('systemctl', '--user', 'is-active', 'pipewire'): {'stdout': 'active\n'},
    C('systemctl', '--user', 'is-active', 'pipewire-pulse'): {'rc': 3, 'stdout': ''},
    C('pw-dump'): {'stdout': json.dumps(PW_DUMP, indent=2)},
    C('pw-top', '-b', '-n', '1'): {'stdout': 'S   ID  QUANT   RATE    WAIT    BUSY   W/Q   B/Q  ERR FORMAT NAME\n'},
    C('journalctl', '--user', '-u', 'pipewire', '-n', '20', '--no-pager'): {'stdout': 'pw log é\n'},
    C('journalctl', '--user', '-u', 'filter-chain', '-n', '80', '--no-pager'): {'stdout': 'fc log\n'},
    C('journalctl', '-k', '-b', '0', '--no-pager', '-o', 'short'): {'stdout': 'k: usb 1-6: new device\nk: unrelated\nk: snd_usb_audio error\n'},
    C('journalctl', '-k', '-b', '-1', '--no-pager', '-o', 'short'): {'rc': 1, 'stdout': ''},
    C('coredumpctl', 'info', '--no-pager', 'pipewire'): {'stdout': '\n'.join(f'frame {i}' for i in range(250))},
    C('getfacl', '-p', '/dev/bus/usb/001/005'): {'stdout': '# file: /dev/bus/usb/001/005\nuser::rw-\nuser:1000:rw-\ngroup::rw-\n'},
    C('udevadm', 'info', '--query=property', '--path=/sys/bus/usb/devices/1-6'): {'stdout': 'DEVPATH=/x\nTAGS=:uaccess:seat:\nCURRENT_TAGS=:uaccess:\nID_VENDOR_ID=1038\n'},
    C('pgrep', '-x', 'gamescope'): {'rc': 0, 'stdout': '4242\n'},
    C('xrandr', '--listactivemonitors'): {'stdout': 'Monitors: 2\n 0: +*DP-1 2560/597x1440/336+0+0  DP-1\n 1: +HDMI-1 1920/527x1080/296+2560+0  HDMI-1\n'},
    C('xdotool', 'getmouselocation'): {'stdout': 'x:3000 y:500 screen:0 window:1\n'},
    C('gst-inspect-1.0', 'ximagesrc'): {'rc': 0},
    C('gst-inspect-1.0', 'pipewiresrc'): {'rc': 1},
    C('gst-inspect-1.0', 'videorate'): {'rc': 0},
    C('gst-inspect-1.0', 'videoconvert'): {'rc': 0},
    C('gst-inspect-1.0', 'h264parse'): {'rc': 0},
    C('gst-inspect-1.0', 'matroskamux'): {'rc': 0},
    C('gst-inspect-1.0', 'opusenc'): {'rc': 1},
    C('gst-inspect-1.0', 'pulsesrc'): {'rc': 0},
    C('gst-inspect-1.0', 'x264enc'): {'rc': 0},
    C('gst-inspect-1.0', 'vah264enc'): {'rc': 0},
    C('gst-inspect-1.0', 'nvh264enc'): {'rc': 1},
    C('pactl', 'list', 'sink-inputs', 'short'): {'stdout': '12\t40\t30\tPipeWire\tfloat32le 2ch 48000Hz\n'},
}

RICH_PULSE = {
    'sinks': [[40, 'alsa_output.usb'], [41, 'Arctis_Game']],
    'default': 'Arctis_Game',
    'inputs': [
        {'sink': 41, 'corked': False, 'props': {'application.name': 'Firefox', 'media.name': 'YouTube'}},
        {'sink': 41, 'corked': True, 'props': {'media.name': 'Spotify'}},
        {'sink': 99, 'corked': False, 'props': {}},
    ],
}

SCENARIOS = []


def scenario(name, **kw):
    sc = {
        'name': name, 'tree': {}, 'run': {}, 'which': [], 'env': {},
        'general': {'usb_transport': 1, 'streamer_mode': False, 'clips_enabled': False},
        'libs': [['pulsectl', '24.12.0'], ['pyudev', '(not installed)'], ['ruamel-yaml', '0.18.6']],
        'version': '1.7.15', 'python': '3.14.10', 'kernel': '7.3.7-2-cachyos', 'uid': 1000,
        'usb_find': None, 'portal': False, 'expected_pids': [0x12e0, 0x12e5], 'pulse': None,
    }
    sc.update(kw)
    sc['run'] = {**sc['run'], **pulse_run_entries(sc['pulse'])}
    SCENARIOS.append(sc)


RICH_WHICH = sorted({json.loads(k)[0] for k in RICH_RUN} - {'gst-inspect-1.0'} | {'gst-inspect-1.0', 'xdotool'})
RICH_ENV = {'XDG_CURRENT_DESKTOP': 'KDE', 'XDG_SESSION_DESKTOP': 'gamescope-session', 'XDG_SESSION_TYPE': 'wayland',
            'PULSE_SERVER': 'unix:/run/user/1000/pulse/native', 'DISPLAY': ':0', 'container': 'distrobox',
            'CONTAINER_ID': 'arch'}

scenario('rich', tree=RICH_TREE, run=RICH_RUN, which=RICH_WHICH, env=RICH_ENV,
         general={'usb_transport': 1, 'streamer_mode': True, 'clips_enabled': True},
         usb_find={'bus': 1, 'ports': [6]}, pulse=RICH_PULSE)
LIBUSB_RUN = {k: v for k, v in RICH_RUN.items() if k != C('gst-inspect-1.0', 'nvh264enc')}
scenario('libusb', tree=RICH_TREE, run={**LIBUSB_RUN, C('pw-dump'): {'stdout': 'not json'},
                                       C('pactl', 'list', 'sinks'): {'stdout': 'Sink #1\n\tName: foo\nSink #2\n\tName: SteelSeries Arctis\n\tx\n'}},
         which=RICH_WHICH, env={'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/x', 'FLATPAK_ID': 'io.x'},
         general={'usb_transport': 0, 'streamer_mode': True, 'clips_enabled': True}, portal=True,
         usb_find={'bus': 1, 'ports': [6]}, version='dev', expected_pids=[0x12e0, 0x9999])
scenario('bare', tree={'files': {'/home/u/.config/arctis_manager/settings/general_settings.yaml': txt('')}},
         run={C('pactl', 'list', 'sink-inputs', 'short'): {'stdout': '7\t1\t2\tx\n'},
              C('lsb_release', '-d'): {'rc': 0, 'stdout': 'no colon here'},
              C('pipewire', '--version'): {'rc': 0, 'stdout': ''},
              C('pw-dump'): {'stdout': '[]'}},
         which=['pactl', 'pw-dump'], libs=[], expected_pids=[])
scenario('empty_pulse', tree={'files': {'/etc/os-release': txt('NAME=x\n'),
                                        '/.dockerenv': txt('')}},
         run={C('pipewire', '--version'): {'rc': 2},
              C('pactl', 'list', 'sinks'): {'stdout': ''}},
         which=['pactl'], env={'PIPEWIRE_RUNTIME_DIR': '', 'XDG_SESSION_TYPE': 'x11'},
         pulse={'sinks': [], 'default': None, 'inputs': []}, libs=[['a', '(error: x)'], ['b', '1.0']])


def snapshot_dict(s):
    return {'taken_at': s.taken_at, 'playing': s.playing, 'routing_log': s.routing_log}


TRACEBACK = 'Traceback (most recent call last):\n' + ''.join(
    f'  File "x.py", line {i}, in f{i}\n    g()\n' for i in range(20)) + 'ValueError: boom ✗\n\n'


def run_scenario(sc):
    setup(sc)
    out = {}
    snap = bug_reporter.collect_live_snapshot()
    out['snapshot'] = {k: norm_ids(unroot(v)) for k, v in snapshot_dict(snap).items()}
    out['report'] = norm_ids(unroot(bug_reporter.format_bug_report()))
    out['report_tb_live'] = norm_ids(unroot(bug_reporter.format_bug_report(TRACEBACK, snap)))
    attach = RP('/home/u/.cache/arctis-sound-manager/reports/bug-report-20261207-140309.md')
    out['short'] = norm_ids(unroot(bug_reporter.format_bug_report_short()))
    out['short_full'] = norm_ids(unroot(bug_reporter.format_bug_report_short(TRACEBACK, attach, snap)))
    out['usb_access_direct'] = norm_ids(unroot(bug_reporter._usb_access(
        [ROOT + '/etc/udev/rules.d/91-steelseries-arctis.rules', ROOT + '/nope.rules'],
        RP(SYS), RP('/dev/bus/usb'))))
    out['usb_access_info'] = norm_ids(unroot(bug_reporter._usb_access_info(RP(SYS))))
    path = bug_reporter.write_full_report_to_file(None, snap)
    out['written_path'] = unroot(str(path))
    out['written'] = norm_ids(unroot(path.read_text()))
    sc_out = {k: v for k, v in sc.items()}
    sc_out['module_path'] = unroot(str(RP(bug_reporter.__file__).resolve()))
    sc_out['out'] = out
    return sc_out


def graph_cases():
    cases = []
    dumps = [PW_DUMP, [], [{'type': 'PipeWire:Interface:Link', 'id': 3, 'info': {'state': 'init'}}],
             [{'id': 'x', 'type': 'PipeWire:Interface:Node', 'info': {'state': 'running', 'props': {
                 'node.name': 'sonar-virtual-surround', 'media.class': 'Audio/Sink/Virtual',
                 'node.linger': 1, 'node.autoconnect': None, 'application.name': 'asm'}}}]]
    for d in dumps:
        raw = json.dumps(d)
        objs = json.loads(raw)
        cases.append({'pw_dump': raw, 'graph': bug_reporter._audio_graph(objs),
                      'clients': bug_reporter._pw_clients(objs),
                      'arctis': bug_reporter._arctis_pw_nodes(objs)})
    cases.append({'pw_dump': None, 'graph': bug_reporter._audio_graph(None),
                  'clients': bug_reporter._pw_clients(None), 'arctis': None})
    return cases


def url_cases():
    titles = ['Bug report', 'Crash: ValueError ✗', "a/b?c=d&e f#g~h_i.j-k+l'm\"n%"]
    bodies = [None, '', '## What happened\nIt broke 😀\n\n| x | y |\n<tag> & co', 'é' * 5]
    return [{'title': t, 'body': b, 'url': bug_reporter.github_issue_url(t, body=b)}
            for t in titles for b in bodies]


def routing_cases():
    texts = [JOURNAL, '', 'a\r\nLINK b\rc default\x0bd move e redirect\n',
             '\n'.join(f'link {i}' for i in range(80))]
    return [{'text': t, 'out': bug_reporter.filter_routing_log(t)} for t in texts]


def gh_cases():
    global ROOT
    ROOT = ''
    os.environ.clear()
    cases = []
    path = Path('/home/u/.cache/arctis-sound-manager/reports/bug-report-20261207-140309.md')
    gist = ['gh', 'gist', 'create', '--filename', path.name, '--desc',
            'Arctis Sound Manager — Bug report', str(path)]
    tables = {
        'ok': {json.dumps(gist): {'stdout': 'Creating gist...\nhttps://gist.github.com/u/abc\n'}},
        'gist_fail': {json.dumps(gist): {'rc': 1}},
        'gist_not_https': {json.dumps(gist): {'stdout': 'gist.github.com/u/abc'}},
        'gist_timeout': {json.dumps(gist): {'exc': 'timeout'}},
        'issue_fail': {json.dumps(gist): {'stdout': 'https://gist.github.com/u/abc'}},
        'issue_no_url': {json.dumps(gist): {'stdout': 'https://gist.github.com/u/abc'}},
    }
    body = '## What happened\nbad\n\n## Environment'
    issue = json.dumps(['gh', 'issue', 'create', '--repo', 'loteran/Arctis-Sound-Manager', '--label', 'bug',
                        '--title', 'Bug report', '--body',
                        body + '\n\n## Full diagnostic (gist)\nhttps://gist.github.com/u/abc\n'])
    tables['ok'][issue] = {'stdout': 'Creating issue\n  https://github.com/loteran/Arctis-Sound-Manager/issues/999  \n'}
    tables['issue_fail'][issue] = {'rc': 1}
    tables['issue_no_url'][issue] = {'stdout': 'https://github.com/loteran/Arctis-Sound-Manager/pull/1\n'}
    for name, table in tables.items():
        RUN.clear()
        RUN.update(table)
        EVENTS.clear()
        res = bug_reporter.submit_via_gh_cli('Bug report', body, path)
        cases.append({'name': name, 'run': table, 'events': list(EVENTS), 'result': res})
    ready = []
    for which_rc, auth in [(0, 0), (0, 1), (1, 0), (None, 0)]:
        RUN.clear()
        if which_rc is not None:
            RUN[json.dumps(['which', 'gh'])] = {'rc': which_rc, 'stdout': '/usr/bin/gh\n' if which_rc == 0 else ''}
        RUN[json.dumps(['gh', 'auth', 'status'])] = {'rc': auth}
        ready.append({'run': dict(RUN), 'result': bug_reporter.is_gh_cli_ready()})
    return cases, ready


def crash_cases():
    global ROOT
    ROOT = os.path.join(BASE, 'crash')
    os.makedirs(ROOT, exist_ok=True)
    bug_reporter.CRASH_REPORT_FILE = RP('/home/u/.config/arctis_manager/crash_report.json')
    writes = []
    for now in [datetime(2026, 1, 2, 3, 4, 5, 6), datetime(2026, 1, 2, 3, 4, 5)]:
        FakeDT.NOW = now
        # No real frame: a traceback would carry this machine's paths.
        ev = RuntimeError('crash ✗ "quoted"')
        et, tb = RuntimeError, None
        import traceback as tbmod
        tb_str = ''.join(tbmod.format_exception(et, ev, tb))
        bug_reporter.RUNNING_VERSION = '1.7.15'
        bug_reporter.write_crash_report(et, ev, tb, source='daemon')
        writes.append({'now': now.isoformat(), 'traceback': tb_str, 'source': 'daemon', 'version': '1.7.15',
                       'file': bug_reporter.CRASH_REPORT_FILE.read_text()})
    reads = []
    contents = [None, '{"version": "1.7.15", "traceback": "x"}', '{"version": "1.7.14", "traceback": "x"}',
                '{"version": "", "traceback": "x"}', '{"traceback": "x", "n": 1}', 'not json', '[1]',
                '{"version": 3}']
    for running in ['1.7.15', 'dev', '']:
        for c in contents:
            f = bug_reporter.CRASH_REPORT_FILE
            if c is None:
                f.unlink(missing_ok=True)
            else:
                f.write_text(c)
            bug_reporter.RUNNING_VERSION = running
            try:
                res = bug_reporter.read_crash_report()
            except Exception as e:  # '[1]'.get → AttributeError, caught inside
                res = f'raised {e!r}'
            reads.append({'running': running, 'content': c, 'result': res, 'exists_after': f.exists()})
    FakeDT.NOW = datetime(2026, 12, 7, 14, 3, 9, 123456)
    return writes, reads


def main():
    scenarios = [run_scenario(sc) for sc in SCENARIOS]
    graphs = graph_cases()
    urls = url_cases()
    routing = routing_cases()
    gh, ready = gh_cases()
    writes, reads = crash_cases()
    os.getuid = ORIG_GETUID
    OUT.write_text(json.dumps({
        'scenarios': scenarios, 'graphs': graphs, 'urls': urls, 'routing': routing,
        'gh': gh, 'gh_ready': ready, 'crash_writes': writes, 'crash_reads': reads,
        'now': FakeDT.NOW.isoformat(),
    }, indent=1, ensure_ascii=False) + '\n')
    shutil.rmtree(BASE, ignore_errors=True)
    print(f'wrote {OUT}')


if __name__ == '__main__':
    main()
