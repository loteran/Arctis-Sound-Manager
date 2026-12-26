"""Writes parity.json: service_control.py's decisions and exact argv under a
fake init system, fake PATH and fake subprocess. Never runs a real command.
Run from the repo root: python3 go/internal/svc/testdata/gen_parity.py"""
import itertools
import json
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, 'src')
from arctis_sound_manager import audio_reconfig, init_system, pw_utils  # noqa: E402
from arctis_sound_manager import service_control as sc  # noqa: E402

INITS = ['systemd', 'dinit', 'unknown']
WHICH = [['systemctl', 'dinitctl'], ['systemctl'], ['dinitctl'], []]
RESPONSES = {
    'ok': [{'rc': 0}],
    'fail': [{'rc': 1, 'stderr': ' boom \n'}],
    'notfound': [{'exc': 'notfound'}],
    'timeout': [{'exc': 'timeout'}],
    'oserror': [{'exc': 'oserror'}],
    'ok_then_fail': [{'rc': 0}, {'rc': 3}],
    'active': [{'rc': 0, 'stdout': 'active\n'}],
    'active_ws': [{'rc': 3, 'stdout': '  active \n'}],
    'inactive': [{'rc': 3, 'stdout': 'inactive\n'}],
    'enabled': [{'rc': 0, 'stdout': 'enabled\n'}],
    'started': [{'rc': 0, 'stdout': 'Service: x\n    State: STARTED\n'}],
    'stopped': [{'rc': 1, 'stdout': '    State: STOPPED\n'}],
    'nr3': [{'rc': 0, 'stdout': 'NRestarts=3\n'}],
    'nr_ws': [{'rc': 0, 'stdout': 'Foo=1\r\nNRestarts= 7 \n'}],
    'nr_bad': [{'rc': 0, 'stdout': 'NRestarts=[not set]\n'}],
    'nr_us': [{'rc': 0, 'stdout': 'NRestarts=1_0\nNRestarts=4'}],
    'nr_plus': [{'rc': 0, 'stdout': 'NRestarts=+4'}],
    'nr_none': [{'rc': 0, 'stdout': 'X=1\n'}],
}
OPS = []
for svcs in [('filter-chain',), ('wireplumber',), ('pipewire', 'filter-chain', 'arctis-manager'),
             ('arctis-gui',), ('arctis-gui', 'arctis-video-router'), ('some-other',), ()]:
    for kw in [{}, {'force': True}, {'timeout': 15, 'capture': True}]:
        for coalesce in ([True, False, 'raise'] if svcs == ('filter-chain',) else [True]):
            OPS.append({'op': 'restart', 'services': list(svcs), 'kw': kw, 'coalesce': coalesce})
for verb in ['start', 'stop']:
    for svcs in [('filter-chain',), ('arctis-gui',), ('pipewire', 'wireplumber')]:
        OPS.append({'op': verb, 'services': list(svcs), 'kw': {'timeout': 5.5}})
        OPS.append({'op': verb, 'services': list(svcs), 'kw': {}})
for s in ['arctis-manager', 'arctis-gui', 'filter-chain']:
    OPS.append({'op': 'enable', 'service': s, 'now': False})
    OPS.append({'op': 'enable', 'service': s, 'now': True})
    OPS.append({'op': 'disable', 'service': s})
    OPS.append({'op': 'is_active', 'service': s})
    OPS.append({'op': 'is_enabled', 'service': s})
    OPS.append({'op': 'nrestarts', 'service': s})
    for d in [1.0, 0.25]:
        OPS.append({'op': 'restart_detached', 'services': [s, 'wireplumber'], 'delay': d})
OPS.append({'op': 'restart_detached', 'services': ['arctis-gui'], 'delay': 1.0})
OPS.append({'op': 'daemon_reload'})
OPS.append({'op': 'run_raw', 'argv': ['dinitctl', 'status', 'arctis-gui'], 'timeout': 10.0})
OPS.append({'op': 'run_raw', 'argv': ['systemctl', '--user', 'status'], 'timeout': None})

RESP_FOR = {
    'is_active': ['active', 'active_ws', 'inactive', 'started', 'stopped', 'timeout', 'notfound'],
    'is_enabled': ['enabled', 'inactive', 'timeout', 'oserror'],
    'nrestarts': ['nr3', 'nr_ws', 'nr_bad', 'nr_us', 'nr_plus', 'nr_none', 'timeout'],
    'run_raw': ['ok', 'fail', 'notfound', 'timeout'],
}
DEFAULT_RESP = ['ok', 'fail', 'notfound', 'timeout', 'oserror', 'ok_then_fail']
DINIT_ENABLED = {'arctis-manager'}


def run_case(init, which, op, resp_name):
    events = []
    responses = list(RESPONSES[resp_name])

    def fake_which(name, *a, **k):
        return f'/usr/bin/{name}' if name in which else None

    def fake_run(argv, **kw):
        events.append({'ev': 'run', 'argv': list(argv), 'timeout': kw.get('timeout'),
                       'capture': bool(kw.get('capture_output', False))})
        r = responses.pop(0) if len(responses) > 1 else responses[0]
        exc = r.get('exc')
        if exc == 'notfound':
            raise FileNotFoundError(argv[0])
        if exc == 'timeout':
            raise subprocess.TimeoutExpired(argv, kw.get('timeout'))
        if exc == 'oserror':
            raise OSError('boom')
        return subprocess.CompletedProcess(argv, r['rc'], r.get('stdout', ''), r.get('stderr', ''))

    def fake_popen(argv, **kw):
        events.append({'ev': 'spawn', 'argv': list(argv)})

    def coalesce():
        events.append({'ev': 'coalesce'})
        if op.get('coalesce') == 'raise':
            raise RuntimeError('x')
        return op.get('coalesce', True)

    sc._ABS_EXE_CACHE.clear()
    sc.detect_init = lambda: init
    shutil.which = fake_which
    sc.subprocess.run = fake_run
    sc.subprocess.Popen = fake_popen
    sc._should_restart_filter_chain_now = coalesce
    audio_reconfig.begin = lambda *a, **k: events.append({'ev': 'begin'})
    pw_utils.quiesce_filter_chain = lambda *a, **k: events.append({'ev': 'quiesce'})

    def dinit_enabled(s):
        events.append({'ev': 'dinit_enabled', 'svc': s})
        return s in DINIT_ENABLED
    init_system.is_dinit_service_enabled = dinit_enabled

    name = op['op']
    if name in ('restart', 'start', 'stop'):
        res = getattr(sc, name)(*op['services'], **op['kw'])
    elif name == 'enable':
        res = sc.enable(op['service'], now=op['now'])
    elif name in ('disable', 'is_active', 'is_enabled', 'nrestarts'):
        res = getattr(sc, name)(op['service'])
    elif name == 'restart_detached':
        res = sc.restart_detached(*op['services'], delay=op['delay'])
    elif name == 'daemon_reload':
        res = sc.daemon_reload()
    elif name == 'run_raw':
        r = sc.run_raw(op['argv'], timeout=op['timeout'])
        res = None if r is None else {'rc': r.returncode, 'stdout': r.stdout, 'stderr': r.stderr}
    return {'init': init, 'which': which, 'op': op, 'responses': RESPONSES[resp_name],
            'events': events, 'result': res}


real_which = shutil.which
cases = []
for init, which, op in itertools.product(INITS, WHICH, OPS):
    for resp in RESP_FOR.get(op['op'], DEFAULT_RESP):
        cases.append(run_case(init, which, op, resp))
shutil.which = real_which
out = Path(__file__).parent / 'parity.json'
out.write_text(json.dumps(cases))
print(len(cases), 'cases ->', out)
