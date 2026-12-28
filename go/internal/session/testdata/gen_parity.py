"""Writes parity.json: idle_detect.active_channels on synthetic pw-dumps,
IdleTracker sequences, format_now_playing, and DesktopSession queries
against a scripted fake D-Bus (DesktopSession._call replaced; no real bus).
Run from the repo root: python3 go/internal/session/testdata/gen_parity.py"""
import json
import random
import sys
from pathlib import Path

sys.path.insert(0, 'src')
from arctis_sound_manager import desktop_session as dsmod  # noqa: E402
from arctis_sound_manager.idle_detect import IdleTracker, active_channels  # noqa: E402

rng = random.Random(5)
out = {}

# ── active_channels ─────────────────────────────────────────────────────────
SINKS = ['Arctis_Game', 'Arctis_Chat', 'Arctis_Media', 'Arctis_Aux', 'effect_input.sonar-game-eq',
         'effect_input.sonar-chat-eq', 'effect_input.sonar-media-eq', 'effect_input.sonar-aux-eq',
         'alsa_output.x', 'Arctis_Game_sink_out', '']


def ref(ids):
    r = rng.random()
    if r < 0.8:
        return rng.choice(ids)
    if r < 0.88:
        return float(rng.choice(ids))
    if r < 0.93:
        return str(rng.choice(ids))
    return rng.choice([None, True, 2.5])


dumps = []
for n in range(400):
    ids = list(range(1, rng.randint(2, 14)))
    dump = []
    for i in ids:
        props = {}
        if rng.random() < 0.9:
            props['node.name'] = rng.choice(SINKS + ['paplay', 'Discord'])
        if rng.random() < 0.5:
            props['media.class'] = rng.choice(['Stream/Output/Audio', 'Stream/Output/Audio',
                                               'Audio/Sink', 'Stream/Input/Audio'])
        if rng.random() < 0.3:
            props['node.virtual'] = rng.choice([True, False, '', 'true', 0, 1, None])
        info = {'props': props}
        if rng.random() < 0.9:
            info['state'] = rng.choice(['running', 'running', 'idle', 'suspended', None])
        node = {'type': 'PipeWire:Interface:Node', 'info': info}
        r = rng.random()
        node['id'] = i if r < 0.9 else rng.choice([float(i), str(i), None])
        if rng.random() < 0.03:
            node['info'] = None
        dump.append(node)
    for k in range(rng.randint(0, 16)):
        props = {'link.output.node': ref(ids), 'link.input.node': ref(ids)}
        if rng.random() < 0.05:
            del props['link.input.node']
        dump.append({'id': 100 + k, 'type': 'PipeWire:Interface:Link', 'info': {'props': props}})
    dump.append({'id': 999, 'type': 'PipeWire:Interface:Client', 'info': {}})
    rng.shuffle(dump)
    dumps.append({'dump': dump, 'active': sorted(active_channels(dump))})
dumps.append({'dump': [], 'active': []})
out['active_channels'] = dumps

# ── IdleTracker ─────────────────────────────────────────────────────────────
trackers = []
for n in range(300):
    args = rng.choice([(), (600.0, 60.0, 4), (30.0, 10.0, 2), (5.0, 0.0, 3)])
    t = IdleTracker(*args)
    now = rng.uniform(0, 1000)
    seq = []
    for _ in range(rng.randint(1, 120)):
        now += rng.choice([1.0, 5.0, 5.0, 30.0, 61.0, 700.0, 3700.0])
        if rng.random() < 0.08:
            r = t.wake(now)
            seq.append({'op': 'wake', 'now': now, 'ret': r, 'state': t.state, 'disarmed': t.disarmed})
        else:
            a = rng.random() < 0.4
            r = t.feed(now, a)
            seq.append({'op': 'feed', 'now': now, 'active': a, 'ret': r, 'state': t.state,
                        'disarmed': t.disarmed})
    trackers.append({'args': list(args), 'seq': seq})
out['idle_tracker'] = trackers

# ── format_now_playing ──────────────────────────────────────────────────────
VALS = [None, '', '  ', 'Song', ' Spaced Title ', 'A', 0, 5, True, ['A', 'B'], ['', 'C', None],
        [], ['X'], 'Café', 2.5, ['A', 3]]
fnp = []
for t in VALS:
    for a in VALS:
        md = {}
        if t is not None or rng.random() < 0.5:
            md['xesam:title'] = t
        if a is not None or rng.random() < 0.5:
            md['xesam:artist'] = a
        fnp.append({'md': md, 'text': dsmod.format_now_playing(md)})
out['format_now_playing'] = fnp

# ── DesktopSession with a scripted bus ──────────────────────────────────────


def fake_world():
    names = ['org.freedesktop.DBus', ':1.5']
    players = {}
    for p in rng.sample(['org.mpris.MediaPlayer2.spotify', 'org.mpris.MediaPlayer2.firefox.instance_1',
                         'org.mpris.MediaPlayer2.vlc', 'org.mpris.MediaPlayer2.mpv'], rng.randint(0, 4)):
        names.append(p)
        pl = {}
        if rng.random() < 0.9:
            pl['PlaybackStatus'] = rng.choice(['Playing', 'Paused', 'Stopped', 'Playing'])
        if rng.random() < 0.85:
            pl['Metadata'] = rng.choice([{}, {'xesam:title': 'T1'}, {'xesam:title': 'T2', 'xesam:artist': ['Art']},
                                         {'xesam:artist': ['Only']}, {'xesam:title': ' '}])
        players[p] = pl
    rng.shuffle(names)
    return {
        'names': rng.choice([names, names, names, None, 'raise']),
        'players': players,
        'display': rng.choice([['c2', '/org/freedesktop/login1/session/c2'], ['', '/'], None, 'raise',
                               ['c3', '/org/freedesktop/login1/session/c3']]),
        'hints': {p: {'LockedHint': rng.choice([True, False, False]), 'IdleHint': rng.choice([True, False, False])}
                  for p in rng.sample(['/org/freedesktop/login1/session/c2', '/org/freedesktop/login1/session/c3'],
                                      rng.randint(0, 2))},
        'screensaver': rng.choice([[True], [False], None, [], 'raise']),
    }


def answer(world, bus, dest, path, iface, member, body):
    if member == 'ListNames':
        v = world['names']
        if v == 'raise':
            raise TimeoutError('names')
        return None if v is None else [v]
    if member == 'GetActive':
        v = world['screensaver']
        if v == 'raise':
            raise TimeoutError('ss')
        return v
    if member == 'Get':
        piface, prop = body
        if dest in world['players']:
            pl = world['players'][dest]
            return [pl[prop]] if prop in pl else None
        if prop == 'Display':
            v = world['display']
            if v == 'raise':
                raise TimeoutError('display')
            return None if v is None else [v]
        if prop in ('LockedHint', 'IdleHint'):
            h = world['hints'].get(path)
            return None if h is None else [h[prop]]
    return None


sessions = []
for n in range(250):
    initial = fake_world()
    cur = [initial]
    s = dsmod.DesktopSession()
    calls = []

    async def fake_call(bus_type, destination, path, interface, member, signature='', body=None,
                        cur=cur, calls=calls):
        calls.append({'bus': bus_type.name.lower(), 'dest': destination, 'path': path,
                      'iface': interface, 'member': member, 'body': list(body or [])})
        return answer(cur[0], bus_type, destination, path, interface, member, body or [])
    s._call = fake_call
    ops = []
    for _ in range(rng.randint(1, 8)):
        if rng.random() < 0.3:
            cur[0] = fake_world()
            ops.append({'op': 'world', 'world': cur[0]})
            continue
        calls.clear()
        if rng.random() < 0.5:
            r = s.now_playing()
            ops.append({'op': 'now_playing', 'ret': r, 'calls': list(calls)})
        else:
            r = s.user_away()
            ops.append({'op': 'user_away', 'ret': r, 'calls': list(calls)})
    s.close()
    sessions.append({'world': initial, 'ops': ops})
out['desktop_session'] = sessions

p = Path(__file__).parent / 'parity.json'
p.write_text(json.dumps(out))
print({k: len(v) for k, v in out.items()}, '->', p)
