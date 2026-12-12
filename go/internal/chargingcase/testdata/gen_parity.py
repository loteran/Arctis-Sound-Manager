"""Writes parity.json: charging_case.py's parsing, interface choice, status
category and the monitor's poll loop driven against a fake pyusb device.
No real USB access.
Run from the repo root: python3 go/internal/chargingcase/testdata/gen_parity.py"""
import json
import random
import sys
import types
from pathlib import Path

sys.path.insert(0, 'src')
import usb.core  # noqa: E402
import usb.util  # noqa: E402

from arctis_sound_manager import charging_case as cc  # noqa: E402
from arctis_sound_manager.config import ChargingCaseConfig  # noqa: E402

rng = random.Random(9)
out = {}


def pairs(d):
    return [[k, v] for k, v in d.items()]


def rand_frame():
    r = rng.random()
    n = rng.choice([0, 1, 2, 3, 6, 7, 64])
    frame = [rng.randrange(256) for _ in range(n)]
    if frame:
        frame[0] = rng.choice([cc.CMD_BATTERY, cc.CMD_BUDS_IN_CASE, cc.CMD_LID, 0xB7, 0x01, frame[0]])
    if r < 0.7:
        for i in range(1, len(frame)):
            frame[i] = rng.choice([0, 1, 2, 3, 50, 100, 101, 255, rng.randrange(256)])
    return frame


frames = []
for _ in range(3000):
    f = rand_frame()
    frames.append({'frame': f, 'parsed': pairs(cc.parse_frame(f))})
out['parse_frame'] = frames

ci = []
for _ in range(300):
    pages = {}
    for n in rng.sample(range(6), rng.randint(0, 5)):
        pages[n] = rng.choice([None, 0xFFC0, 0xFFC1, 0x000C, 0xFF00])
    page = rng.choice([None, 0xFFC0, 0xFFC1])
    case = ChargingCaseConfig(product_ids=[0x12], hid_usage_page=page, command_interface_index=rng.randint(0, 4))
    ci.append({'pages': [[k, v] for k, v in pages.items()], 'page': page, 'index': case.command_interface_index,
               'chosen': cc.choose_interface(pages, case)})
out['choose_interface'] = ci

KEYS = ['case_left_battery_charge', 'case_left_charging_status', 'case_right_battery_charge',
        'case_right_charging_status', 'case_battery_charge', 'case_charging_status', 'buds_in_case',
        'case_lid_status']
sc = []
for _ in range(400):
    st = {}
    for k in rng.sample(KEYS, rng.randint(0, len(KEYS))):
        if k == 'buds_in_case':
            st[k] = rng.choice(['both', 'left', 'right', 'none', None])
        elif k.endswith('_charge'):
            st[k] = rng.randint(0, 100)
        else:
            st[k] = rng.choice(['charging', 'discharging', 'open'])
    w = cc.without_unseated_buds(st)
    sc.append({'state': pairs(st), 'without': pairs(w), 'category': pairs(cc.status_category(w))})
out['status'] = sc

# ── monitor poll loop with a fake device ────────────────────────────────────
events = []


class FakeTimeout(usb.core.USBTimeoutError):
    def __init__(self):
        Exception.__init__(self, 'timeout')


class FakeDevice:
    def __init__(self, script):
        self.s = script
        self.reads = list(script['reads'])

    def get_active_configuration(self):
        dev = self

        class Cfg:
            def __getitem__(self, key):
                iface, alt = key
                if iface not in dev.s['interfaces']:
                    raise KeyError(key)
                return types.SimpleNamespace(iface=iface)
        return Cfg()

    def is_kernel_driver_active(self, iface):
        events.append(['kernel_active?', iface])
        return self.s['kernel_active']

    def detach_kernel_driver(self, iface):
        events.append(['detach', iface])

    def attach_kernel_driver(self, iface):
        events.append(['attach', iface])

    def ctrl_transfer(self, rt, req, value, index, data):
        events.append(['ctrl', rt, req, value, index, data[0], len(data), sum(data[1:])])

    def read(self, addr, size, timeout):
        events.append(['read', addr, size, timeout])
        r = self.reads.pop(0) if self.reads else 'timeout'
        if r == 'timeout':
            raise FakeTimeout()
        if r == 'error':
            raise usb.core.USBError('gone', None, 19)
        return r


monitors = []
for n in range(250):
    events.clear()
    pid = rng.choice([0x12E0, 0x12E1])
    case = ChargingCaseConfig(product_ids=[0x12E0, 0x12E1], hid_usage_page=rng.choice([None, 0xFFC0]),
                              command_interface_index=rng.choice([0, 3]))
    pages = {i: rng.choice([0xFFC0, 0xFFC1, None]) for i in rng.sample(range(5), rng.randint(0, 4))}
    reads = []
    polls = rng.randint(1, 6)
    for _ in range(polls * 3):
        for _ in range(rng.randint(0, 4)):
            r = rng.random()
            if r < 0.15:
                reads.append('timeout')
            elif r < 0.17:
                reads.append('error')
            elif r < 0.25:
                reads.append([])
            else:
                f = rand_frame()
                if f and rng.random() < 0.6:
                    f = [rng.choice(list(cc.COMMANDS))] + [rng.choice([0, 1, 1, 2, 40, 100, 120]) for _ in range(63)]
                reads.append(f)
    script = {
        'present': rng.random() < 0.95,
        'interfaces': [i for i in range(5) if rng.random() < 0.9],
        'has_in': rng.random() < 0.95,
        'kernel_active': rng.random() < 0.5,
        'reads': reads,
        'polls': polls,
    }
    dev = FakeDevice(script)
    usb.core.find = lambda **kw: (events.append(['find', kw['idVendor'], kw['idProduct']])
                                  or (dev if script['present'] else None))
    usb.util.find_descriptor = lambda intf, custom_match=None: (
        types.SimpleNamespace(bEndpointAddress=0x84, wMaxPacketSize=64) if script['has_in'] else None)
    usb.util.claim_interface = lambda d, i: events.append(['claim', i])
    usb.util.release_interface = lambda d, i: events.append(['release', i])
    usb.util.dispose_resources = lambda d: events.append(['dispose'])
    profile = types.SimpleNamespace(vendor_id=0x1038, charging_case=case)
    mon = cc.ChargingCaseMonitor(lambda: [profile])
    mon.logger = types.SimpleNamespace(info=lambda *a: None, warning=lambda *a: events.append(['warning']),
                                       debug=lambda *a: None)
    mon._interface_pages = lambda device: pages
    snapshots = []

    class Stop:
        def __init__(self):
            self.flag = False

        def is_set(self):
            return self.flag

        def wait(self, t):
            events.append(['wait', t])
            snapshots.append({'state': pairs(mon._state.get(pid, {})), 'state_for': pairs(mon.state_for(profile))})
            if len(snapshots) >= script['polls']:
                self.flag = True
            return self.flag
    mon._workers[pid] = Stop()
    mon._run(0x1038, pid, case, mon._workers[pid])
    monitors.append({'pid': pid, 'case': {'product_ids': case.product_ids, 'page': case.hid_usage_page,
                                          'index': case.command_interface_index},
                     'pages': [[k, v] for k, v in pages.items()], 'script': script,
                     'events': list(events), 'snapshots': snapshots,
                     'after': pairs(mon._state.get(pid, {})), 'workers_after': len(mon._workers)})
out['monitor'] = monitors

p = Path(__file__).parent / 'parity.json'
p.write_text(json.dumps(out))
print({k: len(v) for k, v in out.items()}, '->', p)
