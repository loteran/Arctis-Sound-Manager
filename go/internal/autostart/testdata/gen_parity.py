"""Writes parity.json: autostart.py's decisions (service calls and the files
it leaves behind) under a fake home, fake PATH, fake environment and fake
service_control. Never touches the real system.
Run from the repo root: python3 go/internal/autostart/testdata/gen_parity.py"""
import itertools
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

HOME = tempfile.mkdtemp(prefix='asm-autostart-parity-')
os.environ['HOME'] = HOME
sys.path.insert(0, 'src')
from arctis_sound_manager import autostart, init_system  # noqa: E402
from arctis_sound_manager import service_control as sc  # noqa: E402

CALLS = []
STATE = {}


def fake_sc():
    sc.enable = lambda s, now=False: CALLS.append(['enable', s]) or True
    sc.disable = lambda s: CALLS.append(['disable', s]) or True
    sc.is_enabled = lambda s: (CALLS.append(['is_enabled', s]) or STATE['enabled'].get(s, False))
    sc.daemon_reload = lambda: CALLS.append(['daemon_reload']) or True


def snapshot():
    out = {}
    for root, _dirs, files in os.walk(HOME):
        for f in files:
            p = Path(root) / f
            out[str(p.relative_to(HOME))] = p.read_text()
    return out


def reset_home(files):
    shutil.rmtree(HOME)
    os.mkdir(HOME)
    for rel, content in files.items():
        p = Path(HOME) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if content is None:
            p.mkdir(exist_ok=True)
        else:
            p.write_text(content)


ENVS = [
    {'XDG_CURRENT_DESKTOP': 'KDE'},
    {'XDG_CURRENT_DESKTOP': 'GNOME:ubuntu'},
    {'XDG_CURRENT_DESKTOP': 'i3'},
    {'XDG_CURRENT_DESKTOP': 'X-Cinnamon'},
    {'HYPRLAND_INSTANCE_SIGNATURE': 'x'},
    {'SWAYSOCK': '/run/sway'},
    {},
]
WHICH = [
    ['asm-gui', 'systemctl'],
    ['systemctl'],
    ['asm-gui', 'dinitctl', 'dex'],
    ['dinitctl'],
]
PRE = {
    'none': {},
    'legacy': {'.config/systemd/user/arctis-gui.service': 'old\n'},
    'gui_unit': {'.config/systemd/user/app-ArctisManager.service': 'x\n'},
    'xdg_on': {'.config/autostart/arctis-manager.desktop': '[Desktop Entry]\nX-GNOME-Autostart-enabled=true\n'},
    'xdg_hidden': {'.config/autostart/arctis-manager.desktop': '[Desktop Entry]\nHidden=true\n'},
    'hypr': {'.config/hypr/hyprland.conf': 'monitor=,auto\n'},
    'hypr_on': {'.config/hypr/hyprland.conf': 'a\n# arctis-sound-manager-autostart\nexec-once = /x/asm-gui --systray\nb\n'},
    'sway': {'.config/sway/config': 'bar'},
    'xprofile': {'.xprofile': 'export A=1\n# arctis-sound-manager-autostart\n[ -x "/usr/bin/asm-gui" ] && "/usr/bin/asm-gui" --systray &\nexport B=2'},
    'dinit_xdg': {'.config/autostart/arctis-gui-autostart.desktop': 'x\n'},
}

cases = []
fake_sc()
for env, which, init, sysd, pre, op, enabled in itertools.product(
        ENVS, WHICH, ['systemd', 'dinit'], [True, False], list(PRE), ['enable', 'disable', 'enabled'],
        [{}, {'arctis-manager': True}]):
    if op != 'enabled' and enabled:
        continue
    if pre in ('hypr', 'hypr_on', 'sway') and not ('HYPRLAND_INSTANCE_SIGNATURE' in env or 'SWAYSOCK' in env or op != 'enable'):
        continue
    reset_home(PRE[pre])
    for k in ('XDG_CURRENT_DESKTOP', 'HYPRLAND_INSTANCE_SIGNATURE', 'SWAYSOCK'):
        os.environ.pop(k, None)
    os.environ.update(env)
    paths = {b: f'/usr/bin/{b}' for b in which}
    shutil.which = lambda b, paths=paths: paths.get(b)
    init_system.detect_init = lambda init=init: init
    init_system.is_dinit_service_enabled = lambda s, en=enabled: en.get(s, False)
    autostart.systemd_user_available = lambda sysd=sysd: sysd
    STATE['enabled'] = enabled
    CALLS.clear()
    result = None
    if op == 'enable':
        autostart.set_autostart(True)
    elif op == 'disable':
        autostart.set_autostart(False)
    else:
        result = autostart.autostart_enabled()
    cases.append({'env': env, 'which': which, 'init': init, 'systemd_user': sysd, 'pre': PRE[pre],
                  'op': op, 'enabled': enabled, 'calls': list(CALLS), 'files': snapshot(),
                  'result': result, 'backend': autostart.active_backend_name()})

shutil.rmtree(HOME)
Path('go/internal/autostart/testdata/parity.json').write_text(json.dumps(cases, indent=0, sort_keys=True))
print(len(cases), 'cases')
