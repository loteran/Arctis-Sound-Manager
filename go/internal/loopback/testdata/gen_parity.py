"""Write parity.json: what loopback_manager.py / core_loopbacks.py / core.py
decide for a broad set of synthetic inputs. Nothing real is spawned, signalled
or read from /proc: os / open / time / subprocess are replaced inside the
loopback_manager module with a scripted fake world (the same world the Go
test rebuilds), and the sonar_to_pipewire / pw_utils / service_control /
output_balance calls of core_loopbacks are replaced with a scripted backend.

Run from the repo root:  python3 go/internal/loopback/testdata/gen_parity.py
"""
import errno
import json
import logging
import os
import random
import shutil
import signal
import subprocess
import sys
import tempfile
import types
from pathlib import Path

sys.path.insert(0, 'src')
logging.disable(logging.CRITICAL)

from arctis_sound_manager import loopback_manager as lm  # noqa: E402
from arctis_sound_manager import core_loopbacks as cl  # noqa: E402
from arctis_sound_manager import core as core  # noqa: E402
from arctis_sound_manager import device_state  # noqa: E402
from arctis_sound_manager import sonar_to_pipewire as s2p  # noqa: E402
from arctis_sound_manager import pw_utils  # noqa: E402
from arctis_sound_manager import service_control as sc  # noqa: E402
from arctis_sound_manager import stream_mix  # noqa: E402
from arctis_sound_manager import output_balance as ob  # noqa: E402
from arctis_sound_manager import audio_reconfig  # noqa: E402

rng = random.Random(20261207)
OUT = {}
SPEC_FIELDS = ('channel', 'capture_name', 'playback_name', 'target', 'description', 'surround')


def spec_d(s):
    return {f: getattr(s, f) for f in SPEC_FIELDS}


def spec_o(d):
    return lm.LoopbackSpec(**d)


# ── 1. make_specs + argv ─────────────────────────────────────────────────────
NAMES = ['', 'alsa_output.usb-SteelSeries_Arctis_Nova_Pro_Wireless-00.pro-output-1',
         'alsa_output.usb-SteelSeries_Arctis_7-00.pro-output-0',
         'bluez_output.AA:BB:CC:DD:EE:FF.1', 'node with spaces', 'x"quote', 'ünïcødé.sink']
DEVS = ['Arctis', '', 'Arctis Nova Pro Wireless', 'Generic audio device', 'Arctis 7+ "Pro"',
        'Nova  double  space', 'Ärctis ñ']
EXES = ['/usr/bin/pw-loopback', 'pw-loopback', '/opt/pw tools/pw-loopback']
specs_cases = []
for sonar in (False, True):
    for aux in (False, True):
        for game in NAMES:
            for chat in NAMES:
                for dev in DEVS:
                    if rng.random() > 0.18 and not (game == NAMES[1] and chat == NAMES[2]):
                        continue
                    exe = rng.choice(EXES)
                    lm._PW_LOOPBACK_EXE = exe
                    specs = lm.make_specs(sonar=sonar, physical_game=game, physical_chat=chat,
                                          device_name=dev, aux=aux)
                    specs_cases.append({
                        'sonar': sonar, 'aux': aux, 'game': game, 'chat': chat, 'dev': dev,
                        'exe': exe, 'specs': [spec_d(s) for s in specs],
                        'argv': [lm._build_pw_loopback_argv(s) for s in specs]})
OUT['make_specs'] = specs_cases

# ── 2. utf-8 replace decoding + capture node name ───────────────────────────
dec = []
pool = [0x41, 0x20, 0x2f, 0x3d, 0x80, 0xbf, 0xc0, 0xc2, 0xdf, 0xe0, 0xa0, 0xed, 0x9f, 0xee,
        0xf0, 0x90, 0xf4, 0x8f, 0xf5, 0xff, 0xe2, 0x82, 0xac, 0xc3, 0xa9]
for _ in range(600):
    b = bytes(rng.choice(pool) if rng.random() < .7 else rng.randrange(256)
              for _ in range(rng.randrange(0, 12)))
    dec.append({'in': list(b), 'out': b.decode('utf-8', errors='replace')})
OUT['decode'] = dec

CN = []
argvs = [
    [], ['pw-loopback'], ['pw-loopback', '--capture-props=node.name=Arctis_Game media.class=Audio/Sink'],
    ['pw-loopback', '--capture-props=target.object=Arctis_Game'],
    ['pw-loopback', '--capture-props=media.class=Audio/Sink node.name=Arctis_Game_sink_out'],
    ['pw-loopback', '--capture-props=node.name= x'], ['pw-loopback', '--capture-props='],
    ['pw-loopback', '--capture-props=a  node.name=Arctis_Chat'],
    ['pw-loopback', '--capture-props=x', '--capture-props=node.name=Second'],
    ['pw-loopback', '--capture-props=node.name=First', '--capture-props=node.name=Second'],
    ['pw-loopback', '--playback-props=node.name=Arctis_Game'],
    ['pw-loopback', '--capture-props node.name=Arctis_Game'],
    ['pw-loopback', '--capture-props=node.name=Arctis_Game\tmedia.class=x'],
    ['pw-loopback', '--capture-props=node.names=Arctis_Game node.name=Y'],
]
for a in argvs:
    CN.append({'argv': a, 'name': lm._capture_node_name(a)})
OUT['capture_name'] = CN


# ── fake world for loopback_manager ─────────────────────────────────────────
PROC = '/fakeproc'


class World:
    """Scripted /proc + signals + clock + Popen. Mirrored by fakeWorld in Go."""

    def __init__(self, d):
        self.entries = list(d.get('entries', []))
        self.procs = {k: dict(v) for k, v in d.get('procs', {}).items()}
        for v in self.procs.values():
            if v.get('cmdline') is not None:
                v['cmdline'] = bytes(v['cmdline'])
        self.uid = d.get('uid', 1000)
        self.pid = d.get('pid', 1)
        self.environ = dict(d.get('environ', {}))
        self.exists = set(d.get('exists', []))
        self.list_error = d.get('list_error', False)
        self.child_exe = d.get('child_exe', '/usr/bin/pw-loopback')
        self.now = 1000 * 10**9
        self.events = []
        self.next_pid = 4000
        self.next_behavior = []
        self.spawn_fail = 0

    # signals
    def kill(self, pid, sig):
        self.events.append(['kill', pid, int(sig)])
        self._signal(pid, int(sig))

    def _signal(self, pid, sig):
        p = self.procs.get(str(pid))
        if p is None or p.get('dead'):
            raise ProcessLookupError(errno.ESRCH, 'No such process')
        b = p.get('behavior', 'term')
        if b == 'eperm':
            raise PermissionError(errno.EPERM, 'Operation not permitted')
        if b == 'esrch':
            self._die(pid, -sig)
            raise ProcessLookupError(errno.ESRCH, 'No such process')
        if sig == 0:
            if b == 'probe_eperm' and p.get('termed'):
                raise PermissionError(errno.EPERM, 'Operation not permitted')
            if b == 'probe_eio' and p.get('termed'):
                raise OSError(errno.EIO, 'I/O error')
            cd = p.get('countdown')
            if cd is not None:
                if cd <= 0:
                    self._die(pid, -15)
                    raise ProcessLookupError(errno.ESRCH, 'No such process')
                p['countdown'] = cd - 1
            return
        if sig == signal.SIGTERM:
            p['termed'] = True
            if b == 'term':
                self._die(pid, -15)
            elif b.startswith('slow:'):
                p['countdown'] = int(b[5:])
            elif b == 'replace':
                p['cmdline'] = b'/usr/bin/bash\0'
            return
        if sig == signal.SIGKILL:
            if b == 'immortal':
                return
            if b == 'eio_kill':
                raise OSError(errno.EIO, 'I/O error')
            self._die(pid, -9)
            return

    def _die(self, pid, rc):
        p = self.procs.get(str(pid))
        if p is not None:
            p['dead'] = True
            p['rc'] = rc

    def alive(self, pid):
        p = self.procs.get(str(pid))
        return p is not None and not p.get('dead')

    # /proc
    def listdir(self, path):
        assert path == PROC, path
        if self.list_error:
            raise PermissionError(errno.EACCES, 'denied')
        live = [e for e in self.entries if not self._dead_entry(e)]
        return live

    def _dead_entry(self, e):
        p = self.procs.get(e)
        return p is not None and p.get('dead')

    def _split(self, path):
        assert path.startswith(PROC + '/'), path
        rest = path[len(PROC) + 1:].split('/')
        return rest[0], (rest[1] if len(rest) > 1 else None)

    def _proc(self, pid):
        p = self.procs.get(pid)
        if p is None or p.get('dead'):
            raise FileNotFoundError(errno.ENOENT, 'No such file', pid)
        return p

    def open(self, path, mode='r'):
        pid, leaf = self._split(path)
        assert leaf == 'cmdline' and mode == 'rb'
        p = self._proc(pid)
        if p.get('cmdline') is None:
            raise PermissionError(errno.EACCES, 'denied')
        import io
        return io.BytesIO(p['cmdline'])

    def readlink(self, path):
        if not path.startswith(PROC + '/'):
            return os.readlink(path)
        pid, leaf = self._split(path)
        assert leaf == 'exe'
        p = self._proc(pid)
        if p.get('exe') is None:
            raise PermissionError(errno.EACCES, 'denied')
        return p['exe']

    def stat(self, path, *a, **k):
        if not path.startswith(PROC + '/'):
            return os.stat(path, *a, **k)
        pid, leaf = self._split(path)
        assert leaf is None
        p = self._proc(pid)
        if p.get('uid') is None:
            raise PermissionError(errno.EACCES, 'denied')
        return types.SimpleNamespace(st_uid=p['uid'])

    # clock
    def monotonic(self):
        return self.now / 1e9

    def sleep(self, s):
        ns = round(s * 1e9)
        self.events.append(['sleep', ns])
        self.now += ns

    # Popen
    def popen(self, argv, env=None, close_fds=True):
        self.events.append(['spawn', list(argv), None if env is None else [[k, v] for k, v in env.items()]])
        if self.spawn_fail:
            self.spawn_fail -= 1
            raise FileNotFoundError(errno.ENOENT, 'No such file or directory', argv[0])
        pid = self.next_pid
        self.next_pid += 1
        b = self.next_behavior.pop(0) if self.next_behavior else 'term'
        self.procs[str(pid)] = {'cmdline': ('\0'.join(argv) + '\0').encode(), 'exe': self.child_exe,
                                'uid': self.uid, 'behavior': b}
        self.entries.append(str(pid))
        return FakePopen(self, pid)


class FakePopen:
    def __init__(self, w, pid):
        self.w, self.pid, self.returncode = w, pid, None

    def poll(self):
        if self.returncode is None and not self.w.alive(self.pid):
            self.returncode = self.w.procs[str(self.pid)].get('rc', 0)
        return self.returncode

    def _sig(self, name, sig):
        self.w.events.append([name, self.pid])
        if self.poll() is not None:
            return
        try:
            self.w._signal(self.pid, int(sig))
        except ProcessLookupError:
            pass

    def terminate(self):
        self._sig('terminate', signal.SIGTERM)

    def kill(self):
        self._sig('pkill', signal.SIGKILL)

    def wait(self, timeout=None):
        self.w.events.append(['wait', self.pid, round(timeout * 1e9)])
        if self.poll() is None:
            raise subprocess.TimeoutExpired('pw-loopback', timeout)
        return self.returncode


class FakeOS:
    def __init__(self, w):
        self.w = w
        self.environ = w.environ
        self.path = types.SimpleNamespace(**{k: getattr(os.path, k) for k in dir(os.path) if not k.startswith('__')})
        self.path.exists = lambda p: p in w.exists

    def __getattr__(self, n):
        return getattr(os, n)

    def getuid(self):
        return self.w.uid

    def getpid(self):
        return self.w.pid

    def listdir(self, p):
        return self.w.listdir(p)

    def readlink(self, p):
        return self.w.readlink(p)

    def stat(self, p, *a, **k):
        return self.w.stat(p, *a, **k)

    def kill(self, pid, sig):
        return self.w.kill(pid, sig)


class patched:
    def __init__(self, w, exe):
        self.w, self.exe = w, exe

    def __enter__(self):
        w = self.w
        self.saved = (lm.os, lm.time, lm.subprocess, lm._PROC_ROOT, lm._PW_LOOPBACK_EXE)
        lm.os = FakeOS(w)
        lm.time = types.SimpleNamespace(monotonic=w.monotonic, sleep=w.sleep)
        lm.subprocess = types.SimpleNamespace(Popen=w.popen, TimeoutExpired=subprocess.TimeoutExpired)
        lm._PROC_ROOT = PROC
        lm._PW_LOOPBACK_EXE = self.exe
        lm.open = w.open
        return w

    def __exit__(self, *a):
        lm.os, lm.time, lm.subprocess, lm._PROC_ROOT, lm._PW_LOOPBACK_EXE = self.saved
        del lm.open


# ── 3. socket / env ──────────────────────────────────────────────────────────
sock_cases = []
XDG = [None, '', '/run/user/1000', '/run/user/1000/', '/home/u/.distrobox/run', '/tmp/rt//x']
REM = [None, '', 'pipewire-0', 'pipewire-1', 'sub/dir/sock', '/abs/sock']
for uid in (1000, 0, 4242):
    for x in XDG:
        for r in REM:
            for _ in range(2):
                env = {'HOME': '/home/u', 'PATH': '/usr/bin'}
                if rng.random() < .5:
                    env = {'LANG': 'C'}
                if x is not None:
                    env['XDG_RUNTIME_DIR'] = x
                if r is not None:
                    env['PIPEWIRE_REMOTE'] = r
                if rng.random() < .3:
                    env['ZZZ'] = 'last'
                rt = x or f'/run/user/{uid}'
                cand = f'{rt}/{r or "pipewire-0"}'
                host = f'/run/user/{uid}/pipewire-0'
                exists = [p for p in (cand, host, '/run/user/1000/pipewire-0') if rng.random() < .5]
                w = World({'uid': uid, 'environ': env, 'exists': exists})
                with patched(w, '/usr/bin/pw-loopback'):
                    res = lm._resolve_pipewire_socket()
                    penv = lm._pw_loopback_env()
                    sig = lm.current_pipewire_socket_signature()
                sock_cases.append({'uid': uid, 'environ': [[k, v] for k, v in env.items()],
                                   'exists': exists, 'socket': res,
                                   'env': None if penv is None else [[k, v] for k, v in penv.items()],
                                   'signature': sig})
OUT['socket'] = sock_cases

# ── 4. orphan detection over synthetic /proc ────────────────────────────────
EXE = '/nonexistent/asm-parity/bin/pw-loopback'
EXE_ALT = '/nonexistent/asm-parity/bin/../bin/pw-loopback'
CAPS = ['Arctis_Game', 'Arctis_Chat', 'Arctis_Media', 'Arctis_Aux']


def rand_cmdline(cap):
    a0 = rng.choice(['pw-loopback', EXE] * 4 + ['/opt/vendor/bin/pw-loopback', 'pw-loopback2',
                     '/x/pw-loopbackx', 'x/pw-loopback', '', 'python3', '\udcff/pw-loopback'])
    name = rng.choice(CAPS + [cap, cap, cap + '_sink_out', cap + '�'])
    props = rng.choice([
        f'--capture-props=node.name={name} node.description="Arctis Game" media.class=Audio/Sink',
        f'--capture-props=node.name={name} media.class=Audio/Sink',
        f'--capture-props=target.object={name}',
        f'--capture-props=media.class=Audio/Sink node.name={name}',
        f'--playback-props=node.name={name}',
        '--capture-props=',
    ])
    parts = [a0, props]
    if rng.random() < .3:
        parts.append(f'--playback-props=node.name={name}_sink_out target.object="x"')
    raw = b'\0'.join(p.encode('utf-8', 'surrogateescape') for p in parts)
    if rng.random() < .85:
        raw += b'\0'
    if rng.random() < .08:
        raw = rng.choice([b'', b'\0', b'\0\0', b'pw-loopback\xff\xfe\0--capture-props=node.name=\xe2\x82\0'])
    return list(raw)


def rand_proc(cap):
    p = {'cmdline': rand_cmdline(cap) if rng.random() > .05 else None,
         'exe': rng.choice([EXE] * 6 + [EXE_ALT, '/opt/vendor/bin/pw-loopback', EXE + ' (deleted)', None,
                            '/usr/bin/python3.14']),
         'uid': rng.choice([1000] * 8 + [0, None])}
    return p


orphan_cases = []
for i in range(500):
    cap = rng.choice(CAPS)
    procs, entries = {}, []
    for _ in range(rng.randrange(0, 14)):
        pid = rng.randrange(2, 400)
        procs[str(pid)] = rand_proc(cap)
        entries.append(str(pid))
    entries += rng.sample(['self', 'net', 'thread-self', 'sys', '1a', '-3', '+5', ''], rng.randrange(0, 3))
    if procs and rng.random() < .2:
        k = rng.choice(list(procs))
        entries.append('00' + k)
    for _ in range(rng.randrange(0, 2)):
        entries.append(str(rng.randrange(500, 600)))  # listed but gone
    rng.shuffle(entries)
    exclude = sorted({int(k) for k in procs if rng.random() < .15} | {rng.randrange(1, 9)})
    world = {'entries': entries, 'procs': procs, 'uid': 1000, 'list_error': i % 97 == 5}
    exe = rng.choice([EXE, EXE, EXE_ALT, 'pw-loopback'])
    w = World(world)
    with patched(w, exe):
        found = lm._find_orphan_pw_loopback_pids(cap, set(exclude))
    orphan_cases.append({'world': world, 'exe': exe, 'capture': cap, 'exclude': exclude,
                         'found': [list(f) for f in found]})
OUT['orphans'] = orphan_cases

# ── 5. terminate orphan timing ──────────────────────────────────────────────
BEHAVIORS = ['term', 'ignore', 'immortal', 'slow:0', 'slow:5', 'slow:39', 'slow:40', 'slow:41',
             'replace', 'eperm', 'esrch', 'probe_eperm', 'probe_eio', 'eio_kill']
term_cases = []
for b in BEHAVIORS:
    for exe_link in (EXE, '/usr/bin/other'):
        for name in ('Arctis_Game', 'Arctis_Chat'):
            argv = [EXE, '--capture-props=node.name=Arctis_Game media.class=Audio/Sink']
            world = {'entries': ['77'], 'procs': {'77': {
                'cmdline': list(('\0'.join(argv) + '\0').encode()), 'exe': exe_link, 'uid': 1000,
                'behavior': b}}}
            w = World(world)
            err = None
            with patched(w, EXE):
                try:
                    lm._terminate_orphan_pid(77, name)
                except OSError as e:
                    err = e.errno
            term_cases.append({'world': world, 'node': name, 'events': w.events, 'errno': err})
term_cases.append({'world': {'entries': [], 'procs': {}}, 'node': 'Arctis_Game', 'events': None, 'errno': None})
w = World(term_cases[-1]['world'])
with patched(w, EXE):
    lm._terminate_orphan_pid(77, 'Arctis_Game')
term_cases[-1]['events'] = w.events
OUT['terminate'] = term_cases

# ── 6. manager scenarios ────────────────────────────────────────────────────
BASE_SPECS = [spec_d(s) for s in lm.make_specs(True, 'g', 'c', 'Arctis', aux=True)] + \
             [spec_d(s) for s in lm.make_specs(False, 'alsa_g', 'alsa_c', 'Arctis 7', aux=True)]
# Two channels claiming one capture name: only the manager's own pid exclusion
# keeps a live sibling from being reaped as an orphan.
BASE_SPECS += [dict(BASE_SPECS[0], channel='game2'), dict(BASE_SPECS[2], channel='media2')]
CHANNELS = ['game', 'chat', 'media', 'aux', 'nope', 'game2', 'media2']


def rand_spec():
    return rng.choice(BASE_SPECS)


def rand_op(w_entries_pids):
    r = rng.random()
    if r < .22:
        return ['start', rand_spec()]
    if r < .30:
        return ['recreate', rand_spec()]
    if r < .37:
        return ['stop', rng.choice(CHANNELS)]
    if r < .41:
        return ['stop_all']
    if r < .46:
        return ['recreate_all', rng.sample(BASE_SPECS, rng.randrange(0, 4))]
    if r < .53:
        return ['is_running', rng.choice(CHANNELS)]
    if r < .63:
        return ['restart_dead', None if rng.random() < .5 else rng.sample(CHANNELS, rng.randrange(0, 3))]
    if r < .68:
        return ['specs']
    if r < .78:
        return ['die', rng.choice(CHANNELS)]
    if r < .86:
        cap = rng.choice(CAPS)
        argv = [rng.choice([EXE, 'pw-loopback', '/x/pw-loopback']),
                f'--capture-props=node.name={cap} media.class=Audio/Sink']
        return ['add_orphan', rng.randrange(100, 200), {
            'cmdline': list(('\0'.join(argv) + '\0').encode()),
            'exe': rng.choice([EXE, EXE, '/usr/bin/other']), 'uid': rng.choice([1000, 1000, 0]),
            'behavior': rng.choice(BEHAVIORS)}]
    if r < .93:
        return ['behavior_next', rng.choice(['term', 'ignore', 'immortal', 'eperm', 'slow:3'])]
    return ['spawn_fail_next']


def run_mgr(scn):
    w = World(scn['world'])
    out = []
    with patched(w, scn['exe']):
        m = lm.LoopbackManager()
        for op in scn['ops']:
            k = op[0]
            try:
                if k == 'start':
                    m.start(spec_o(op[1])); out.append('ok')
                elif k == 'recreate':
                    m.recreate(spec_o(op[1])); out.append('ok')
                elif k == 'stop':
                    m.stop(op[1]); out.append('ok')
                elif k == 'stop_all':
                    m.stop_all(); out.append('ok')
                elif k == 'recreate_all':
                    m.recreate_all([spec_o(s) for s in op[1]]); out.append('ok')
                elif k == 'is_running':
                    out.append(m.is_running(op[1]))
                elif k == 'restart_dead':
                    out.append(m.restart_dead(None if op[1] is None else set(op[1])))
                elif k == 'specs':
                    out.append([spec_d(s) for s in m.specs().values()])
                elif k == 'die':
                    p = m._handles.get(op[1])
                    if p is not None:
                        w._die(p.pid, 3)
                    out.append('ok')
                elif k == 'add_orphan':
                    d = dict(op[2]); d['cmdline'] = bytes(d['cmdline'])
                    w.procs[str(op[1])] = d
                    if str(op[1]) not in w.entries:
                        w.entries.append(str(op[1]))
                    out.append('ok')
                elif k == 'behavior_next':
                    w.next_behavior.append(op[1]); out.append('ok')
                elif k == 'spawn_fail_next':
                    w.spawn_fail += 1; out.append('ok')
            except OSError as e:
                out.append(f'error:{e.errno}')
        final = [spec_d(s) for s in m.specs().values()]
        handles = list(m._handles.keys())
    return out, w.events, final, handles


mgr_cases = []
for i in range(260):
    world = {'entries': ['1', '2', 'self'], 'procs': {}, 'uid': 1000, 'pid': 1,
             'environ': [['HOME', '/home/u'], ['XDG_RUNTIME_DIR', '/run/user/1000']],
             'exists': ['/run/user/1000/pipewire-0'] if i % 5 else [], 'child_exe': EXE}
    ops = [rand_op(None) for _ in range(rng.randrange(4, 22))]
    scn = {'world': world, 'exe': rng.choice([EXE, EXE, EXE_ALT]), 'ops': ops}
    res, events, final, handles = run_mgr(scn)
    scn.update({'results': res, 'events': events, 'final_specs': final, 'final_handles': handles})
    mgr_cases.append(scn)
OUT['manager'] = mgr_cases

# ── 7. which / realpath on a real temp tree ─────────────────────────────────
def build_tree(root, tree):
    for e in tree:
        p = os.path.join(root, e[1])
        if e[0] == 'dir':
            os.makedirs(p, exist_ok=True)
        elif e[0] == 'file':
            os.makedirs(os.path.dirname(p), exist_ok=True)
            Path(p).write_text('#!/bin/sh\n')
            os.chmod(p, e[2])
        elif e[0] == 'link':
            os.makedirs(os.path.dirname(p), exist_ok=True)
            os.symlink(e[2].replace('{R}', root), p)


TREE = [['dir', 'a'], ['dir', 'b'], ['dir', 'c/pw-loopback'], ['file', 'd/pw-loopback', 0o755],
        ['file', 'e/pw-loopback', 0o644], ['link', 'f/pw-loopback', '{R}/d/pw-loopback'],
        ['link', 'g/pw-loopback', '{R}/missing'], ['link', 'h', 'd'], ['link', 'i', '{R}/h'],
        ['link', 'loop1', 'loop2'], ['link', 'loop2', 'loop1'], ['link', 'self', 'self'],
        ['link', 'rel/up', '../d'], ['dir', 'j/k'], ['link', 'j/back', '../a']]
root = os.path.realpath(tempfile.mkdtemp(prefix='asm-parity-'))
try:
    build_tree(root, TREE)
    sub = lambda s: None if s is None else s.replace(root, '{R}')  # noqa: E731
    which_cases = []
    PATHS = ['{R}/a:{R}/d', '{R}/c:{R}/e:{R}/d', '{R}/e', '{R}/f', '{R}/g:{R}/h', '', ':', '{R}/a::{R}/i',
             '{R}/b:{R}/b:{R}/f', '{R}/d/', '{R}/nonexist:{R}/rel/up', '{R}/j/back/../../d']
    for pth in PATHS:
        for cmd in ['pw-loopback', '{R}/d/pw-loopback', '{R}/e/pw-loopback', '{R}/c/pw-loopback',
                    'asm-nonexistent-xyz']:
            r = shutil.which(cmd.replace('{R}', root), path=pth.replace('{R}', root))
            which_cases.append({'cmd': cmd, 'path': pth, 'result': sub(r)})
    which_cases.append({'cmd': 'asm-nonexistent-xyz', 'path': None,
                        'result': shutil.which('asm-nonexistent-xyz', path=None)})
    OUT['which'] = which_cases
    rp = []
    for q in ['{R}/d/pw-loopback', '{R}/h/pw-loopback', '{R}/i/pw-loopback', '{R}/i/../d',
              '{R}/loop1', '{R}/loop1/x', '{R}/self/..', '{R}/rel/up/pw-loopback', '{R}/j/back/x/../y',
              '{R}/missing/../d', '{R}//d///pw-loopback', '{R}/f/pw-loopback', '{R}/g/pw-loopback',
              '{R}/./d/./pw-loopback', '/', '//', '/..', '/nonexistent/asm-parity/bin/../bin/pw-loopback',
              '/nonexistent/asm-parity/../../..', '{R}/h/../e']:
        rp.append({'in': q, 'out': sub(os.path.realpath(q.replace('{R}', root)))})
    OUT['realpath'] = rp
    OUT['tree'] = TREE
finally:
    shutil.rmtree(root)

# ── 8. EQ mode file ─────────────────────────────────────────────────────────
eq_cases = []
CONTENTS = [None, 'dir', b'sonar', b'sonar\n', b'  sonar \t\r\n', b'Sonar', b'simple', b'',
            b'sonar\x1c', b'\x85sonar'.decode('latin-1').encode('utf-8'), b'\xc2\xa0sonar\xe2\x80\x83',
            b'\xef\xbb\xbfsonar', b'son\rar', b'sonar\xff', b'sonarr', b'\x0bsonar\x0c', b'\xe2\x80\x8bsonar']
home = tempfile.mkdtemp(prefix='asm-parity-home-')
saved_home, saved_safe = Path.home, s2p.is_filter_chain_safe_mode_armed
try:
    Path.home = classmethod(lambda cls: Path(home))
    for content in CONTENTS:
        for safe in ('off', 'on', 'raise'):
            d = Path(home) / '.config' / 'arctis_manager'
            shutil.rmtree(d, ignore_errors=True)
            d.mkdir(parents=True)
            f = d / '.eq_mode'
            if content == 'dir':
                f.mkdir()
            elif content is not None:
                f.write_bytes(content)

            def _safe(mode=safe):
                if mode == 'raise':
                    raise RuntimeError('boom')
                return mode == 'on'
            s2p.is_filter_chain_safe_mode_armed = _safe
            try:
                res = core.CoreEngine._read_eq_mode_is_sonar()
            except UnicodeDecodeError:
                res = 'decode_error'
            eq_cases.append({'content': content if content in (None, 'dir') else list(content),
                             'safe': safe, 'result': res})
finally:
    Path.home = saved_home
    s2p.is_filter_chain_safe_mode_armed = saved_safe
    shutil.rmtree(home)
OUT['eq_mode'] = eq_cases


# ── 9. spec plans of core.py (setup / game_media / single) ──────────────────
class Rec:
    def __init__(self):
        self.log = []


class FakeMgr:
    def __init__(self, rec):
        self.rec = rec

    def recreate_all(self, specs):
        self.rec.log.append(['recreate_all', [spec_d(s) for s in specs]])

    def recreate(self, spec):
        self.rec.log.append(['recreate', spec_d(spec)])

    def specs(self):
        return {}


class FakeEngine(cl.LoopbacksMixin):
    setup_loopbacks = core.CoreEngine.setup_loopbacks
    recreate_loopbacks_game_media = core.CoreEngine.recreate_loopbacks_game_media
    recreate_loopback_single = core.CoreEngine.recreate_loopback_single

    def __init__(self, sonar, aux, rec):
        self.logger = logging.getLogger('fake')
        self._sonar, self.rec = sonar, rec
        self.general_settings = types.SimpleNamespace(aux_enabled=aux)
        self._device_session_id = 0
        self._last_recreate_loopbacks = 0.0
        self._channel_streams_before_teardown = None
        self.loopback_manager = FakeMgr(rec)
        self._main_event_loop = None

    def _read_eq_mode_is_sonar(self):
        return self._sonar

    def _hush_outputs_while_rebuilding(self, devices):
        self.rec.log.append(['hush', sorted(devices)])

    def _link_loopbacks(self, specs, attempts=6, delay=0.2):
        self.rec.log.append(['link', [s.channel for s in specs]])

    def _queue_volume_restore(self, channels):
        self.rec.log.append(['volume', list(channels)])

    def _repair_sonar_configs(self):
        self.rec.log.append(['repair'])

    @staticmethod
    def _snapshot_sink_streams(names):
        return {}

    def _restore_sink_streams(self, snapshot, timeout_s=4.0):
        pass


pw_utils.reapply_routing_overrides = lambda *a, **k: 0
pw_utils.restore_channel_streams = lambda *a, **k: 0
audio_reconfig.begin = lambda *a, **k: None
audio_reconfig.end = lambda *a, **k: None
plan_cases = []
DS = [('', '', '', ''), ('g', 'g', 'Arctis Nova Pro', ''), ('g', 'c', 'SteelSeries Arctis 7', 'Arctis 7 Ch'),
      ('', 'c', 'Arctis', ''), ('g', '', 'Generic', 'My Headset'),
      ('bluez_output.AA:BB', 'bluez_output.AA:BB', 'X', '')]
for game, chat, name, label in DS:
    for sonar in (False, True):
        for aux in (False, True):
            if game or chat:
                device_state.set_current_device(game, chat, '', 'hesuvi', name, label)
            else:
                device_state.clear()
            ds = {'game': device_state.get_physical_out_game(), 'chat': device_state.get_physical_out_chat(),
                  'label': device_state.get_channel_label()}
            r = Rec()
            FakeEngine(sonar, aux, r).setup_loopbacks()
            setup = r.log
            r = Rec()
            FakeEngine(sonar, aux, r).recreate_loopbacks_game_media()
            gm = r.log
            singles = {}
            for ch in ('game', 'chat', 'media', 'aux', 'x'):
                r = Rec()
                FakeEngine(sonar, aux, r).recreate_loopback_single(ch)
                singles[ch] = r.log
            plan_cases.append({'ds': ds, 'sonar': sonar, 'aux': aux, 'setup': setup,
                               'game_media': gm, 'single': singles})
device_state.clear()
OUT['plans'] = plan_cases

# ── 10. core_loopbacks ops against a scripted backend ───────────────────────
DEFAULTS = {'ensure_loopback_link': False, 'pw_node_exists': False,
            'check_and_fix_stale_configs': [False, False], 'restart': None,
            'apply_spatial_audio_change': False, 'ensure_spatial_eq_links': None,
            'spatial_channels': [], 'read_settings': False, 'sync_stream_mix_conf': False,
            'restart_filter_chain': None, 'ensure_physical_output_links': None,
            'ensure_micro_capture_link': None, 'ensure_stream_mix_links': None,
            'apply_stream_mix': True, 'regenerate_hesuvi_if_changed': False,
            'apply_output_balance': False}


class Backend:
    def __init__(self, script):
        self.script = {k: list(v) for k, v in script.items()}
        self.calls = []
        self.now = 1000 * 10**9

    def call(self, name, *args):
        self.calls.append([name, *args])
        q = self.script.get(name)
        v = q.pop(0) if q else DEFAULTS[name]
        if v == 'raise':
            raise RuntimeError(name)
        return v

    def monotonic(self):
        return self.now / 1e9

    def sleep(self, s):
        ns = round(s * 1e9)
        self.calls.append(['sleep', ns])
        self.now += ns


class FakePulse:
    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def install(b):
    pw_utils.ensure_loopback_link = lambda pb, t: b.call('ensure_loopback_link', pb, t)
    pw_utils.pw_node_exists = lambda n, data=None: b.call('pw_node_exists', n)
    s2p.check_and_fix_stale_configs = lambda: tuple(b.call('check_and_fix_stale_configs'))
    sc.restart = lambda *names, timeout=None, force=False, **k: b.call(
        'restart', list(names), round(timeout * 1e9), force)
    s2p.apply_spatial_audio_change = lambda: b.call('apply_spatial_audio_change')
    s2p.ensure_spatial_eq_links = lambda channels=None, **k: b.call(
        'ensure_spatial_eq_links', None if channels is None else list(channels))
    s2p.spatial_channels = lambda: tuple(b.call('spatial_channels'))
    cl.GeneralSettings = types.SimpleNamespace(read_from_file=lambda: types.SimpleNamespace(
        streamer_mode=b.call('read_settings')))
    s2p.sync_stream_mix_conf = lambda en: b.call('sync_stream_mix_conf', en)
    s2p._restart_filter_chain = lambda *a, **k: b.call('restart_filter_chain')
    s2p.ensure_physical_output_links = lambda *a, **k: b.call('ensure_physical_output_links')
    s2p.ensure_micro_capture_link = lambda *a, **k: b.call('ensure_micro_capture_link')
    s2p.ensure_stream_mix_links = lambda *a, **k: b.call('ensure_stream_mix_links')
    stream_mix.apply_stream_mix = lambda *a, **k: b.call('apply_stream_mix')
    s2p.regenerate_hesuvi_if_changed = lambda: b.call('regenerate_hesuvi_if_changed')
    ob.levels = lambda gs: (1.0, 1.0)
    ob.apply = lambda pulse, sinks, factors, current=None: b.call(
        'apply_output_balance', sorted(sinks), None if current is None else list(current))
    import pulsectl
    pulsectl.Pulse = FakePulse
    cl.time = types.SimpleNamespace(monotonic=b.monotonic, sleep=b.sleep)


class OpsEngine(cl.LoopbacksMixin):
    def __init__(self):
        import threading
        self.logger = logging.getLogger('fake')
        self._spatial_apply_lock = threading.Lock()
        self._streamer_apply_lock = threading.Lock()
        self._last_recreate_loopbacks = 0.0
        self.general_settings = None
        self.setup_calls = 0
        self.setup_raise = []

    def setup_loopbacks(self):
        self.setup_calls += 1
        if self.setup_raise and self.setup_raise.pop(0):
            raise RuntimeError('setup')


def rb(p=.5):
    return rng.random() < p


def rand_script(names):
    s = {}
    for n in names:
        q = []
        for _ in range(rng.randrange(0, 70 if n == 'pw_node_exists' else 8)):
            d = DEFAULTS[n]
            if rng.random() < .06:
                q.append('raise')
            elif isinstance(d, bool):
                q.append(rng.random() < (.12 if n == 'pw_node_exists' else .5))
            elif n == 'check_and_fix_stale_configs':
                q.append([rb(), rb()])
            elif n == 'spatial_channels':
                q.append(rng.sample(['game', 'media', 'aux'], rng.randrange(0, 3)))
            else:
                q.append(None)
        if q:
            s[n] = q
    return s


ops_cases = []
saved_time = cl.time
for i in range(700):
    kind = ['link', 'repair', 'wait', 'balance', 'spatial', 'streamer', 'mixup', 'hesuvi', 'recreate'][i % 9]
    case = {'kind': kind}
    if kind == 'link':
        specs = [rng.choice(BASE_SPECS + [dict(BASE_SPECS[0], target=''), dict(BASE_SPECS[1], target='other')])
                 for _ in range(rng.randrange(0, 6))]
        case.update(specs=specs, attempts=rng.choice([6, 1, 0, -2, 3]), delay_ns=rng.choice([200000000, 50000000]))
        case['script'] = rand_script(['ensure_loopback_link'])
    elif kind == 'repair':
        case['script'] = rand_script(['check_and_fix_stale_configs', 'restart', 'pw_node_exists'])
    elif kind == 'wait':
        case.update(names=rng.sample(['a', 'b', 'c'], rng.randrange(0, 4)),
                    timeout_ns=rng.choice([8 * 10**9, 10**9, 150000000, 0, 300000001]))
        case['script'] = rand_script(['pw_node_exists'])
    elif kind == 'balance':
        g, c = rng.choice([('', ''), ('g', 'g'), ('g', 'c'), ('', 'c'), ('g', '')])
        case.update(game=g, chat=c, current=rng.choice([None, [1.0, 0.5], [0.25, 1.0]]))
        case['script'] = rand_script(['apply_output_balance'])
    elif kind == 'spatial':
        case.update(device=rb(.85), locked=rb(.1))
        case['script'] = rand_script(['apply_spatial_audio_change', 'ensure_spatial_eq_links'])
    elif kind == 'streamer':
        case.update(locked=rb(.1))
        case['script'] = rand_script(['read_settings', 'sync_stream_mix_conf', 'restart_filter_chain',
                                      'pw_node_exists', 'spatial_channels', 'ensure_spatial_eq_links',
                                      'ensure_physical_output_links', 'ensure_micro_capture_link',
                                      'ensure_stream_mix_links', 'apply_stream_mix'])
    elif kind == 'mixup':
        case.update(timeout_ns=rng.choice([15 * 10**9, 10**9, 0, 500000000]))
        case['script'] = rand_script(['pw_node_exists', 'spatial_channels', 'ensure_spatial_eq_links',
                                      'ensure_physical_output_links', 'ensure_micro_capture_link',
                                      'ensure_stream_mix_links', 'apply_stream_mix'])
    elif kind == 'hesuvi':
        case.update(device=rb(.85))
        case['script'] = rand_script(['regenerate_hesuvi_if_changed'])
    elif kind == 'recreate':
        t, calls = rng.choice([0, 10**9, 4 * 10**9, 5 * 10**9, 1000 * 10**9]), []
        for _ in range(rng.randrange(1, 8)):
            calls.append([t, rb(.2)])
            t += rng.choice([0, 10**9, 4999999999, 5 * 10**9, 5000000001, 7 * 10**9])
        case['calls'] = calls
        case['script'] = {}
    b = Backend(case['script'])
    install(b)
    e = OpsEngine()
    if case.get('locked'):
        (e._spatial_apply_lock if kind == 'spatial' else e._streamer_apply_lock).acquire()
    result = None
    try:
        if kind == 'link':
            e._link_loopbacks([spec_o(s) for s in case['specs']], attempts=case['attempts'],
                              delay=case['delay_ns'] / 1e9)
        elif kind == 'repair':
            e._repair_sonar_configs()
        elif kind == 'wait':
            result = e._wait_for_nodes(tuple(case['names']), timeout_s=case['timeout_ns'] / 1e9)
        elif kind == 'balance':
            if case['game'] or case['chat']:
                device_state.set_current_device(case['game'], case['chat'], '', 'hesuvi', 'X')
            else:
                device_state.clear()
            result = e.apply_output_balance(None if case['current'] is None else tuple(case['current']))
        elif kind == 'spatial':
            device_state.set_current_device('g', 'c', '', 'hesuvi', 'X') if case['device'] else device_state.clear()
            e.apply_spatial_audio()
        elif kind == 'streamer':
            e.apply_streamer_mode()
        elif kind == 'mixup':
            result = e._link_stream_mix_when_up(timeout_s=case['timeout_ns'] / 1e9)
        elif kind == 'hesuvi':
            device_state.set_current_device('g', 'c', '', 'hesuvi', 'X') if case['device'] else device_state.clear()
            result = e.regenerate_hesuvi()
        elif kind == 'recreate':
            ran = []
            for t, fail in case['calls']:
                b.now = t
                before = e.setup_calls
                e.setup_raise = [fail]
                e.recreate_loopbacks()
                ran.append(e.setup_calls > before)
            result = ran
    except RuntimeError:
        result = 'error'
    case.update(calls_log=b.calls, result=result)
    ops_cases.append(case)
cl.time = saved_time
device_state.clear()
OUT['ops'] = ops_cases

out = Path(__file__).parent / 'parity.json'
out.write_text(json.dumps(OUT, ensure_ascii=False))
print({k: len(v) for k, v in OUT.items()}, '->', out)
