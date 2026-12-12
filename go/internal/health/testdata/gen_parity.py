"""Writes parity.json: audio_health / core_health / core_status driven with
fake clocks, a fake restart function, a fake service probe, a fake xrun
sampler and a fake logger. Never touches a real service.
Run from the repo root: python3 go/internal/health/testdata/gen_parity.py"""
import asyncio
import json
import random
import sys
import types
from pathlib import Path

sys.path.insert(0, 'src')
import usb.core  # noqa: E402

from arctis_sound_manager import core_health, core_status, pw_utils  # noqa: E402
from arctis_sound_manager import service_control  # noqa: E402
from arctis_sound_manager.audio_health import AudioHealth  # noqa: E402

rng = random.Random(11)
out = {}

# ── AudioHealth sequences ───────────────────────────────────────────────────
seqs = []
for n in range(300):
    script = []
    restarts = []
    mono = [rng.uniform(0, 5000)]
    wall = [rng.uniform(1.6e9, 1.9e9)]

    def restart_fn(what):
        r = restarts.pop(0) if restarts else True
        if r == 'raise':
            raise RuntimeError('boom')
        return r

    h = AudioHealth(clock=lambda: mono[0], restart_fn=restart_fn, wall_clock=lambda: wall[0])
    steps = []
    for _ in range(rng.randint(5, 60)):
        mono[0] += rng.choice([2.0, 5.0, 5.0, 30.0, 300.0, 700.0, 4000.0])
        wall[0] += rng.choice([0.0000004, 0.0000005, 0.0000006, 1.5, 2.25, 0.1234567])
        kind = rng.choices(['dump', 'pulse', 'step', 'repair'], [12, 2, 1, 1])[0]
        op = {'kind': kind, 'mono': mono[0], 'wall': wall[0]}
        if kind == 'dump':
            op['ok'] = rng.random() < 0.3
            op['auto'] = rng.random() < 0.85
            op['explicit_now'] = rng.random() < 0.5
            ret = h.record_pw_dump(op['ok'], now=mono[0] if op['explicit_now'] else None,
                                   auto_repair=op['auto'])
            if ret and rng.random() < 0.8:
                op['run'] = True
                op['restart'] = [rng.choice([True, True, False, 'raise'])]
                restarts[:] = list(op['restart'])
                h.run_step(ret, True)
        elif kind == 'pulse':
            op['total'] = rng.randint(0, 6)
            h.record_pulse_timeouts(op['total'])
            ret = None
        elif kind == 'step':
            op['what'] = rng.choice(['filter-chain', 'wireplumber'])
            op['auto'] = rng.random() < 0.5
            op['restart'] = [rng.choice([True, False, 'raise'])]
            restarts[:] = list(op['restart'])
            ret = h.run_step(op['what'], op['auto'])
        else:
            op['restart'] = [rng.choice([True, False, 'raise']) for _ in range(2)]
            restarts[:] = list(op['restart'])
            ret = json.dumps(h.repair_now())
        op['ret'] = ret
        op['state'] = h.state
        op['failures'] = h.consecutive_failures
        op['last_repair'] = h.last_repair_json()
        steps.append(op)
    seqs.append(steps)
out['audio_health'] = seqs

# ── audio_health_json ───────────────────────────────────────────────────────
hj = []


class Eng(core_health.HealthMixin):
    pass


for n in range(200):
    e = Eng()
    h = AudioHealth(clock=lambda: 0.0, restart_fn=lambda w: True, wall_clock=lambda: 1.7e9 + n * 0.37)
    for _ in range(rng.randint(0, 4)):
        h.record_pw_dump(False, now=float(_))
    if rng.random() < 0.4:
        h.run_step('wireplumber', rng.random() < 0.5)
    e._audio_health = h
    absent = rng.random() < 0.3
    e.device_config = None if absent else object()
    e.usb_device = None
    online = rng.choice([True, False, 'raise'])

    def is_online(online=online):
        if online == 'raise':
            raise RuntimeError('x')
        return online
    e.is_device_online = is_online
    transport = rng.choice([None, 'libusb', 'hidraw', 'other', 'missing'])
    if transport != 'missing':
        e.usb_transport_active = transport
    fc = rng.choice(['ok', 'down', 'missing'])
    if fc != 'missing':
        e._filter_chain_state = fc
    findings = rng.choice([None, [], ['a "quoted" é message', "x='y'\n"], 'missing'])
    if findings != 'missing':
        e._settings_findings = findings
    hj.append({'absent': absent, 'online': online, 'transport': transport, 'fc': fc,
               'findings': findings, 'failures': h.consecutive_failures,
               'wall': 1.7e9 + n * 0.37, 'repair': h.last_repair_json(),
               'json': e.audio_health_json()})
out['health_json'] = hj

# ── _audio_health_tick ──────────────────────────────────────────────────────
ticks = []
for n in range(80):
    e = Eng()
    clk = [rng.uniform(0, 100)]
    events = []
    restart_res = [True]

    def restart_fn(what):
        events.append({'ev': 'restart', 'what': what})
        return restart_res[0]

    e._audio_health = AudioHealth(clock=lambda: clk[0], restart_fn=restart_fn, wall_clock=lambda: 1.7e9)
    e.general_settings = types.SimpleNamespace(auto_repair_audio=rng.random() < 0.8)
    e.logger = types.SimpleNamespace(warning=lambda *a: None)
    pulse = [0]
    active = [True]

    class Q:
        def stats(self):
            return pulse[0], None
    core_health.get_queue = lambda: Q()
    core_health.time = types.SimpleNamespace(monotonic=lambda: clk[0])

    def is_active(s):
        events.append({'ev': 'is_active', 'svc': s})
        return active[0]
    service_control.is_active = is_active
    seq = []
    for _ in range(rng.randint(3, 40)):
        clk[0] += rng.choice([5.0, 5.0, 10.0, 31.0])
        pulse[0] += rng.choice([0, 0, 0, 1])
        active[0] = rng.random() < 0.7
        restart_res[0] = rng.random() < 0.7
        ok = rng.random() < 0.5
        events.clear()
        asyncio.run(e._audio_health_tick(ok))
        seq.append({'clock': clk[0], 'pulse': pulse[0], 'active': active[0], 'restart_ok': restart_res[0],
                    'pw_ok': ok, 'events': list(events), 'fc': e._filter_chain_state,
                    'state': e._audio_health.state})
    ticks.append({'auto': e.general_settings.auto_repair_audio, 'seq': seq})
out['ticks'] = ticks

# ── _xrun_watch_loop ────────────────────────────────────────────────────────
xr = []
real_sleep = asyncio.sleep
for n in range(150):
    iters = []
    names = ['effect_input.sonar-game-eq', 'virtual-surround-7.1-hesuvi', 'sonar-chat']
    counts = {k: rng.randint(0, 50) for k in names}
    for _ in range(rng.randint(1, 25)):
        r = rng.random()
        if r < 0.08:
            sample = 'raise'
        elif r < 0.15:
            sample = {}
        else:
            for k in names:
                c = rng.random()
                if c < 0.1:
                    counts[k] = rng.randint(0, 3)          # node recreated
                elif c < 0.6:
                    counts[k] += rng.randint(0, 3)
            sample = {k: v for k, v in counts.items() if rng.random() < 0.9}
        iters.append({'quantum': rng.choice([0, 0, 0, 0, 1024]), 'sample': sample})

    class X(core_status.StatusMixin):
        pass
    x = X()
    x._stopping = False
    x.general_settings = types.SimpleNamespace(pipewire_quantum=0)
    x.logger = types.SimpleNamespace(debug=lambda *a: None, warning=lambda *a: None)
    state = {'i': -1, 'notified_at': []}

    async def fake_sleep(period, *a, **k):
        state['i'] += 1
        if state['i'] >= len(iters):
            x._stopping = True
            raise asyncio.CancelledError
        x.general_settings.pipewire_quantum = iters[state['i']]['quantum']

    def sample(frags):
        assert frags == ("virtual-surround-7.1-hesuvi", "sonar-")
        s = iters[state['i']]['sample']
        if s == 'raise':
            raise RuntimeError('pw-top')
        return dict(s)
    pw_utils.get_xrun_counts = sample
    x._notify_xruns = lambda: state['notified_at'].append(state['i'])
    core_status.asyncio = types.SimpleNamespace(sleep=fake_sleep, get_running_loop=asyncio.get_running_loop,
                                                CancelledError=asyncio.CancelledError)
    try:
        asyncio.run(x._xrun_watch_loop(period=1.0))
    except asyncio.CancelledError:
        pass
    xr.append({'iters': iters, 'notified_at': state['notified_at']})
core_status.asyncio = asyncio
out['xrun'] = xr

# _notify_xruns argv
calls = []
import subprocess  # noqa: E402
real_run = subprocess.run
subprocess.run = lambda argv, **kw: calls.append({'argv': argv, 'timeout': kw.get('timeout')})
core_status.StatusMixin._notify_xruns(types.SimpleNamespace(logger=None))
subprocess.run = real_run
out['notify'] = calls[0]

# ── status poll notes ───────────────────────────────────────────────────────
notes = []
for n in range(60):
    logs = []

    class S(core_status.StatusMixin):
        def _interface_kernel_driver(self, dev, num):
            return self._driver

        def _command_interface_number(self):
            return 3
    s = S()
    s.logger = types.SimpleNamespace(warning=lambda fmt, *a: logs.append(('warning', fmt % a)),
                                     info=lambda fmt, *a: logs.append(('info', fmt % a)))
    has_dev = rng.random() < 0.6
    s.usb_device = object() if has_dev else None
    s.device_config = object() if has_dev and rng.random() < 0.8 else None
    s._driver = rng.choice(['usbhid', None, 'hid-steelseries'])
    evs = []
    for _ in range(rng.randint(1, 120)):
        logs.clear()
        if rng.random() < 0.93:
            errno = rng.choice([110, 16, 19, None, 5])
            exc = usb.core.USBError('err', None, errno)
            s._note_status_poll_error(exc)
            evs.append({'kind': 'error', 'errno': errno, 'repr': repr(exc), 'logs': list(logs)})
        else:
            s._note_status_poll_ok()
            evs.append({'kind': 'ok', 'logs': list(logs)})
    notes.append({'driver_known': s.usb_device is not None and s.device_config is not None,
                  'driver': s._driver, 'events': evs})
out['status_notes'] = notes

p = Path(__file__).parent / 'parity.json'
p.write_text(json.dumps(out))
print({k: len(v) for k, v in out.items() if isinstance(v, list)}, '->', p)
