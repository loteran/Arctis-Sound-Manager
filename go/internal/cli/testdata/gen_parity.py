"""Writes parity.json: scripts/cli.py (asm-cli) run on a fake system.

Every case runs the real Python main() / functions with sys.argv, the
environment, subprocess.run, shutil.which, the D-Bus calls, pulsectl and
pyusb replaced by fakes, inside a temporary tree (temp HOME, fake sysfs,
fake /dev, fake udev rule directories). Nothing is run for real, nothing
reaches a device, nothing outside the temp tree is written. The Go test
rebuilds the same tree and fakes from the spec and must produce the same
bytes. Run from the repo root:

    python3 go/internal/cli/testdata/gen_parity.py
"""
import argparse
import base64
import contextlib
import functools
import hashlib
import io
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import traceback
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, 'src')
from arctis_sound_manager import (bug_reporter, channel_volumes,  # noqa: E402
                                  cli_tools, diagnose, init_system,
                                  status_report, udev_checker,
                                  usb_reenumerate)
from arctis_sound_manager.scripts import cli  # noqa: E402
import pulsectl  # noqa: E402
import usb.core  # noqa: E402

OUT = Path(__file__).with_name('parity.json')
VERSION = '9.9.9-parity'
SRC_DEVICES = str(Path('src/arctis_sound_manager/devices').resolve())
SRC_PKG = str(Path('src/arctis_sound_manager').resolve())
cli.project_version = lambda: VERSION
diagnose.project_version = lambda: VERSION

BASE = tempfile.mkdtemp(prefix='asm-cli-parity-')
ROOT = ''


# ── helpers ────────────────────────────────────────────────────────────────

def norm(s):
    if s is None:
        return None
    s = s.replace(ROOT, '@ROOT@') if ROOT else s
    s = s.replace(SRC_PKG, '@SRC@')
    s = re.sub(r'asm-udev-[A-Za-z0-9_]+\.sh', 'asm-udev-X.sh', s)
    s = re.sub(r'tmp[A-Za-z0-9_]+\.rules', 'tmpX.rules', s)
    return s


def new_root(name):
    global ROOT
    ROOT = os.path.join(BASE, name)
    os.makedirs(ROOT)
    return ROOT


def build_tree(spec):
    """spec: {'dirs': [...], 'files': {rel: text|{'b64':..}}, 'symlinks': {rel: target},
    'modes': {rel: int}} — written under ROOT."""
    for d in spec.get('dirs', []):
        os.makedirs(os.path.join(ROOT, d), exist_ok=True)
    for rel, content in spec.get('files', {}).items():
        p = os.path.join(ROOT, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        if isinstance(content, dict):
            Path(p).write_bytes(base64.b64decode(content['b64']))
        else:
            Path(p).write_text(content)
    for rel, target in spec.get('symlinks', {}).items():
        p = os.path.join(ROOT, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        os.symlink(target, p)
    # modes last, deepest first, so a read-only dir does not block its files
    for rel, mode in sorted(spec.get('modes', {}).items(), key=lambda kv: -kv[0].count('/')):
        os.chmod(os.path.join(ROOT, rel), mode)


def snapshot(skip=()):
    """Every regular file under ROOT: rel -> {'sha': ..., 'text': ..., 'mode': ...}."""
    out = {}
    for dirpath, dirnames, filenames in os.walk(ROOT):
        for f in filenames:
            p = os.path.join(dirpath, f)
            rel = os.path.relpath(p, ROOT)
            if any(rel.startswith(s) for s in skip) or os.path.islink(p):
                continue
            data = Path(p).read_bytes()
            entry = {'sha': hashlib.sha256(data).hexdigest(), 'mode': stat.S_IMODE(os.stat(p).st_mode)}
            if len(data) < 4000:
                entry['text'] = norm(data.decode('utf-8', 'replace'))
            out[norm(rel)] = entry
    return out


def restore_modes():
    for dirpath, dirnames, filenames in os.walk(ROOT):
        for d in dirnames:
            try:
                os.chmod(os.path.join(dirpath, d), 0o755)
            except OSError:
                pass


class Captured(Exception):
    def __init__(self, ns):
        self.ns = ns


def jsonable(v):
    if isinstance(v, Path):
        return str(v)
    if isinstance(v, list):
        return [jsonable(x) for x in v]
    return v


def run_main(argv, env, patches=(), capture_ns=False, tty_stdin=False, euid=None):
    """cli.main() as the asm-cli script runs it: (stdout, stderr, code, ns, exc_line)."""
    out, err = io.StringIO(), io.StringIO()
    saved = dict(os.environ)
    os.environ.clear()
    os.environ.update(env)
    sys.argv = ['asm-cli'] + list(argv)
    code, ns, exc_line = 0, None, None
    orig_parse = argparse.ArgumentParser.parse_args

    def cap(self, *a, **k):
        res = orig_parse(self, *a, **k)
        raise Captured({k2: jsonable(v) for k2, v in vars(res).items()})

    with contextlib.ExitStack() as st:
        for target, attr, value in patches:
            st.enter_context(mock.patch.object(target, attr, value))
        st.enter_context(mock.patch.object(cli, '_has_tty', lambda: tty_stdin))
        if euid is not None:
            st.enter_context(mock.patch('os.geteuid', lambda: euid))
        if capture_ns:
            st.enter_context(mock.patch.object(argparse.ArgumentParser, 'parse_args', cap))
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                try:
                    rv = cli.main()
                    code = 0 if rv is None else rv
                except SystemExit as e:
                    c = e.code
                    code = 0 if c is None else (c if isinstance(c, int) else 1)
                except Captured as c:
                    ns = c.ns
                except Exception as e:  # an uncaught exception: traceback, exit 1
                    code = 1
                    exc_line = traceback.format_exception_only(e)[-1].strip()
        finally:
            os.environ.clear()
            os.environ.update(saved)
    return out.getvalue(), err.getvalue(), code, ns, exc_line


# ── fake processes ─────────────────────────────────────────────────────────

def cmd_key(argv):
    a0 = os.path.basename(argv[0])
    if a0 == 'distrobox-host-exec':
        return 'host ' + argv[1]
    if a0 == 'udevadm':
        return 'udevadm ' + argv[1]
    return a0


class FakeProc:
    """subprocess.run replacement answering from `table` and recording calls."""

    def __init__(self, table=None, full=None):
        self.table = table or {}   # cmd_key -> rc | 'timeout' | 'notfound' | 'perm'
        self.full = full or {}     # ' '.join(argv) -> {'stdout','stderr','rc'} | {'exc': ...}
        self.calls = []

    def __call__(self, cmd, *a, check=False, timeout=None, capture_output=False, text=False, **kw):
        argv = [str(c) for c in cmd]
        script = None
        for x in argv:
            if x.endswith('.sh') and os.path.isfile(x):
                script = norm(Path(x).read_text())
        self.calls.append({'argv': [norm(x) for x in argv], 'timeout': timeout, 'script': script})
        full = self.full.get(' '.join(argv))
        if full is not None:
            ans = full.get('exc')
            if ans is None:
                so, se = full.get('stdout', ''), full.get('stderr', '')
                if not text:
                    so, se = so.encode(), se.encode()
                rc = full.get('rc', 0)
                if check and rc:
                    raise subprocess.CalledProcessError(rc, cmd)
                return subprocess.CompletedProcess(cmd, rc, so, se)
        else:
            ans = self.table.get(cmd_key(argv), 0)
        if ans == 'timeout':
            raise subprocess.TimeoutExpired(cmd, timeout)
        if ans == 'notfound':
            raise FileNotFoundError(2, 'No such file or directory', argv[0])
        if ans == 'perm':
            raise PermissionError(13, 'Permission denied')
        rc = ans
        if check and rc:
            raise subprocess.CalledProcessError(rc, cmd)
        so = '' if text else b''
        return subprocess.CompletedProcess(cmd, rc, so if capture_output else None, so if capture_output else None)


def fake_which(names):
    return lambda n, *a, **k: ('/usr/bin/' + n) if n in names else None


# ── fake pulsectl ──────────────────────────────────────────────────────────

class _Vol:
    def __init__(self, raws):
        self.values = [r / 65536 for r in raws]

    @property
    def value_flat(self):
        return sum(self.values) / len(self.values)


class _Sink:
    def __init__(self, d):
        self.index = d['index']
        self.name = d['name']
        self.description = d.get('description', '')
        self.proplist = {'node.name': d['node']} if d.get('node') else {}
        self.mute = 1 if d.get('mute') else 0
        self.volume = _Vol(d['raws'])


def fake_pulse_class(spec, calls):
    """spec: {'down': bool, 'sinks': [...], 'sources': [...]}."""

    class Pulse:
        def __init__(self, *a, **k):
            if spec.get('down'):
                raise pulsectl.PulseError('Failed to connect to pulseaudio server')

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def disconnect(self):
            pass

        def sink_list(self):
            return [_Sink(d) for d in spec.get('sinks', [])]

        def source_list(self):
            return [_Sink(d) for d in spec.get('sources', [])]

        def volume_get_all_chans(self, obj):
            return obj.volume.value_flat

        def volume_set_all_chans(self, obj, v):
            raw = str(min(99957, int(round(v * 65536))))
            calls.append(['set-sink-volume', str(obj.index)] + [raw] * len(obj.volume.values))

        def mute(self, obj, flag):
            calls.append(['set-sink-mute', str(obj.index), '1' if flag else '0'])

    return Pulse


def sink(index, node, raws, mute=False, name=None, description=''):
    return {'index': index, 'node': node, 'raws': raws, 'mute': mute,
            'name': name or (node or 'sink%d' % index), 'description': description}


# ── fake pyusb ─────────────────────────────────────────────────────────────

def descriptors(dev):
    """Raw sysfs `descriptors` bytes for a device spec."""
    out = struct.pack('<BBHBBBBHHHBBBB', 18, 1, 0x0200, 0, 0, 0, 64, dev['vendor'], dev['product'],
                      0x0100, 1, 2, 3, len(dev['configs']))
    for c in dev['configs']:
        body = b''
        for i in c['interfaces']:
            body += struct.pack('<BBBBBBBBB', 9, 4, i['num'], i['alt'], len(i['eps']), i['cls'], 0, 0, 0)
            if i['cls'] == 3:
                body += bytes([9, 0x21, 0x11, 0x01, 0, 1, 0x22, 0x40, 0])  # HID descriptor
            for e in i['eps']:
                body += struct.pack('<BBBBHB', 7, 5, e['addr'], e['attrs'], e['mps'], 1)
        nifs = len({i['num'] for i in c['interfaces']})
        out += struct.pack('<BBHBBBBB', 9, 2, 9 + len(body), nifs, c['value'], 0, 0x80, 50) + body
    return out


class _Obj:
    def __init__(self, items=(), **kw):
        self._items = list(items)
        self.__dict__.update(kw)

    def __iter__(self):
        return iter(self._items)


class FakeUSBDevice:
    def __init__(self, d, reset_errno=None, resets=None):
        self.spec = d
        self.idVendor = d['vendor']
        self.idProduct = d['product']
        self.bus = d['bus']
        self.address = d['address']
        name = d['name']
        self.port_numbers = tuple(int(p) for p in name.split('-', 1)[1].split('.')) if '-' in name else None
        self._langids = None
        self.reset_errno = reset_errno
        self.resets = resets

    @property
    def langids(self):
        return () if not self.spec.get('access', True) else (1033,)

    def _string(self, key):
        if not self.spec.get('access', True):
            raise usb.core.USBError('Access denied (insufficient permissions)', -3, 13)
        return self.spec.get(key)

    @property
    def manufacturer(self):
        return self._string('manufacturer')

    @property
    def product(self):
        return self._string('product_str')

    def __iter__(self):
        for c in self.spec['configs']:
            ifs = []
            for i in c['interfaces']:
                eps = [_Obj(bEndpointAddress=e['addr'], bmAttributes=e['attrs'], wMaxPacketSize=e['mps'])
                       for e in i['eps']]
                ifs.append(_Obj(eps, bInterfaceNumber=i['num'], bAlternateSetting=i['alt'],
                                bInterfaceClass=i['cls']))
            yield _Obj(ifs, bConfigurationValue=c['value'])

    def reset(self):
        if self.resets is not None:
            self.resets.append(self.spec['name'])
        if self.reset_errno is not None:
            msg = {13: 'Access denied (insufficient permissions)', 19: 'No such device (it may have been disconnected)',
                   16: 'Resource busy', 5: 'Input/Output Error'}[self.reset_errno]
            raise usb.core.USBError(msg, -1, self.reset_errno)


def usb_tree(devs):
    """Fake /sys/bus/usb/devices + /dev/bus/usb for device specs."""
    files, modes = {}, {}
    for d in devs:
        base = 'sys/' + d['name']
        files[base + '/descriptors'] = {'b64': base64.b64encode(descriptors(d)).decode()}
        files[base + '/busnum'] = '%d\n' % d['bus']
        files[base + '/devnum'] = '%d\n' % d['address']
        files[base + '/idVendor'] = '%04x\n' % d['vendor']
        if d.get('manufacturer') is not None:
            files[base + '/manufacturer'] = d['manufacturer'] + '\n'
        if d.get('product_str') is not None:
            files[base + '/product'] = d['product_str'] + '\n'
        files[base + '/authorized'] = '1\n'
        modes[base + '/authorized'] = 0o644 if d.get('auth_writable') else 0o444
        node = 'dev/%03d/%03d' % (d['bus'], d['address'])
        files[node] = ''
        modes[node] = 0o600 if d.get('access', True) else 0o000
    # an interface entry, which enumeration must skip
    files['sys/1-1:1.0/bInterfaceClass'] = '03\n'
    return {'files': files, 'modes': modes, 'dirs': ['sys', 'dev']}


def usb_order(devs):
    """libusb's order: the reverse of the sorted sysfs paths."""
    return sorted(devs, key=lambda d: os.path.join(ROOT, 'sys', d['name']), reverse=True)


def fake_find(devs, reset_errno=None, resets=None):
    objs = [FakeUSBDevice(d, reset_errno, resets) for d in usb_order(devs)]

    def find(find_all=False, idVendor=None, **kw):
        sel = [o for o in objs if idVendor is None or o.idVendor == idVendor]
        if find_all:
            return iter(sel)
        return sel[0] if sel else None
    return find


DEV_NOVA = {'name': '6-5.4', 'bus': 6, 'address': 30, 'vendor': 0x1038, 'product': 0x22a1,
            'manufacturer': 'SteelSeries', 'product_str': 'Arctis Nova 7',
            'configs': [{'value': 1, 'interfaces': [
                {'num': 0, 'alt': 0, 'cls': 1, 'eps': []},
                {'num': 1, 'alt': 0, 'cls': 1, 'eps': []},
                {'num': 1, 'alt': 1, 'cls': 1, 'eps': [{'addr': 0x01, 'attrs': 0x09, 'mps': 0x00c0}]},
                {'num': 3, 'alt': 0, 'cls': 3, 'eps': [{'addr': 0x84, 'attrs': 0x03, 'mps': 64}]},
                {'num': 4, 'alt': 0, 'cls': 3, 'eps': [{'addr': 0x85, 'attrs': 0x03, 'mps': 4},
                                                       {'addr': 0x05, 'attrs': 0x03, 'mps': 0x1040}]},
            ]}]}
DEV_KBD = {'name': '6-12.1.3', 'bus': 6, 'address': 15, 'vendor': 0x1038, 'product': 0x1614,
           'manufacturer': None, 'product_str': 'Apex Pro', 'access': False,
           'configs': [{'value': 1, 'interfaces': [
               {'num': 0, 'alt': 0, 'cls': 3, 'eps': [{'addr': 0x81, 'attrs': 0x03, 'mps': 8}]}]},
               {'value': 2, 'interfaces': [
                   {'num': 0, 'alt': 0, 'cls': 3, 'eps': [{'addr': 0x82, 'attrs': 0x02, 'mps': 512}]}]}]}
DEV_DONGLE = {'name': '1-2', 'bus': 1, 'address': 2, 'vendor': 0x1038, 'product': 0x12b3,
              'manufacturer': 'SteelSeries ', 'product_str': None,
              'configs': [{'value': 1, 'interfaces': [
                  {'num': 5, 'alt': 0, 'cls': 3, 'eps': [{'addr': 0x86, 'attrs': 0x00, 'mps': 64}]}]}]}
DEV_OTHER = {'name': '3-2', 'bus': 3, 'address': 2, 'vendor': 0x046d, 'product': 0x082c,
             'manufacturer': 'Logitech', 'product_str': 'Webcam',
             'configs': [{'value': 1, 'interfaces': [{'num': 0, 'alt': 0, 'cls': 14, 'eps': []}]}]}
DEV_HUB = {'name': 'usb7', 'bus': 7, 'address': 1, 'vendor': 0x1038, 'product': 0x0001,
           'manufacturer': 'Linux', 'product_str': 'hub', 'configs': []}


def base_env(**extra):
    env = {'PATH': '/usr/bin:/bin', 'HOME': os.path.join(ROOT, 'home'), 'COLUMNS': '80',
           'LANG': 'C.UTF-8', 'TERM': 'xterm'}
    env.update({k: v for k, v in extra.items() if v is not None})
    return env


cases = {}


# ── argument parsing / help / errors ───────────────────────────────────────

ARGV = [
    [], ['-h'], ['--help'], ['--he'], ['udev', '-h'], ['udev', 'write-rules', '-h'],
    ['udev', 'dump-rules', '--help'], ['udev', 'reload-rules', '-h'], ['desktop', '-h'],
    ['desktop', 'write', '-h'], ['desktop', 'remove', '-h'], ['tools', '-h'], ['tools', 'arctis-devices', '-h'],
    ['tools', 'read-hardware-eq', '-h'], ['tools', 'probe', '-h'], ['volume', '-h'], ['status', '-h'],
    ['usb', '-h'], ['usb', 'reset', '-h'], ['usb', 'reenumerate', '-h'], ['diagnose', '-h'],
    ['udev', 'write-rules'], ['udev', 'write-rules', '--rules-path', '/tmp//x/./y/', '--force', '--reload',
                              '--create-directories'],
    ['udev', 'write-rules', '--rules-path=rel/p'], ['udev', 'write-rules', '--rul', 'a'],
    ['udev', 'write-rules', '--create'], ['udev', 'write-rules', '--re'], ['udev', 'write-rules', '--r'],
    ['udev', 'write-rules', '--rules-path', ''], ['udev', 'write-rules', '--rules-path', '//net/x'],
    ['udev', 'dump-rules', '--uaccess', '--devices-dir', ''], ['udev', 'dump-rules', '--devices-dir'],
    ['tools', 'arctis-devices', '--vendor-id', '4152'], ['tools', 'arctis-devices', '--vendor-id', ' 4_152 '],
    ['tools', 'arctis-devices', '--vendor-id', '0x1038'], ['tools', 'arctis-devices', '--vendor-id', '-7'],
    ['usb', 'reset', '--vendor-id', '0x1038'], ['usb', 'reset', '--vendor-id', '0o10'],
    ['usb', 'reset', '--vendor-id', '010'], ['usb', 'reset', '--vendor-id', '-0x5'],
    ['usb', 'reset', '--vendor-id=0b101'], ['usb', 'reset', '--vendor-id', '0x_1f'],
    ['usb', 'reset', '--vendor-id', '00'], ['usb', 'reset', '--vendor-id', 'zz'],
    ['usb', 'reenumerate', '--vendor-id', '4152'], ['usb', 'reset', '--vendor-id'],
    ['volume'], ['volume', 'game', '+5'], ['volume', 'game', '-5', 'chat', '-10'], ['volume', '--list'],
    ['volume', 'game', '--list', '+5'], ['volume', '--', '-h'], ['volume', 'game', '-5', '--', '--list'],
    ['volume', '-l'], ['volume', 'game', '-x'], ['volume', '--list=1'], ['volume', 'a b', '-5.5'],
    ['status', '--json'], ['status', '--js'], ['status', '-j'], ['status', '--json', 'x'],
    ['diagnose', '-o', 'f.txt'], ['diagnose', '-of.txt'], ['diagnose', '--output=f'], ['diagnose', '-o'],
    ['diagnose', '-o=x'], ['diagnose', '-ohelp'], ['diagnose', '--out', 'z'],
    ['tools', 'probe'], ['tools', 'probe', '--output', 'x'], ['tools', 'probe', '--out', 'y'],
    ['tools', 'read-hardware-eq', '--json', '--json'],
    ['tools', 'arctis-devices', '--vendor-id', '1', '--vendor-id', '2'],
    ['udev'], ['bogus'], ['udev', 'bogus'], ['--bogus'], ['-x'], ['udev', 'write-rules', '--bogus'],
    ['udev', 'write-rules', 'extra'], ['udev', 'write-rules', '--force=1'], ['-h', 'udev'], ['udev', '-h', 'x'],
    ['udev', '--', 'write-rules'], ['--', 'udev', 'dump-rules'], ['usb'], ['desktop', 'write', 'x'],
    ['desktop'], ['tools'], ['tools', 'probe', '-h', '--bogus'], ['--bogus', 'status'],
    ['status', '--bogus', '--json'], ['-', 'status'], ['status', '-'], ['diagnose', '-o', '-x'],
]


def argparse_cases():
    out = []
    new_root('argparse')
    variants = [{'COLUMNS': '80'}]
    for i, argv in enumerate(ARGV):
        envs = [{'COLUMNS': '80'}]
        if '-h' in argv or '--help' in argv or not argv or argv[0] in ('udev', 'bogus') and len(argv) < 3:
            envs += [{'COLUMNS': '40'}, {'COLUMNS': '120'}, {'COLUMNS': '20'}, {'COLUMNS': '1'},
                     {'COLUMNS': '57'}, {'COLUMNS': 'x'}]
        if i % 4 == 0 or argv in (['-h'], ['volume', '-h'], ['bogus'], [], ['udev', 'write-rules', '--re']):
            envs += [{'COLUMNS': '80', 'FORCE_COLOR': '1'}, {'COLUMNS': '33', 'PYTHON_COLORS': '1'},
                     {'COLUMNS': '80', 'FORCE_COLOR': '1', 'NO_COLOR': '1'},
                     {'COLUMNS': '80', 'FORCE_COLOR': '1', 'PYTHON_COLORS': '0'}]
        for e in envs:
            env = base_env()
            env.pop('COLUMNS')
            env.update(e)
            so, se, code, ns, exc = run_main(argv, env, capture_ns=True)
            out.append({'argv': argv, 'env': env, 'stdout': norm(so), 'stderr': norm(se), 'code': code,
                        'ns': ns, 'exc': exc})
    del variants
    return out


cases['argparse'] = argparse_cases()


# ── udev dump-rules ────────────────────────────────────────────────────────

DEVICE_TREE = {
    'dirs': ['devA', 'devB', 'empty'],
    'files': {
        'devA/a.yaml': 'device:\n  name: Arctis X\n  vendor_id: 0x1038\n  product_ids: [0x12b3, 0x12b6]\n',
        'devA/b.yaml': 'device:\n  name: Generic\n  generic: true\n',
        'devA/c.yaml': ('device:\n  name: Dup\n  vendor_id: 4152\n  product_ids:\n    - 1\n    - 2\n'
                        '  charging_case:\n    product_ids: [3, 1]\n'),
        'devA/.hidden.yaml': 'device:\n  name: Hidden\n  vendor_id: 0x1038\n  product_ids: [0x7777]\n',
        'devB/a.yaml': 'device:\n  name: Arctis X\n  vendor_id: 0x1038\n  product_ids: [0x12b6, 0x2298]\n',
        'devB/z.yaml': ('device:\n  name: Other\n  vendor_id: 0x1038\n  product_ids: [0xffff]\n'
                        '  charging_case: null\n  generic: false\n'),
        'devB/n.yaml': 'device:\n  name: 42\n  vendor_id: 0x046d\n  product_ids: [0x0a8c, 0x10000]\n',
        'devB/notyaml.txt': 'device: {}\n',
    },
    'symlinks': {'devB/link.yaml': '../devA/c.yaml'},
}


def dump_rules_cases():
    out = []
    root = new_root('dump')
    build_tree(DEVICE_TREE)
    dirs = [os.path.join(root, 'devA'), os.path.join(root, 'missing'), os.path.join(root, 'devB')]
    for argv in (['udev', 'dump-rules'], ['udev', 'dump-rules', '--uaccess'],
                 ['udev', 'dump-rules', '--devices-dir', os.path.join(root, 'devB')],
                 ['udev', 'dump-rules', '--uaccess', '--devices-dir', os.path.join(root, 'empty')],
                 ['udev', 'dump-rules', '--devices-dir', SRC_DEVICES],
                 ['udev', 'dump-rules', '--uaccess', '--devices-dir', SRC_DEVICES]):
        so, se, code, _, exc = run_main(argv, base_env(), patches=[(cli, 'DEVICES_CONFIG_FOLDER', [Path(d) for d in dirs])])
        out.append({'argv': [norm(a) for a in argv], 'dirs': [norm(d) for d in dirs], 'stdout': norm(so),
                    'stderr': norm(se), 'code': code, 'exc': exc})
    return {'tree': DEVICE_TREE, 'cases': out}


cases['dump_rules'] = dump_rules_cases()


# ── udev write-rules / reload-rules ────────────────────────────────────────

SMALL_DEVICES = {'devices/a.yaml': 'device:\n  name: Arctis X\n  vendor_id: 0x1038\n  product_ids: [0x12b3]\n'}

UDEV_SCENARIOS = [
    # name, argv (with @ROOT@), extra tree, env, tty, euid, which, table
    ('write_ok', ['udev', 'write-rules', '--rules-path', '@ROOT@/etc/rules.d/91-steelseries-arctis.rules'],
     {}, {}, False, None, [], {}),
    ('write_default_path', ['udev', 'write-rules'], {}, {}, False, None, [], {}),
    ('write_exists', ['udev', 'write-rules', '--rules-path', '@ROOT@/etc/rules.d/x.rules'],
     {'files': {'etc/rules.d/x.rules': 'old\n'}}, {}, False, None, [], {}),
    ('write_exists_force', ['udev', 'write-rules', '--force', '--rules-path', '@ROOT@/etc/rules.d/x.rules'],
     {'files': {'etc/rules.d/x.rules': 'old\n'}}, {}, False, None, [], {}),
    ('write_dir', ['udev', 'write-rules', '--rules-path', '@ROOT@/etc/rules.d'], {}, {}, False, None, [], {}),
    ('write_no_parent', ['udev', 'write-rules', '--rules-path', '@ROOT@/nope/deeper/x.rules'],
     {}, {}, False, None, [], {}),
    ('write_create_dirs', ['udev', 'write-rules', '--create-directories', '--rules-path',
                           '@ROOT@/nope/deeper/x.rules'], {}, {}, False, None, [], {}),
    ('write_sudo_tty', ['udev', 'write-rules', '--rules-path', '@ROOT@/ro/x.rules'],
     {}, {}, True, None, ['sudo', 'pkexec'], {}),
    ('write_sudo_reload_kde', ['udev', 'write-rules', '--reload', '--rules-path', '@ROOT@/ro/x.rules'],
     {}, {'DISPLAY': ':0', 'XDG_CURRENT_DESKTOP': 'KDE'}, False, None, ['kdesudo', 'pkexec', 'sudo'],
     {'kdesudo': 1, 'pkexec': 0}),
    ('write_sudo_lxqt_all_fail', ['udev', 'write-rules', '--rules-path', '@ROOT@/ro/x.rules'],
     {}, {'WAYLAND_DISPLAY': 'wayland-0', 'XDG_CURRENT_DESKTOP': 'LXQt'}, False, None,
     ['lxqt-sudo', 'pkexec'], {'lxqt-sudo': 126, 'pkexec': 127}),
    ('write_sudo_headless_none', ['udev', 'write-rules', '--rules-path', '@ROOT@/ro/x.rules'],
     {}, {}, False, None, [], {}),
    ('write_sudo_notfound', ['udev', 'write-rules', '--rules-path', '@ROOT@/ro/x.rules'],
     {}, {}, True, None, ['sudo'], {'sudo': 'notfound'}),
    ('write_ro_existing', ['udev', 'write-rules', '--rules-path', '@ROOT@/ro/old.rules'],
     {}, {}, True, None, ['sudo'], {}),
    ('write_reload_user', ['udev', 'write-rules', '--reload', '--rules-path', '@ROOT@/etc/rules.d/x.rules'],
     {}, {}, True, None, ['sudo'], {}),
    ('write_reload_root', ['udev', 'write-rules', '--reload', '--rules-path', '@ROOT@/etc/rules.d/x.rules'],
     {}, {}, False, 0, [], {}),
    ('reload_root_timeout', ['udev', 'reload-rules'], {}, {}, False, 0, [], {'udevadm control': 'timeout'}),
    ('reload_root_fail', ['udev', 'reload-rules'], {}, {}, False, 0, [], {'udevadm trigger': 2}),
    ('reload_user', ['udev', 'reload-rules'], {}, {}, False, None, ['sudo'], {}),
    ('reload_user_sudo_fail', ['udev', 'reload-rules'], {}, {'DISPLAY': ':1'}, True, None, ['sudo', 'pkexec'],
     {'sudo': 1, 'pkexec': 2}),
    ('container_no_host', ['udev', 'write-rules', '--rules-path', '@ROOT@/etc/rules.d/x.rules'],
     {}, {'CONTAINER_ID': 'box'}, False, None, [], {}),
    ('container_flatpak_no_host', ['udev', 'write-rules'], {}, {'FLATPAK_ID': 'x.y'}, False, None, [], {}),
    ('container_exists', ['udev', 'write-rules', '--rules-path', '@ROOT@/etc/rules.d/x.rules'],
     {}, {'container': 'distrobox'}, False, None, ['distrobox-host-exec'], {'host test': 0}),
    ('container_install_ok', ['udev', 'write-rules', '--rules-path', '@ROOT@/etc/rules.d/x.rules'],
     {}, {'CONTAINER_ID': 'box'}, False, None, ['distrobox-host-exec'],
     {'host test': 1, 'host sudo': 1, 'host pkexec': 0}),
    ('container_reload_fail', ['udev', 'write-rules', '--reload', '--rules-path', '@ROOT@/etc/rules.d/x.rules'],
     {}, {'DISTROBOX_ENTER_PATH': '/usr/bin/distrobox-enter'}, False, None, ['distrobox-host-exec'],
     {'host test': 'timeout', 'host sudo': 'timeout', 'host pkexec': 3}),
    ('container_force_notfound', ['udev', 'write-rules', '--force', '--rules-path', '@ROOT@/etc/rules.d/x.rules'],
     {}, {'CONTAINER_ID': 'box'}, False, None, ['distrobox-host-exec'],
     {'host sudo': 'notfound', 'host pkexec': 0}),
    ('container_stage_fail', ['udev', 'write-rules', '--rules-path', '@ROOT@/etc/rules.d/x.rules'],
     {'files': {'home/.cache': 'not a dir'}}, {'CONTAINER_ID': 'box'}, False, None, ['distrobox-host-exec'],
     {'host test': 1}),
    ('container_reload_no_host', ['udev', 'reload-rules'], {}, {'CONTAINER_ID': 'box'}, False, None, [], {}),
    ('container_reload_ok', ['udev', 'reload-rules'], {}, {'CONTAINER_ID': 'box'}, False, None,
     ['distrobox-host-exec'], {}),
    ('container_reload_fail2', ['udev', 'reload-rules'], {}, {'container': 'podman'}, False, None,
     ['distrobox-host-exec'], {'host sudo': 1, 'host pkexec': 1}),
    ('container_reload_stage_fail', ['udev', 'reload-rules'], {'files': {'home/.cache': 'x'}},
     {'CONTAINER_ID': 'box'}, False, None, ['distrobox-host-exec'], {}),
    ('no_valid_path', ['udev', 'write-rules'], {'files': {'etc/rules.d': 'file'}}, {}, False, None, [], {}),
]


def udev_cases():
    out = []
    for name, argv, extra, env_extra, tty, euid, which, table in UDEV_SCENARIOS:
        root = new_root('udev_' + name)
        tree = {'dirs': ['etc/rules.d', 'ro', 'home', 'tmp'] if name != 'no_valid_path' else ['ro', 'home', 'tmp'],
                'files': dict(SMALL_DEVICES), 'modes': {}}
        if name == 'write_ro_existing':
            tree['files']['ro/old.rules'] = 'old\n'
            tree['modes']['ro/old.rules'] = 0o444
        tree['files'].update(extra.get('files', {}))
        tree['modes']['ro'] = 0o555
        build_tree(tree)
        rules_paths = [os.path.join(root, 'nope', '91-steelseries-arctis.rules'),
                       os.path.join(root, 'etc', 'rules.d', '91-steelseries-arctis.rules')]
        proc = FakeProc(table)
        tempfile.tempdir = os.path.join(root, 'tmp')
        try:
            so, se, code, _, exc = run_main(
                [a.replace('@ROOT@', root) for a in argv], base_env(**env_extra),
                patches=[(cli, 'DEVICES_CONFIG_FOLDER', [Path(root) / 'devices']),
                         (cli, 'UDEV_RULES_PATHS', rules_paths),
                         (cli, '_HOST_STAGE_DIR', Path(root) / 'home' / '.cache' / 'arctis-sound-manager'),
                         (subprocess, 'run', proc), (shutil, 'which', fake_which(which))],
                tty_stdin=tty, euid=euid)
        finally:
            tempfile.tempdir = None
            restore_modes()
        out.append({'name': name, 'tree': tree, 'argv': argv, 'env': base_env(**env_extra), 'tty': tty,
                    'euid': euid, 'which': which, 'table': table, 'rules_paths': [norm(p) for p in rules_paths],
                    'stdout': norm(so), 'stderr': norm(se), 'code': code, 'exc': exc, 'calls': proc.calls,
                    'files': snapshot(skip=('devices',))})
    return out


cases['udev'] = udev_cases()


# ── desktop write / remove ─────────────────────────────────────────────────

DESKTOP_SCENARIOS = [
    ('write_systemd', ['desktop', 'write'], 'systemd', ['asm-gui', 'asm-daemon'], {}, {}, {}),
    ('write_systemd_nothing', ['desktop', 'write'], 'systemd', [], {}, {}, {}),
    ('write_systray_legacy', ['desktop', 'write'], 'unknown', ['asm-daemon'],
     {'home/.local/share/applications/ArctisManagerSystray.desktop': 'x'}, {}, {}),
    ('write_dinit', ['desktop', 'write'], 'dinit', ['asm-gui'],
     {'home/.xprofile': '#!/bin/sh\n# arctis-sound-manager-autostart\n"/x" --systray &\nother\n'},
     {'XDG_CURRENT_DESKTOP': 'KDE'}, {}),
    ('write_dinit_no_consumer', ['desktop', 'write'], 'dinit', [],
     {'home/.xprofile': '# arctis-sound-manager-autostart\nline\nkeep\n'}, {}, {}),
    ('write_no_xdg_mime', ['desktop', 'write'], 'systemd', ['asm-gui'], {}, {}, {'xdg-mime': 'notfound'}),
    ('write_no_update_db', ['desktop', 'write'], 'systemd', [], {}, {}, {'update-desktop-database': 'notfound'}),
    ('remove_systemd', ['desktop', 'remove'], 'systemd', [],
     {'home/.local/share/icons/arctis-manager.svg': 'i', 'home/.local/share/applications/ArctisManager.desktop': 'd',
      'home/.local/share/applications/ArctisManagerSystray.desktop': 's',
      'home/.config/systemd/user/arctis-gui.service': 'g', 'home/.config/systemd/user/arctis-manager.service': 'm',
      'home/.config/dinit.d/arctis-manager': 'dn',
      'home/.config/autostart/arctis-gui-autostart.desktop': 'a'}, {}, {}),
    ('remove_dinit', ['desktop', 'remove'], 'dinit', [],
     {'home/.local/share/icons/arctis-manager.svg': 'i', 'home/.config/dinit.d/arctis-manager': 'dn',
      'home/.config/autostart/arctis-gui-autostart.desktop': 'a'}, {}, {}),
    ('remove_nothing', ['desktop', 'remove'], 'dinit', [], {}, {}, {}),
]


def desktop_cases():
    out = []
    for name, argv, init, which, files, env_extra, table in DESKTOP_SCENARIOS:
        root = new_root('desk_' + name)
        tree = {'dirs': ['home'], 'files': dict(files)}
        build_tree(tree)
        home = Path(root) / 'home'
        proc = FakeProc(table)
        apps = home / '.local' / 'share' / 'applications'
        sysd = home / '.config' / 'systemd' / 'user'
        patches = [
            (cli, 'ICONS_PATH', home / '.local' / 'share' / 'icons'),
            (cli, 'ICON_PATH', home / '.local' / 'share' / 'icons' / 'arctis-manager.svg'),
            (cli, 'APPLICATIONS_PATH', apps), (cli, 'DESKTOP_WINDOW_PATH', apps / 'ArctisManager.desktop'),
            (cli, 'DESKTOP_SYSTRAY_PATH', apps / 'ArctisManagerSystray.desktop'),
            (cli, 'SYSTEMD_USER_DIR', sysd), (cli, 'SERVICE_PATH', sysd / 'arctis-manager.service'),
            (cli, 'GUI_SERVICE_PATH', sysd / 'arctis-gui.service'),
            (init_system, 'detect_init', lambda: init),
            (init_system, 'HOME_DINIT_SERVICE_FOLDER', home / '.config' / 'dinit.d'),
            (init_system, 'XDG_AUTOSTART_DIR', home / '.config' / 'autostart'),
            (init_system, '_XDG_GUI_AUTOSTART', home / '.config' / 'autostart' / 'arctis-gui-autostart.desktop'),
            (init_system, '_XPROFILE_PATH', home / '.xprofile'),
            (subprocess, 'run', proc), (shutil, 'which', fake_which(which)),
        ]
        so, se, code, _, exc = run_main(argv, base_env(**env_extra), patches=patches)
        out.append({'name': name, 'tree': tree, 'argv': argv, 'init': init, 'which': which, 'table': table,
                    'env': base_env(**env_extra), 'stdout': norm(so), 'code': code, 'exc': exc,
                    'calls': proc.calls, 'files': snapshot()})
    return out


cases['desktop'] = desktop_cases()


# ── tools read-hardware-eq / probe ─────────────────────────────────────────

HW_EQ = [
    {'ok': True, 'connection_type': 0, 'bands': [
        {'frequency': 32, 'gain_db': -3.5, 'q': 0.707, 'filter_type': 'peaking'},
        {'frequency': 16000, 'gain_db': 12, 'q': 1, 'filter_type': 'high_shelf'},
        {'frequency': 1000.5, 'gain_db': -0.04, 'q': 2.345, 'filter_type': 3},
        {'frequency': 'x', 'gain_db': 0.05, 'q': 0.125, 'filter_type': None}],
     'name': "Bob's \"EQ\"", 'preset_type': 1, 'bands_raw': '32 00 01 aa', 'name_raw': ''},
    {'ok': True, 'connection_type': 3, 'bands': None, 'bands_error': 'timeout', 'name': None},
    {'ok': True, 'bands': [], 'name': 'é名', 'name_error': 'x', 'bands_raw': [1, 2]},
    {'ok': True, 'connection_type': True, 'bands': None, 'name': 'n', 'preset_type': None, 'name_raw': 'ff 00'},
    {'ok': False, 'error': 'unsupported'}, {'ok': False, 'error': 'no_device'},
    {'ok': False, 'error': 'dbus_timeout (is asm-daemon running?)'}, {'ok': False}, {},
    {'ok': 0, 'error': 42},
]

PROBE = [
    {'ok': True, 'device': 'Arctis Nova 7', 'replies': [
        {'name': 'battery', 'sent': '06 b0', 'frames': ['b0 03 04 00', 'ff 00'],
         'fields': {'level': 2, 'status': [3, 1], 'wide': [1, 2], 'beyond': [10, 1]}},
        {'name': 'name_query', 'sent': '06 20', 'frames': ['06 20 41 72 63 74 69 73 00 7a'],
         'fields': {'name': [1, 8]}},
        {'name': 'eq', 'sent': '06 32', 'frames': ['32 00 20 00 03 e2 bc 02'],
         'fields': {'eq_band_1': [2, 6], 'raw_eq_band': [1, 1]}},
        {'name': 'no_layout', 'sent': '06 33', 'frames': ['aa ' * 40, 'bb', 'cc', 'dd']},
        {'name': 'unmatched', 'sent': '06 34', 'frames': ['01 02 03'], 'fields': {'x': 1}},
        {'name': 'feature', 'sent': '00 40', 'feature': '40 01 02', 'frames': [], 'fields': {'a': 1, 'b': [-1, 1]}},
        {'name': 'empty_fields', 'sent': '06 35', 'frames': ['35 00'], 'fields': {}},
        {'name': 'nothing', 'sent': '06 36', 'frames': []},
    ]},
    {'ok': True, 'device': 'Quiet', 'replies': [{'name': 'a', 'sent': '06 b0', 'frames': []},
                                               {'name': 'b', 'sent': '06 b1', 'frames': None}]},
    {'ok': True, 'device': None, 'replies': []},
    {'ok': False, 'error': 'no_device'}, {'ok': False},
]


def dbus_cases():
    out = []
    root = new_root('dbus')
    os.makedirs(os.path.join(root, 'home'))
    for res in HW_EQ:
        for js in (False, True):
            body = json.dumps(res)
            calls = []

            def fake_call(member, timeout, body=body, calls=calls):
                calls.append([member, timeout])
                return json.loads(body)
            argv = ['tools', 'read-hardware-eq'] + (['--json'] if js else [])
            so, se, code, _, exc = run_main(argv, base_env(), patches=[(cli_tools, '_call_json_method', fake_call)])
            out.append({'argv': argv, 'body': body, 'stdout': norm(so), 'stderr': norm(se), 'code': code, 'exc': exc,
                        'calls': calls, 'files': {}})
    for i, res in enumerate(PROBE):
        body = json.dumps(res)
        calls = []

        def fake_call(member, timeout, body=body, calls=calls):
            calls.append([member, timeout])
            return json.loads(body)
        argv = ['tools', 'probe', '--output', os.path.join(root, 'probe%d.json' % i)] if i else ['tools', 'probe']
        so, se, code, _, exc = run_main(argv, base_env(), patches=[(cli_tools, '_call_json_method', fake_call)])
        out.append({'argv': [norm(a) for a in argv], 'body': body, 'stdout': norm(so), 'stderr': norm(se),
                    'code': code, 'exc': exc, 'calls': calls, 'files': snapshot()})
        for f in Path(root).glob('probe*.json'):
            f.unlink()
        (Path(root) / 'home' / 'asm-probe.json').unlink(missing_ok=True)
    return out


cases['dbus'] = dbus_cases()


# ── status / volume ────────────────────────────────────────────────────────

GOOD_STATUS = {
    'headset': {'headset_power_status': {'value': 'offline', 'type': 'x'},
                'headset_battery_charge': {'value': 44}, 'skip': 'str', 'nested': {'novalue': 1}},
    'misc': {'mic_status': {'value': 'muted'}, 'list': {'value': [1, 'a', None]}, 'f': {'value': 1.5},
             'b': {'value': True}, 'n': {'value': None}, 'mix': {'value': {'a': 1}}, 'u': {'value': 'é'}},
    'notdict': 5,
}
SINKS = [sink(1, 'Arctis_Game', [32768, 32769]), sink(2, 'Arctis_Media', [65536], mute=True),
         sink(3, 'other', [10]), sink(4, None, [5])]

STATUS_SCENARIOS = [
    ('down', None, None, {'sinks': SINKS}),
    ('down_pulse_down', None, None, {'down': True}),
    ('no_settings', GOOD_STATUS, None, {'sinks': SINKS}),
    ('full', GOOD_STATUS, {'device_name': 'Arctis Nova 7', 'vendor_id': '0x1038', 'product_id': 8865},
     {'sinks': SINKS + [sink(9, 'Arctis_Aux', [0]), sink(10, 'Arctis_Chat', [6554])]}),
    ('empty_name', {'a': {'headset_power_status': {'value': 'cable_charging'}}}, {'device_name': ''},
     {'down': True}),
    ('no_vendor', {}, {'device_name': 'X'}, {'sinks': []}),
    ('weird_power', {'a': {'headset_power_status': {'value': 'standby'}}, 'b': {'headset_power_status':
                                                                              {'value': 'on'}}},
     [], {'sinks': [sink(1, 'Arctis_Game', [99957, 0, 3])]}),
]


def status_cases():
    out = []
    new_root('status')
    for name, st, settings, pulse in STATUS_SCENARIOS:
        for js in (False, True):
            def fake_daemon(path, iface, member, timeout, st=st, settings=settings):
                v = st if member == 'GetStatus' else settings
                return None if v is None else json.loads(json.dumps(v))
            pcalls = []
            argv = ['status'] + (['--json'] if js else [])
            so, se, code, _, exc = run_main(argv, base_env(), patches=[
                (status_report, '_call_daemon', fake_daemon), (pulsectl, 'Pulse', fake_pulse_class(pulse, pcalls))])
            out.append({'name': name, 'argv': argv, 'status': None if st is None else json.dumps(st),
                        'settings': None if settings is None else json.dumps(settings), 'pulse': pulse,
                        'stdout': norm(so), 'stderr': norm(se), 'code': code, 'exc': exc})
    return out


cases['status'] = status_cases()

VOL_SINKS = [sink(1, 'Arctis_Game', [32768, 32768]), sink(2, 'Arctis_Media', [65536], mute=True),
             sink(5, 'Arctis_Chat', [13107, 13108, 13107])]

VOLUME_SCENARIOS = [
    ('list', ['--list'], {'sinks': VOL_SINKS}, None),
    ('list_absent_saved', ['--list'], {'sinks': [sink(1, 'Arctis_Game', [6553])]},
     '{"Arctis_Chat": 40.9, "Arctis_Media": true, "x": "no", "Arctis_Aux": 7}'),
    ('list_absent_bad', ['--list'], {'sinks': []}, '[1, 2]'),
    ('list_nothing', ['--list'], {'sinks': [sink(7, 'Arctis_Aux', [100])]}, 'not json'),
    ('list_down', ['--list'], {'down': True}, None),
    ('apply', ['game', '+5', 'GAME', '-60', 'chat', '150', 'media', 'mute', 'Media', 'toggle', 'aux', '5',
               'foo', '5', 'game', '+1000', 'game', 'abc', 'chat', '007', 'chat', '+0'],
     {'sinks': VOL_SINKS}, '{"Arctis_Chat": 12, "keep": 1}'),
    ('apply_new_file', ['media', '-1', 'chat', 'unmute'], {'sinks': VOL_SINKS}, None),
    ('odd', ['game'], {'sinks': VOL_SINKS}, None),
    ('none', [], {'sinks': VOL_SINKS}, None),
    ('apply_down', ['game', '+5'], {'down': True}, None),
    ('unknown_only', ['x', 'mute'], {'down': True}, None),
    ('saved_nan', ['--list'], {'sinks': []}, '{"Arctis_Chat": NaN}'),
    ('saved_inf', ['game', '+1'], {'sinks': VOL_SINKS}, '{"Arctis_Chat": -Infinity}'),
    ('saved_floats', ['game', '+1'], {'sinks': VOL_SINKS},
     '{"Arctis_Chat": 40.9, "Arctis_Game": -3.5, "b": false, "Arctis_Media": 1e400, "x": [1]}'),
    ('saved_bad_json', ['chat', 'mute'], {'sinks': VOL_SINKS}, '{"Arctis_Chat": 40,\n}'),
    ('saved_is_dir', ['chat', '-1'], {'sinks': VOL_SINKS}, 'DIR'),
    ('config_is_file', ['chat', '-1'], {'sinks': VOL_SINKS}, 'PARENTFILE'),
]


def volume_cases():
    out = []
    for name, args, pulse, saved in VOLUME_SCENARIOS:
        root = new_root('vol_' + name)
        tree = {'dirs': ['home'], 'files': {}}
        if saved == 'DIR':
            tree['dirs'].append('home/.config/arctis_manager/channel_volumes.json')
        elif saved == 'PARENTFILE':
            tree['files']['home/.config/arctis_manager'] = 'x'
        elif saved is not None:
            tree['files']['home/.config/arctis_manager/channel_volumes.json'] = saved
        build_tree(tree)
        pcalls = []
        argv = ['volume'] + args
        so, se, code, _, exc = run_main(argv, base_env(), patches=[
            (channel_volumes, 'CHANNEL_VOLUMES_FILE',
             Path(root) / 'home' / '.config' / 'arctis_manager' / 'channel_volumes.json'),
            (pulsectl, 'Pulse', fake_pulse_class(pulse, pcalls))])
        out.append({'name': name, 'argv': argv, 'tree': tree, 'pulse': pulse, 'stdout': norm(so), 'stderr': norm(se),
                    'code': code, 'exc': exc, 'calls': pcalls, 'files': snapshot()})
    return out


cases['volume'] = volume_cases()


# ── tools arctis-devices / usb reset / usb reenumerate ─────────────────────

USB_SCENARIOS = [
    ('devices', ['tools', 'arctis-devices'], [DEV_NOVA, DEV_KBD, DEV_DONGLE, DEV_OTHER], None),
    ('devices_other_vendor', ['tools', 'arctis-devices', '--vendor-id', str(0x046d)],
     [DEV_NOVA, DEV_OTHER], None),
    ('devices_none', ['tools', 'arctis-devices'], [DEV_OTHER], None),
    ('reset_none', ['usb', 'reset'], [DEV_OTHER], None),
    ('reset_ok', ['usb', 'reset'], [DEV_NOVA, DEV_DONGLE], None),
    ('reset_eacces', ['usb', 'reset', '--vendor-id', '0x1038'], [DEV_NOVA], 13),
    ('reset_enodev', ['usb', 'reset'], [DEV_DONGLE], 19),
    ('reset_ebusy', ['usb', 'reset'], [DEV_KBD], 16),
    ('reset_eio_other', ['usb', 'reset', '--vendor-id', '0x46d'], [DEV_OTHER, DEV_NOVA], 5),
    ('reenum_none', ['usb', 'reenumerate'], [], None),
    ('reenum_hub', ['usb', 'reenumerate'], [DEV_HUB], None),
    ('reenum_ro', ['usb', 'reenumerate'], [DEV_NOVA], None),
    ('reenum_ok', ['usb', 'reenumerate'], [dict(DEV_NOVA, auth_writable=True)], None),
]


_ORIG_SYSFS_DIR = usb_reenumerate.sysfs_device_dir


def usb_cases():
    out = []
    for name, argv, devs, errno in USB_SCENARIOS:
        root = new_root('usb_' + name)
        tree = usb_tree(devs)
        tree['dirs'] += ['home']
        build_tree(tree)
        resets, sleeps = [], []
        sysdir = Path(root) / 'sys'
        so, se, code, _, exc = run_main(argv, base_env(), patches=[
            (usb.core, 'find', fake_find(devs, errno, resets)),
            (usb_reenumerate, 'sysfs_device_dir', functools.partial(_ORIG_SYSFS_DIR, sys_root=sysdir)),
            (usb_reenumerate.time, 'sleep', lambda s: sleeps.append(s))])
        restore_modes()
        out.append({'name': name, 'argv': argv, 'tree': tree, 'reset_errno': errno, 'stdout': norm(so),
                    'stderr': norm(se), 'code': code, 'exc': exc, 'resets': resets, 'sleeps': sleeps,
                    'files': snapshot(skip=('dev',))})
    return out


cases['usb'] = usb_cases()


# ── diagnose ───────────────────────────────────────────────────────────────

PW_DUMP = [
    {'id': 31, 'type': 'PipeWire:Interface:Node', 'info': {'props': {
        'node.name': 'alsa_output.usb-SteelSeries_Arctis_Nova_7-00.analog-stereo', 'media.class': 'Audio/Sink',
        'node.description': 'Arctis Nova 7 Analog Stereo', 'object.serial': 50}, 'state': 'running'}},
    {'id': 40, 'type': 'PipeWire:Interface:Device', 'info': {'props': {
        'device.name': 'alsa_card.usb-SteelSeries', 'device.description': 'SteelSeries Arctis',
        'device.vendor.id': '0x1038'}}},
    {'id': 41, 'type': 'PipeWire:Interface:Node', 'info': {'props': {
        'node.name': 'Arctis_Game', 'media.class': 'Audio/Sink', 'node.description': 'Gâme',
        'client.id': 77}, 'state': 'idle'}},
    {'id': 77, 'type': 'PipeWire:Interface:Client', 'info': {'props': {
        'application.name': 'pw-loopback', 'pipewire.access': 'unrestricted', 'pipewire.sec.pid': 12}}},
    {'id': 50, 'type': 'PipeWire:Interface:Link', 'info': {'output-node-id': 31, 'input-node-id': 41,
                                                           'state': 'active'}},
    {'id': 60, 'type': 'Unrelated', 'info': None},
    {'id': 61, 'info': {'props': {'node.name': 'arctis-thing'}}},
]
PACTL_SINKS = ('Sink #1\n\tName: alsa_output.pci\n\tDescription: Built-in\n'
               'Sink #2\n\tName: alsa_output.usb-SteelSeries_Arctis\n\tvendor.id = "1038"\n'
               'Sink #3\n\tName: Arctis_Game\n')

DIAG_FULL = {
    'lsusb -d 1038:': {'stdout': 'Bus 006 Device 030: ID 1038:22a1 SteelSeries ApS Arctis Nova 7\n'},
    'cat /etc/os-release': {'stdout': 'NAME="Arch Linux"\nID=arch\n'},
    'systemctl --user is-active pipewire': {'stdout': 'active\n'},
    'systemctl --user is-active pipewire-pulse': {'stdout': 'active\n', 'stderr': 'warn\n'},
    'systemctl --user is-active wireplumber': {'stdout': 'inactive\n', 'rc': 3},
    'systemctl --user is-active filter-chain': {'exc': 'timeout'},
    'pactl list sinks short': {'stdout': '1\talsa_output.pci\tPipeWire\n2\tArctis_Game\tPipeWire\n'},
    'pactl list sources short': {'stdout': '1\talsa_input.usb-SteelSeries_Arctis\n2\tmic\n'},
    'pactl list sink-inputs short': {'stdout': ''},
    'pactl list source-outputs short': {'stdout': '5\t1\tobs\n'},
    'pactl list sinks': {'stdout': PACTL_SINKS},
    'pw-dump': {'stdout': json.dumps(PW_DUMP, indent=1)},
    'wpctl status': {'exc': 'perm'},
    'journalctl --user -u pipewire -n 20 --no-pager': {'stdout': 'pw log\n'},
    'journalctl --user -u filter-chain -n 30 --no-pager': {'stdout': '', 'stderr': 'No entries\n'},
    'journalctl --user -u arctis-manager.service -n 100 --no-pager': {'exc': 'timeout'},
    'pactl get-default-sink': {'stdout': 'Arctis_Game\n'},
    'pw-top -b -n 1': {'exc': 'timeout'},
}
DIAG_FULL_WHICH = ['lsusb', 'cat', 'systemctl', 'pactl', 'pw-dump', 'wpctl', 'journalctl', 'pw-top', 'rpm',
                   'pacman', 'dpkg']

DIAG_SCENARIOS = [
    # name, which, run table, env, pulse, usb devices, udev files, valid
    ('full', DIAG_FULL_WHICH, DIAG_FULL, {'XDG_CURRENT_DESKTOP': 'KDE', 'PULSE_SERVER': 'unix:/x'},
     {'sinks': [sink(1, 'a', [1], name='alsa_output.pci', description='Built-in Audio')] * 2,
      'sources': [sink(i, 'm', [1], name='src%d' % i, description='Mic %d' % i) for i in range(33)]},
     [DEV_NOVA], {'etc/udev/rules.d/91-steelseries-arctis.rules': '# rules\nX\n',
                  'usr/lib/udev/rules.d/70-steelseries-arctis-uaccess.rules': 'U'}, True, None),
    ('nothing', [], {}, {'CONTAINER_ID': 'box', 'container': 'podman'}, {'down': True},
     [DEV_NOVA, DEV_DONGLE, DEV_OTHER], {}, False, None),
    ('nothing_no_usb', [], {}, {'FLATPAK_ID': 'org.x'}, {'down': True}, [DEV_OTHER], {}, False, None),
    ('no_pwdump', ['pactl', 'systemctl', 'lsusb'], {
        'pactl list sinks': {'stdout': PACTL_SINKS},
        'pactl list sources short': {'stdout': 'nothing here\n'},
        'lsusb -d 1038:': {'stdout': '  \n'},
        'pacman -Qoq @MODULE@': {'stdout': 'arctis-sound-manager\n'},
    }, {'SNAP': '/snap/x'}, {'sinks': []}, [], {}, True, None),
    ('pwdump_bad', ['pw-dump', 'dpkg', 'pactl'], {
        'pw-dump': {'stdout': '{"not": "a list"}'},
        'dpkg -S @MODULE@': {'stdout': 'arctis-sound-manager:amd64: /x\n'},
        'pactl list sinks': {'stdout': 'Sink #1\nnothing\n'},
    }, {'container': 'lxc'}, {'sinks': []}, [], {}, False, None),
    ('pwdump_int', ['pw-dump'], {'pw-dump': {'stdout': '5'}}, {}, {'sinks': []}, [], {}, False, None),
    ('pwdump_dict_match', ['pw-dump'], {'pw-dump': {'stdout': '{"x": 1, "Arctis-node": 2}'}}, {},
     {'sinks': []}, [], {}, False, None),
    ('pwdump_garbage', ['pw-dump'], {'pw-dump': {'stdout': '[{"id": 1},\n {"id": 2,]'}}, {},
     {'sinks': []}, [], {}, False, None),
    ('pwdump_str', ['pw-dump'], {'pw-dump': {'stdout': '"arctis"'}}, {}, {'sinks': []}, [], {}, False, None),
    ('rpm_root', ['rpm', 'pacman'], {
        'rpm -qf --qf %{NAME} %{VERSION}-%{RELEASE} vendor=%{VENDOR} @MODULE@':
            {'stdout': 'arctis-sound-manager 1.0-1 vendor=x\nsecond\n'},
        'pacman -Qoq @MODULE@': {'stdout': 'nope\n', 'rc': 1},
    }, {}, {'sinks': []}, [], {}, True, 0),
]


def diagnose_cases():
    out = []
    for name, which, table, env_extra, pulse, devs, udev_files, valid, euid in DIAG_SCENARIOS:
        root = new_root('diag_' + name)
        tree = usb_tree(devs)
        tree['dirs'] += ['home', 'etc/udev/rules.d']
        tree['files'].update(udev_files)
        build_tree(tree)
        module_path = str(Path(bug_reporter.__file__).resolve())
        full = {k.replace('@MODULE@', module_path): v for k, v in table.items()}
        proc = FakeProc(full=full)
        rules = [os.path.join(root, p.lstrip('/')) for p in cli.UDEV_RULES_PATHS]
        uaccess = [os.path.join(os.path.dirname(p), cli.UDEV_UACCESS_RULES_NAME) for p in rules]
        pcalls = []

        class FixedDT(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 12, 7, 10, 11, 12, 345678 if name != 'nothing' else 0, tzinfo=timezone.utc)
        patches = [
            (subprocess, 'run', proc), (shutil, 'which', fake_which(which)),
            (diagnose, 'UDEV_RULES_PATHS', rules), (diagnose, 'UDEV_UACCESS_RULES_PATHS', uaccess),
            (udev_checker, 'is_udev_rules_valid', lambda: valid),
            (pulsectl, 'Pulse', fake_pulse_class(pulse, pcalls)),
            (usb.core, 'find', fake_find(devs)),
            (diagnose.platform, 'python_version', lambda: '3.99.1'),
            (diagnose.platform, 'platform', lambda: 'Linux-6.0-x86_64-with-glibc2.40'),
            (diagnose.platform, 'release', lambda: '6.0-test'),
            (diagnose.socket, 'gethostname', lambda: 'host-x'),
            (bug_reporter, '_alsa_pcm_state', lambda: 'ALSA-FAKE'),
            (diagnose, '_section_yamls', lambda: 'YAMLS-FAKE\n'),
            (diagnose, '_section_settings', lambda: 'SETTINGS-FAKE  \n\n'),
            (diagnose, 'datetime', FixedDT),
        ]
        sections = {}
        saved = dict(os.environ)
        os.environ.clear()
        os.environ.update(base_env(**env_extra))
        try:
            with contextlib.ExitStack() as st:
                for t, a, v in patches:
                    st.enter_context(mock.patch.object(t, a, v))
                if euid is not None:
                    st.enter_context(mock.patch('os.geteuid', lambda: euid))
                for key, fn in (('versions', diagnose._section_versions), ('lsusb', diagnose._section_lsusb),
                                ('udev', diagnose._section_udev), ('pulseaudio', diagnose._section_pulseaudio),
                                ('pipewire_runtime', diagnose._section_pipewire_runtime),
                                ('audio_graph', diagnose._section_audio_graph),
                                ('journalctl', diagnose._section_journalctl)):
                    try:
                        sections[key] = norm(fn())
                    except Exception as e:  # diagnose() turns this into the section body
                        sections[key] = f'(section failed: {e!r})'
                buf = io.StringIO()
                rc = diagnose.diagnose(stream=buf)
                sections['full'] = norm(buf.getvalue())
        finally:
            os.environ.clear()
            os.environ.update(saved)
            restore_modes()
        out.append({'name': name, 'tree': tree, 'which': which, 'table': table, 'module_path': module_path,
                    'rules': [norm(p) for p in rules], 'uaccess': [norm(p) for p in uaccess],
                    'calls': [c['argv'] for c in proc.calls], 'sleeps': [],
                    'env': base_env(**env_extra), 'pulse': pulse, 'valid': valid, 'euid': euid,
                    'sections': sections, 'rc': rc})
    return out


cases['diagnose'] = diagnose_cases()

JSON_INPUTS = [
    '{', '{"a"', '{"a":', '{"a":1', '{"a":1,', '{"a":1,}', '{,', '[', '[1', '[1,', '[1,]', '[,', '"abc', '"a\\',
    '"a\\x"', '"\\u12"', '"\\u123"', '"\\u1234', '"\\u12', '"\\u12g4"', '"\\ud800\\u12g4"',
    '"\\ud800\\udc00"', '"\\ud800\\u"', '"\\ud800x"', '"a\nb"', '"a\tb"', '-', '-I', '1.', '1e', '1e+',
    '01', '-0', '0.5e-3', 'tru', 'nul', 'fals', '  ', '', '{} x', '\ufeff{}', '{"a" 1}', '[1 2]', '{"a":1 "b"}',
    'NaN', '-Infinity', 'Infinity x', '[1,\n  ]', '{\n"a":\n}', '\n\n  x', '["é" x]', '{"é":}', '[true,null]',
    '{"a":{"b":[1,{"c":}]}}', ' [] ', '"\\"', '"\\/\\b\\f\\n\\r\\t"', '[-]', '[.5]', '{"a"\t:\r1}',
    '{1:2}', "{'a':1}", '[1,,2]', 'not json', '"\x7f"', '"\x1f"', '{"a":1}}', '[1]]', '1 2',
]


def json_cases():
    out = []
    for s in JSON_INPUTS:
        try:
            json.loads(s)
            out.append([s, None])
        except json.JSONDecodeError as e:
            out.append([s, str(e)])
    return out


cases['json_errors'] = json_cases()
cases['meta'] = {'version': VERSION}
OUT.write_text(json.dumps(cases, indent=1, ensure_ascii=False) + '\n')
shutil.rmtree(BASE, ignore_errors=True)
print('wrote', OUT, {k: len(v) for k, v in cases.items() if isinstance(v, list)})
