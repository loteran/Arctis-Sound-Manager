"""Parity cases for internal/core (run from the repo root)."""
import itertools, json, os, sys, tempfile, types
sys.path.insert(0, 'src')
tmp = tempfile.mkdtemp()
os.environ['HOME'] = tmp
os.environ['XDG_STATE_HOME'] = os.path.join(tmp, 'state')
from arctis_sound_manager import core as core_mod
from arctis_sound_manager import core_loopbacks as cl

out = {"mic": [], "jitter": [], "hush": []}
for mode, key, ov, on, mm, alt in itertools.product(
        ['off', 'connection', 'mute', 'both', 'bogus'],
        ['mic_status', 'headset_power_status', 'battery', 'wireless'],
        [None, 'headset_power_status', 'wireless'],
        [True, False], [True, False], ['', 'alt_mic']):
    out["mic"].append([mode, key, ov or "", on, mm, alt,
                       core_mod.resolve_mic_autoswitch_target(mode, key, ov, on, mm, alt) or ""])

E = core_mod.CoreEngine.__new__(core_mod.CoreEngine)
for cur in [(0, 0), (50, 50), (99, 100), (100, 99), (1, 0), (100, 100), (30, 70)]:
    for new in [(0, 0), (1, 1), (49, 51), (50, 50), (52, 50), (100, 100), (99, 99), (98, 100), (0, 1), (31, 70)]:
        E.media_mix, E.chat_mix = cur
        out["jitter"].append([cur[0], cur[1], new[0], new[1], E._mix_is_jitter(*new)])

# hush: scripted pactl
import subprocess, shutil
class Fake:
    def __init__(self, muted, fail_set=()):
        self.muted, self.calls, self.fail = dict(muted), [], set(fail_set)
    def run(self, argv, **kw):
        self.calls.append(list(argv))
        dev = argv[2] if len(argv) > 2 else ''
        if argv[1] == 'get-sink-mute':
            if dev not in self.muted:
                return types.SimpleNamespace(stdout='', returncode=1)
            return types.SimpleNamespace(stdout='Mute: yes\n' if self.muted[dev] else 'Mute: no\n', returncode=0)
        if argv[1] == 'set-sink-mute':
            if dev in self.fail:
                raise subprocess.TimeoutExpired(argv, 2)
            if dev in self.muted:
                self.muted[dev] = argv[3] == '1'
        return types.SimpleNamespace(stdout='', returncode=0)

shutil.which = lambda n: '/usr/bin/' + n
scen = [
    {"muted": {"a": False, "b": False}, "devs": ["a", "b"], "outputs": {}},
    {"muted": {"a": True, "b": False}, "devs": ["a", "b"], "outputs": {"game": "c"}},
    {"muted": {"a": False}, "devs": ["a", ""], "outputs": {"chat": "x", "game": 3}},
    {"muted": {"a": False, "b": False}, "devs": ["a", "b"], "outputs": {}, "fail": ["b"]},
]
import arctis_sound_manager.sonar_to_pipewire as stp
for sc in scen:
    f = Fake(sc["muted"], sc.get("fail", ()))
    subprocess.run = f.run
    stp._load_channel_outputs = lambda o=sc["outputs"]: o
    eng = core_mod.CoreEngine.__new__(core_mod.CoreEngine)
    eng.logger = __import__('logging').getLogger('x')
    eng._main_event_loop = None
    path = cl._hush_state_file()
    eng._hush_outputs_while_rebuilding(set(sc["devs"]))
    calls = f.calls
    state = path.read_text() if path.exists() else None
    out["hush"].append({**sc, "fail": sc.get("fail", []), "calls": calls, "state": state})
    if path.exists():
        path.unlink()

json.dump(out, open('go/internal/core/testdata/parity.json', 'w'), indent=0)
print(len(out["mic"]), len(out["jitter"]), len(out["hush"]))
