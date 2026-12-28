"""Writes parity.json: system_deps_checker.py / gui/system_deps_dialog.py
answers under fake systems (fake PATH, fake subprocess.run, fake env, fake
os-release, LADSPA dirs and HOME in a temp dir, fake QProcess). Never runs a
real command and never writes outside a temp dir.
Run from the repo root: python3 go/internal/sysdeps/testdata/gen_parity.py"""
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import types
from pathlib import Path

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
sys.path.insert(0, 'src')
from arctis_sound_manager import bug_reporter, container, init_system  # noqa: E402
from arctis_sound_manager import system_deps_checker as sdc  # noqa: E402
from arctis_sound_manager import udev_checker  # noqa: E402
from arctis_sound_manager.gui import system_deps_dialog as sdd  # noqa: E402
from PySide6.QtCore import QProcess  # noqa: E402

TMP = tempfile.mkdtemp(prefix='sysdeps-parity-')
real_Path = pathlib.Path
real_which = shutil.which
real_run = subprocess.run
real_getuid = os.getuid
ENV_KEYS = ['FLATPAK_ID', 'SNAP', 'container', 'DISTROBOX_ENTER_PATH', 'CONTAINER_ID',
            'LADSPA_PATH', 'DBUS_SESSION_BUS_ADDRESS', 'XDG_CURRENT_DESKTOP']
saved_env = {k: os.environ.get(k) for k in ENV_KEYS + ['HOME']}

CUR = {}          # the active fake system
EVENTS = []       # subprocess.run calls


def norm(s):
    return s.replace(CUR['root'], '<ROOT>') if CUR.get('root') else s


def fake_which(name, *a, **k):
    return f'/usr/bin/{name}' if name in CUR['which'] else None


def fake_run(argv, **kw):
    n = [norm(x) for x in argv]
    EVENTS.append({'argv': n, 'timeout': kw.get('timeout')})
    for rule in CUR['runs']:
        p = rule['prefix']
        # every element equal, the last one a string prefix
        if len(n) >= len(p) and n[:len(p) - 1] == p[:-1] and (not p or n[len(p) - 1].startswith(p[-1])):
            exc = rule.get('exc')
            if exc == 'notfound':
                raise FileNotFoundError(argv[0])
            if exc == 'timeout':
                raise subprocess.TimeoutExpired(argv, kw.get('timeout'))
            if exc == 'oserror':
                raise PermissionError('boom')
            out = rule.get('stdout', '')
            if not kw.get('text'):
                out = out.encode()
            return subprocess.CompletedProcess(argv, rule.get('rc', 0), out, '' if kw.get('text') else b'')
    raise FileNotFoundError(argv[0])


def os_release_path():
    return CUR['root'] + '/os-release'


def FakePath(*args):
    if args == ('/etc/os-release',):
        return real_Path(os_release_path())
    if args == ('/.dockerenv',):
        return real_Path(CUR['root'] + '/dockerenv')
    return real_Path(*args)


FakePath.home = real_Path.home


def ladspa_dirs(root):
    return tuple(root + '/lad' + d for d in ('/usr/lib64/ladspa', '/usr/lib/ladspa', '/usr/lib/x86_64-linux-gnu/ladspa'))


def apply(spec, name):
    root = os.path.join(TMP, name)
    os.makedirs(root + '/home', exist_ok=True)
    CUR.clear()
    CUR.update(root=root, which=set(spec.get('which', [])), runs=spec.get('runs', []))
    for rel, size in spec.get('files', {}).items():
        p = os.path.join(root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, 'wb') as f:
            f.write(b'x' * size)
    for d in spec.get('dirs', []):
        os.makedirs(os.path.join(root, d), exist_ok=True)
    if spec.get('osrel') is not None:
        with open(root + '/os-release', 'w') as f:
            f.write(spec['osrel'])
    elif os.path.exists(root + '/os-release'):
        os.remove(root + '/os-release')
    for k in ENV_KEYS:
        os.environ.pop(k, None)
    for k, v in spec.get('env', {}).items():
        os.environ[k] = v.replace('<ROOT>', root)
    os.environ['HOME'] = root + '/home'
    os.getuid = lambda: spec.get('uid', 987654)
    init_system.detect_init = lambda: spec.get('init', 'systemd')
    init_system.HOME_DINIT_SERVICE_FOLDER = real_Path(root + '/home/.config/dinit.d')
    sdc._LADSPA_DIRS = ladspa_dirs(root)
    sdc._reset_host_ladspa_cache()
    sdc.clips_enabled = lambda: spec.get('clips', False)
    imports = set(spec.get('imports', []))
    sdc._can_import = lambda m: m in imports
    sdc._libusb_loadable = lambda: spec.get('libusb', True)
    udev = spec.get('udev', True)

    def is_valid():
        if udev == 'raise':
            raise RuntimeError('udev boom')
        return udev
    udev_checker.is_udev_rules_valid = is_valid
    EVENTS.clear()


shutil.which = fake_which
subprocess.run = fake_run
sdc.Path = FakePath
bug_reporter.Path = FakePath

ALL_IMPORTS = ['babel', 'pyudev', 'pulsectl', 'dbus_next', 'ruamel.yaml', 'PySide6', 'usb', 'PIL', 'gi']
OSREL = {
    'fedora': 'NAME="Fedora Linux"\nID=fedora\nVERSION_ID=41\n',
    'nobara': 'ID=nobara\nID_LIKE="rhel centos fedora"\n',
    'rhel': 'ID="rhel"\n',
    'debian': 'ID=debian\n',
    'ubuntu': 'ID=ubuntu\nID_LIKE=debian\n',
    'mint': 'ID=linuxmint\nID_LIKE="ubuntu debian"\n',
    'zorin': 'ID=zorin\nID_LIKE="ubuntu debian"\n',
    'arch': 'ID=arch\n',
    'cachyos': 'NAME="CachyOS Linux"\nID=cachyos\nID_LIKE=arch\n',
    'manjaro': "ID='manjaro'\nID_LIKE=arch\n",
    'steamos': 'ID=steamos\nID_LIKE=arch\nVARIANT_ID=steamdeck\n',
    'bazzite': 'ID=bazzite\nID_LIKE="fedora"\n',
    'gentoo': 'ID=gentoo\n',
    'weird': '# comment\n\n  ID = "Fedora" \nnoequals\nID_LIKE=\n',
    'quotes': 'ID=\'"arch"\'\n',
    'likeonly': 'ID_LIKE="suse opensuse"\nID=opensuse-tumbleweed\n',
    'pop': 'ID=pop\n',
    'empty': '',
}

# ── detect_distro ─────────────────────────────────────────────────────────
distro_cases = []
for k, text in list(OSREL.items()) + [('missing', None)]:
    apply({'osrel': text}, 'distro')
    distro_cases.append({'osrel': text, 'distro': sdc.detect_distro(),
                         'pkgmgr': sdc._package_manager_for(sdc.detect_distro())})


def check_meta(c):
    return {'name': c.name, 'severity': c.severity.value, 'feature': c.feature,
            'scope': c.scope.value, 'user_action': c.user_action or '',
            'install': sdc.install_command_for(c), 'remove': sdc.remove_command_for(c)}


# ── registry + install_command_for / remove_command_for per distro ───────
command_cases = []
for k in OSREL:
    for init in (['systemd', 'dinit'] if k in ('arch', 'fedora') else ['systemd']):
        for apt in ([True, False] if k in ('debian', 'ubuntu', 'mint') else [False]):
            spec = {'osrel': OSREL[k], 'init': init,
                    'which': ['apt-cache'] if apt is not None and k in ('debian', 'ubuntu', 'mint') else [],
                    'runs': [{'prefix': ['apt-cache', 'policy'],
                              'stdout': 'python3-pyside6.qtwidgets:\n  Installed: (none)\n  Candidate: ' +
                              ('6.8.0-1' if apt else '(none)') + '\n'}]}
            apply(spec, 'cmd')
            checks = sdc._build_checks()
            ev = list(EVENTS)
            clips = sdc.clip_dep_checks()
            command_cases.append({'spec': spec, 'checks': [check_meta(c) for c in checks],
                                  'clips': [check_meta(c) for c in clips], 'events': ev})

# ── run_all_checks under fake systems ────────────────────────────────────
PW_OK = 'pw-cli\nCompiled with libpipewire 1.2.7\nLinked with libpipewire 1.2.7\n'
BASE_BINS = ['pactl', 'pw-link', 'pw-loopback', 'wireplumber', 'wpctl', 'pw-dump', 'pw-top',
             'bluetoothctl', 'pw-metadata', 'dbus-send', 'curl', 'pgrep', 'gh', 'pkexec']
SWH = {f'lad/usr/lib/ladspa/{p}': 10 for p in ('plate_1423.so', 'sc4m_1916.so', 'gate_1410.so')}
SYSTEMS = {
    'healthy': {
        'osrel': OSREL['fedora'], 'which': BASE_BINS + ['systemctl'],
        'files': {**SWH, 'lad/usr/lib64/ladspa/librnnoise_ladspa.so': 5,
                  'home/.local/share/pipewire/hrir_hesuvi/hrir.wav': 100,
                  'lad/usr/lib/x86_64-linux-gnu/ladspa/libdeep_filter_ladspa-0.5.6-x86_64-unknown-linux-gnu.so': 3,
                  'home/.ladspa/libdeep_filter_ladspa-0.10.1-x86_64-unknown-linux-gnu.so': 3},
        'runs': [{'prefix': ['systemctl', '--user', 'list-unit-files'], 'stdout': 'filter-chain.service enabled enabled\n'},
                 {'prefix': ['pactl', 'info'], 'stdout': 'Server Name: PulseAudio (on PipeWire 1.2.7)\n'},
                 {'prefix': ['pw-cli', '--version'], 'stdout': PW_OK},
                 {'prefix': ['gh', 'auth', 'status'], 'rc': 0}],
        'env': {'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/run/user/1000/bus'},
        'imports': ALL_IMPORTS, 'udev': True, 'libusb': True,
    },
    'broken': {
        'osrel': OSREL['arch'], 'which': ['pactl', 'wget', 'gst-inspect-1.0', 'ffmpeg', 'xdg-open', 'gsettings'],
        'files': {'lad/usr/lib/ladspa/plate_1423.so': 1, 'lad/usr/lib/ladspa/sc4m_1916.so': 1,
                  'home/.local/share/pipewire/hrir_hesuvi/hrir.wav': 0,
                  'home/.ladspa/libdeep_filter_ladspa.so': 1,
                  'lad/usr/lib64/ladspa/libdeep_filter_ladspa-9.9.9-x.so': 1},
        'dirs': ['lad/usr/lib/ladspa/gate_1410.so', 'lad/usr/lib64/ladspa/librnnoise_dir.so'],
        'runs': [{'prefix': ['systemctl'], 'stdout': '0 unit files listed.\n'},
                 {'prefix': ['pactl'], 'exc': 'timeout'},
                 {'prefix': ['pw-cli'], 'stdout': 'Compiled with libpipewire 0.3.80\n'},
                 {'prefix': ['/usr/bin/gst-inspect-1.0', 'pipewiresrc'], 'rc': 1},
                 {'prefix': ['/usr/bin/gst-inspect-1.0', 'appsrc'], 'rc': 0},
                 {'prefix': ['/usr/bin/gst-inspect-1.0', 'opusenc'], 'rc': 0},
                 {'prefix': ['/usr/bin/gst-inspect-1.0', 'pulsesrc'], 'rc': 0},
                 {'prefix': ['/usr/bin/gst-inspect-1.0', 'matroskamux'], 'rc': 0},
                 {'prefix': ['/usr/bin/gst-inspect-1.0', 'h264parse'], 'rc': 0},
                 {'prefix': ['/usr/bin/gst-inspect-1.0', 'x264enc'], 'rc': 1},
                 {'prefix': ['/usr/bin/gst-inspect-1.0', 'openh264enc'], 'exc': 'timeout'},
                 {'prefix': ['/usr/bin/gst-inspect-1.0', 'nvh264enc'], 'rc': 0}],
        'env': {'XDG_CURRENT_DESKTOP': 'ubuntu:GNOME'},
        'imports': ['babel', 'PySide6'], 'udev': 'raise', 'libusb': False, 'clips': True,
    },
    'distrobox': {
        'osrel': OSREL['arch'], 'init': 'dinit',
        'which': BASE_BINS + ['distrobox-host-exec', 'xrandr', 'gio'],
        'files': {'home/.ladspa/librnnoise_ladspa.so': 2,
                  'home/.config/dinit.d/pipewire-filter-chain': 1,
                  'home/.local/share/pipewire/hrir_hesuvi/hrir.wav': 1},
        'dirs': ['extra/lad'],
        'runs': [{'prefix': ['/usr/bin/distrobox-host-exec', 'sh', '-c', 'for d in'], 'stdout':
                  '/usr/lib/ladspa/plate_1423.so\n/usr/lib/ladspa/sc4m_1916.so\n\n  /usr/lib64/ladspa/gate_1410.so \n'},
                 {'prefix': ['/usr/bin/distrobox-host-exec', 'sh', '-c', 'command -v "$1" >/dev/null', 'sh', 'pkexec'], 'rc': 0},
                 {'prefix': ['/usr/bin/distrobox-host-exec', 'cat', '/etc/os-release'],
                  'stdout': 'NAME="Bazzite"\nID=Bazzite\nID_LIKE="fedora"\n'},
                 {'prefix': ['/usr/bin/distrobox-host-exec', 'sh', '-c', 'test -e'], 'rc': 0},
                 {'prefix': ['pactl'], 'rc': 1},
                 {'prefix': ['pw-cli'], 'stdout': 'libpipewire\nCompiled with libpipewire 1\nLinked with libpipewire x.1\nlibpipewire 1_0.5\n'},
                 {'prefix': ['gh'], 'rc': 1}],
        'env': {'CONTAINER_ID': 'arch', 'container': 'oci', 'LADSPA_PATH': '<ROOT>/extra/lad::<ROOT>/home/.ladspa',
                'DBUS_SESSION_BUS_ADDRESS': 'x'},
        'imports': ALL_IMPORTS, 'clips': True,
    },
    'nobridge': {
        'osrel': OSREL['ubuntu'], 'which': ['pactl', 'pkexec', 'apt-cache'],
        'files': {'lad/usr/lib64/ladspa/plate_1423.so': 1, 'lad/usr/lib64/ladspa/sc4m_1916.so': 1,
                  'lad/usr/lib/x86_64-linux-gnu/ladspa/gate_1410.so': 1},
        'runs': [{'prefix': ['apt-cache'], 'exc': 'notfound'},
                 {'prefix': ['pw-cli'], 'rc': 1, 'stdout': PW_OK}],
        'env': {'DISTROBOX_ENTER_PATH': '/usr/bin/distrobox-enter', 'DBUS_SESSION_BUS_ADDRESS': 'x'},
        'imports': ['pyudev', 'usb'], 'udev': False,
    },
    'flatpak': {
        'osrel': None, 'which': ['distrobox-host-exec', 'pw-top', 'gh'],
        'runs': [{'prefix': ['/usr/bin/distrobox-host-exec', 'sh', '-c', 'for d in'], 'rc': 1, 'stdout': '/usr/lib/ladspa/plate_1423.so\n'},
                 {'prefix': ['/usr/bin/distrobox-host-exec', 'sh'], 'exc': 'timeout'},
                 {'prefix': ['/usr/bin/distrobox-host-exec', 'cat'], 'rc': 1},
                 {'prefix': ['pw-cli'], 'stdout': 'libpipewire 0.9\n'},
                 {'prefix': ['gh'], 'exc': 'oserror'}],
        'env': {'FLATPAK_ID': 'io.github.asm'},
        'imports': [], 'clips': True,
    },
    'docker': {
        'osrel': OSREL['debian'], 'which': ['apt-cache', 'pactl'],
        'files': {'dockerenv': 0},
        'runs': [{'prefix': ['apt-cache'], 'stdout': 'Candidate: 6.4.2\n'},
                 {'prefix': ['pactl'], 'exc': 'oserror'},
                 {'prefix': ['systemctl'], 'exc': 'timeout'}],
        'env': {'container': 'docker'},
    },
}
PATTERNS = ['plate_1423.so', 'gate_1410.so', 'librnnoise*.so', 'libdeep_filter_ladspa*.so', 'libdeep_filter_ladspa-*.so', 'nope.so']
# (no pattern matches two files of one directory: iterdir order is the
# filesystem's, not reproducible between two temp dirs)
system_cases = []
for name, spec in SYSTEMS.items():
    apply(spec, 'sys_' + name)
    r1 = sdc.run_all_checks()
    r2 = sdc.run_all_checks()  # host LADSPA cache is not reset by run_all_checks
    finds = {p: (norm(sdc._find_ladspa_plugin(p)) if sdc._find_ladspa_plugin(p) else None) for p in PATTERNS}
    best = sdc._find_best_deepfilter_ladspa()
    helpers = {
        'in_container': container.running_in_container(),
        'host_exec': container.host_exec(),
        'host_distro': container.host_distro(),
        'host_is_immutable': container.host_is_immutable(),
        'container_env': bug_reporter._detect_container_env(),
    }
    system_cases.append({
        'name': name, 'spec': spec,
        'results': [{'name': r.name, 'ok': r.ok} for r in r1],
        'results2': [{'name': r.name, 'ok': r.ok} for r in r2],
        'failing': [r.name for r in sdc.failing(r1)],
        'failing_optional': [r.name for r in sdc.failing(r1, sdc.Severity.OPTIONAL)],
        'failing_blocking': [r.name for r in sdc.failing(r1, sdc.Severity.BLOCKING)],
        'finds': finds, 'best_deepfilter': norm(best) if best else None,
        'helpers': helpers, 'events': list(EVENTS),
    })

# ── dialog install flows (fake QProcess, fake I18n) ──────────────────────
TEMPLATES = {'sysdeps_no_path_for': 'no_path_for[{names}]',
             'sysdeps_immutable_blocked': 'immutable_blocked[{host}|{names}]'}


class FakeI18n:
    @staticmethod
    def translate(section, key):
        return TEMPLATES.get(key, key)


class FakeSignal:
    def __init__(self):
        self.cbs = []

    def connect(self, cb):
        self.cbs.append(cb)


FLOW = {}


class FakeQProcess:
    ProcessChannelMode = QProcess.ProcessChannelMode

    def __init__(self, parent=None):
        self.finished = FakeSignal()
        self.prog, self.args, self.out = None, [], ''

    def setProcessChannelMode(self, m):
        pass

    def setProgram(self, p):
        self.prog = p

    def setArguments(self, a):
        self.args = list(a)

    def readAll(self):
        return self.out.encode()

    def start(self):
        FLOW['events'].append(['elevate', [self.prog, *self.args]])
        code, self.out = FLOW['outcomes'].pop(0) if FLOW['outcomes'] else (0, '')
        for cb in self.finished.cbs:
            cb(code, None)


class FakeSelf:
    _running_processes = []

    def __init__(self, results, host_id):
        self._results = results
        self._host_distro_id = host_id
        self._status_lbl = types.SimpleNamespace(setText=lambda t: FLOW['events'].append(['status', t]))

    def _set_busy(self, b):
        FLOW['events'].append(['busy', b])

    def _refresh(self):
        FLOW['events'].append(['refresh'])

    def _start_user_cmds(self, cmds):
        FLOW['events'].append(['user', [list(c) for c in cmds]])
        sdd.SystemDepsDialog._on_user_cmds_result(self)

    def _run_with_pkexec(self, *a, **k):
        return sdd.SystemDepsDialog._run_with_pkexec(self, *a, **k)


sdd.QProcess = FakeQProcess
sdd.I18n = FakeI18n

M404 = 'error: failed retrieving file \'swh-plugins.pkg\' from mirror : The requested URL returned error: 404\n'
NATIVE_FED = {'osrel': OSREL['fedora'], 'which': ['pkexec']}
NATIVE_ARCH = {'osrel': OSREL['arch'], 'which': ['pkexec']}
BOX = {'osrel': OSREL['arch'], 'which': ['distrobox-host-exec', 'pkexec'],
       'env': {'CONTAINER_ID': 'arch'},
       'runs': [{'prefix': ['/usr/bin/distrobox-host-exec', 'cat'], 'stdout': 'ID=bazzite\n'},
                {'prefix': ['/usr/bin/distrobox-host-exec', 'sh', '-c', 'test -e'], 'rc': 0}]}
BOX_MUTABLE = {**BOX, 'runs': [{'prefix': ['/usr/bin/distrobox-host-exec', 'cat'], 'stdout': 'ID=arch\n'},
                               {'prefix': ['/usr/bin/distrobox-host-exec', 'sh', '-c', 'test -e'], 'rc': 1}]}
BOX_NOHOST = {'osrel': OSREL['debian'], 'which': ['pkexec'], 'env': {'CONTAINER_ID': 'deb'}}
SWHN = 'LADSPA SWH plugins (plate_1423 / sc4m_1916 / gate_1410)'
FLOWS = [
    ('all', NATIVE_FED, [SWHN, 'rnnoise LADSPA plugin', 'udev rules', 'pactl CLI (pulseaudio-utils)',
                         'babel (python module)', 'D-Bus session bus', 'pw-top (pipewire CLI)'], []),
    ('all', NATIVE_FED, [SWHN, 'pactl CLI (pulseaudio-utils)', 'HRIR file (EAC_Default.wav)'], [(1, 'boom')]),
    ('all', NATIVE_ARCH, [SWHN, 'pactl CLI (pulseaudio-utils)', 'pulsectl (python module)',
                          'HRIR file (EAC_Default.wav)'], [(1, M404), (0, '')]),
    ('all', NATIVE_ARCH, [SWHN, 'pactl CLI (pulseaudio-utils)'], [(1, M404), (1, M404)]),
    ('all', NATIVE_ARCH, [SWHN], [(2, 'ECHEC DE RECUPERATION du fichier')]),
    ('all', {**NATIVE_ARCH, 'which': []}, [SWHN, 'udev rules'], []),
    ('all', BOX, [SWHN, 'udev rules', 'pkexec (polkit)', 'pactl CLI (pulseaudio-utils)'], []),
    ('all', BOX, ['pkexec (polkit)'], []),
    ('all', BOX_MUTABLE, [SWHN, 'pkexec (polkit)', 'filter-chain.service'], []),
    ('all', BOX_MUTABLE, [SWHN, 'pkexec (polkit)'], [(1, M404), (0, ''), (0, '')]),
    ('all', BOX_NOHOST, [SWHN, 'pkexec (polkit)'], []),
    ('all', {'osrel': OSREL['gentoo'], 'which': ['pkexec']},
     [SWHN, 'udev rules', 'pipewire-pulse running', 'D-Bus session bus'], []),
    ('all', {'osrel': OSREL['gentoo'], 'which': ['pkexec']}, [SWHN], []),
    ('all', NATIVE_FED, [], []),
    ('all', {'osrel': OSREL['ubuntu'], 'which': ['pkexec']}, ['rnnoise LADSPA plugin', SWHN, 'pyusb (python module)'], []),
    ('one:pactl CLI (pulseaudio-utils)', NATIVE_FED, ['pactl CLI (pulseaudio-utils)'], []),
    ('one:pactl CLI (pulseaudio-utils)', {**NATIVE_FED, 'which': []}, ['pactl CLI (pulseaudio-utils)'], []),
    ('one:HRIR file (EAC_Default.wav)', NATIVE_FED, ['HRIR file (EAC_Default.wav)'], []),
    ('one:D-Bus session bus', NATIVE_FED, ['D-Bus session bus'], []),
    ('one:udev rules', BOX, ['udev rules'], []),
    ('one:pkexec (polkit)', BOX_MUTABLE, ['pkexec (polkit)'], [(1, M404)]),
    ('one:pkexec (polkit)', BOX_NOHOST, ['pkexec (polkit)'], []),
    ('one:' + SWHN, BOX, [SWHN], [(5, 'nope')]),
    ('one:pulsectl (python module)', NATIVE_ARCH, ['pulsectl (python module)'], []),
    ('one:pipewire-pulse running', {**NATIVE_ARCH, 'init': 'dinit'}, ['pipewire-pulse running'], []),
]
flow_cases = []
for i, (action, spec, fails, outcomes) in enumerate(FLOWS):
    apply({**spec, 'clips': True}, f'flow{i}')
    checks = sdc._build_checks() + sdc.clip_dep_checks()
    results = [sdc.CheckResult(check=c, ok=c.name not in fails) for c in checks]
    host_id = sdd._host_distro() if sdd._running_in_container() else None
    FLOW.clear()
    FLOW.update(events=[], outcomes=list(outcomes))
    me = FakeSelf(results, host_id)
    EVENTS.clear()
    if action == 'all':
        sdd.SystemDepsDialog._install_all(me)
    else:
        target = next(r for r in results if r.name == action[4:])
        sdd.SystemDepsDialog._install_one(me, target)
    flow_cases.append({'action': action, 'spec': spec, 'fails': fails, 'outcomes': outcomes,
                       'host_id': host_id, 'events': FLOW['events']})

# ── pure dialog helpers ──────────────────────────────────────────────────
batch_inputs = [
    [],
    [['dnf', 'install', '-y', 'a'], ['dnf', 'install', '-y', 'b'], ['bash', '-c', 'x'], ['apt-get', 'install', '-y', 'c']],
    [['pacman', '-S', '--noconfirm', 'swh-plugins'], ['bash', '-c', 'y'], ['pacman', '-S', '--noconfirm', 'a', 'b'],
     ['zypper', 'in', 'q'], ['dnf', 'reinstall', '-y', 'arctis-sound-manager'], ['apt-get', 'install', '-y', 'z']],
    [['python3', '-m', 'pip', 'install', '--user', 'pulsectl']],
]
batch_cases = [{'in': b, 'out': sdd._batch_by_pkgmgr(b)} for b in batch_inputs]
user_inputs = [None, [], ['asm-setup'], ['asm-cli', 'udev'], ['paru', '-S', 'x'], ['systemctl', '--user', 'restart'],
               ['pip', 'install', '--user', 'x'], ['pip3', 'install', 'x'], ['pip3', '--user'],
               ['python3', '-m', 'pip', 'install', '--user', 'x'], ['python3', '-m', 'pip', 'install', 'x'],
               ['python3', '--user'], ['sh', '-c', 'x'], ['pacman', '-S', 'x'], ['bash', '-c', 'asm-setup']]
user_cases = [{'in': u, 'out': sdd._is_user_run(u)} for u in user_inputs]
immutable_cases = []
for imm in (False, True):
    for hid in (None, '', 'bazzite', 'Bazzite', 'fedora', 'steamos', 'arch', 'bluefin'):
        sdd._host_is_immutable = lambda imm=imm: imm
        immutable_cases.append({'immutable': imm, 'id': hid, 'out': sdd._immutable_host_script(hid)})
marker_cases = []
for content, ver in [(None, '1.7.15'), ('1.7.15', '1.7.15'), ('1.7.15\n', '1.7.15'), ('1.7.14', '1.7.15'),
                     ('  1.7.15 \n\n', '1.7.15'), ('', ''), ('1.7.15', 'dev')]:
    p = real_Path(TMP) / 'marker'
    if p.exists():
        p.unlink()
    if content is not None:
        p.write_text(content)
    sdd._SKIP_MARKER = p
    sdd.project_version = lambda ver=ver: ver
    marker_cases.append({'content': content, 'version': ver, 'out': sdd._skip_marker_matches_version()})
regex_inputs = ['', 'error: failed retrieving file', 'The requested URL returned error: 404',
                'RETURNED ERROR: 404', 'error: failed to retrieve some files', 'échec de récupération',
                'echec de recuperation', 'erreur lors de la recuperation', 'erreur\nrecuperation',
                'error: transaction failed to retrieve', 'Transaction aborted: failed; could not retrieve',
                'returned error: 403', 'could not satisfy dependencies']
regex_cases = [{'in': s, 'out': bool(sdd._PACMAN_MIRROR_ERROR_RE.search(s))} for s in regex_inputs]
copy_cases = []
for argv in [None, ['dnf', 'install', '-y', 'x'], ['asm-setup'], sdc._RNNOISE_LADSPA_SOURCE_BUILD,
             ['python3', '-m', 'pip', 'install', '--user', 'ruamel.yaml'], ['sh', '-c', "it's $(x)"],
             ['apt-get', 'install', '-y', ''], ['pacman', '-S', '--noconfirm', 'a b', 'ü']]:
    for inc in (False, True):
        for host in (False, True):
            out = []
            sdd._running_in_container = lambda inc=inc: inc
            fake = types.SimpleNamespace(_copy_line=lambda line, b=None: out.append(line))
            sdd._DepRow._copy_command(fake, argv, None, is_host_scope=host)
            copy_cases.append({'argv': argv, 'in_container': inc, 'host': host, 'out': out[0] if out else None})

# restore
shutil.which = real_which
subprocess.run = real_run
os.getuid = real_getuid
for k, v in saved_env.items():
    if v is None:
        os.environ.pop(k, None)
    else:
        os.environ[k] = v
shutil.rmtree(TMP, ignore_errors=True)

out = Path(__file__).parent / 'parity.json'
out.write_text(json.dumps({
    'distro': distro_cases, 'commands': command_cases, 'systems': system_cases, 'flows': flow_cases,
    'batch': batch_cases, 'user_run': user_cases, 'immutable': immutable_cases, 'marker': marker_cases,
    'mirror': regex_cases, 'copy': copy_cases, 'script_line': sdd._IMMUTABLE_HOST_SCRIPTS,
}, indent=1, ensure_ascii=False))
print(len(distro_cases), len(command_cases), len(system_cases), len(flow_cases), '->', out)
