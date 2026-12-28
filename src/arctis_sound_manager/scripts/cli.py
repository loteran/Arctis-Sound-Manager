# Copyright (C) 2022 Giacomo Furlan (elegos) — original work
# Copyright (C) 2026 loteran — modifications
# SPDX-License-Identifier: GPL-3.0-or-later

import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from argparse import ArgumentParser
from pathlib import Path
from typing import NamedTuple

from ruamel.yaml import YAML

from arctis_sound_manager.cli_tools import arctis_usb_info
from arctis_sound_manager.config import DeviceConfiguration
from arctis_sound_manager.constants import (DEVICES_CONFIG_FOLDER,
                                            UDEV_RULES_PATHS,
                                            UDEV_UACCESS_RULES_NAME)
from arctis_sound_manager.udev_rules import generate_rules as _generate_udev_rules
from arctis_sound_manager.udev_rules import \
    generate_uaccess_rules as _generate_uaccess_rules
from arctis_sound_manager.utils import project_version

# Kept for any external callers that may have imported this; new code should
# use arctis_sound_manager.udev_rules.load_devices instead.
ConfigRuleset = NamedTuple(
    'ConfigRuleset',
    [
        ('vendor_id', int),
        ('product_ids', list[int]),
        ('device_name', str)
    ])

ICONS_PATH = Path().home() / '.local' / 'share' / 'icons'
ICON_PATH = ICONS_PATH / 'arctis-manager.svg'

APPLICATIONS_PATH = Path().home() / '.local' / 'share' / 'applications'
DESKTOP_WINDOW_PATH = APPLICATIONS_PATH / 'ArctisManager.desktop'
DESKTOP_SYSTRAY_PATH = APPLICATIONS_PATH / 'ArctisManagerSystray.desktop'

SYSTEMD_USER_DIR = Path().home() / '.config' / 'systemd' / 'user'
SERVICE_PATH = SYSTEMD_USER_DIR / 'arctis-manager.service'
GUI_SERVICE_PATH = SYSTEMD_USER_DIR / 'arctis-gui.service'

_SERVICE_TEMPLATE = """\
[Unit]
Description=Arctis Sound Manager
After=pipewire.service pipewire-pulse.service
Wants=pipewire.service
StartLimitInterval=1min
StartLimitBurst=5

[Service]
Type=simple
ExecStart={asm_daemon}
Restart=on-failure
RestartSec=5

[Install]
WantedBy=graphical-session.target
"""

_GUI_SERVICE_TEMPLATE = """\
[Unit]
Description=Arctis Sound Manager — System Tray
After=graphical-session.target arctis-manager.service
Wants=arctis-manager.service
# Uninstalled (pipx, or a home the package could not clean): do not retry forever.
ConditionPathExists={asm_gui}

[Service]
Type=simple
ExecStart={asm_gui} --systray
Restart=on-failure
RestartSec=5

[Install]
WantedBy=graphical-session.target
"""

def _has_tty() -> bool:
    """Returns True if stdin is a real terminal (CLI context)."""
    try:
        return os.isatty(sys.stdin.fileno())
    except Exception:
        return False


def _is_graphical() -> bool:
    """Returns True if a graphical display server is available."""
    return bool(os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY'))


def _graphical_elevators() -> list[str]:
    """
    Returns an ordered list of graphical elevation tools for the current
    desktop environment. pkexec (polkit) is the universal fallback.
    """
    desktop = os.environ.get('XDG_CURRENT_DESKTOP', '').lower()
    tools: list[str] = []
    if 'kde' in desktop:
        tools += ['kdesu', 'kdesudo']
    elif 'lxqt' in desktop:
        tools += ['lxqt-sudo']
    tools.append('pkexec')
    return tools

def sudo_it(command: list[str]) -> int:
    """
    Run *command* with elevated privileges, picking the right tool based on
    the execution context:

    - Terminal (TTY present)  → sudo first, graphical tools as fallback
    - GUI (display, no TTY)   → graphical tools only (pkexec / DE-specific)
    - Headless (no TTY/display) → sudo only (expects NOPASSWD or service context)
    """
    has_tty = _has_tty()
    graphical = _is_graphical()

    if has_tty:
        elevators = ['sudo'] + _graphical_elevators()
    elif graphical:
        elevators = _graphical_elevators()
    else:
        elevators = ['sudo']

    for elevator in elevators:
        binary = shutil.which(elevator)
        if not binary:
            continue
        try:
            result = subprocess.run([binary, *command], check=True)
            return result.returncode
        except subprocess.CalledProcessError as e:
            print(f'{elevator} failed with code {e.returncode}.')
        except FileNotFoundError:
            pass

    print('No working privilege escalation tool found.')
    if not has_tty and not graphical:
        print('Hint: configure sudoers NOPASSWD or run manually: sudo asm-cli udev write-rules --force --reload')
    return 250

def _make_elevated_script(*commands: list[str]) -> str:
    """Write a temp shell script containing *commands* (each a list), make it executable, return its path."""
    with tempfile.NamedTemporaryFile(mode='w', suffix='.sh', delete=False, prefix='asm-udev-') as sh:
        sh.write('#!/bin/sh\nset -e\n')
        for cmd in commands:
            sh.write(' '.join(shlex.quote(c) for c in cmd) + '\n')
        sh_path = sh.name
    os.chmod(sh_path, stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)
    return sh_path


# Timeouts for calls that cross into the host via distrobox-host-exec: cheap
# but not free, and a wedged host must not hang a GUI thread or a CLI script
# forever (same reasoning as container.py's _HOST_CALL_TIMEOUT).
_HOST_PROBE_TIMEOUT = 5
_HOST_SCRIPT_TIMEOUT = 60

# Where staged files for a host crossing live. distrobox bind-mounts $HOME
# (and therefore ~/.cache) into the container at the same path, so a file
# written here is visible on both sides — unlike the container's own /tmp,
# which distrobox does NOT bind-mount and which tempfile.NamedTemporaryFile
# would otherwise write into.
_HOST_STAGE_DIR = Path.home() / '.cache' / 'arctis-sound-manager'


def _print_manual_udev_fix(rules_path: Path) -> None:
    """The copy-pasteable fallback for a udev write that could not cross into the host.

    This is the branch the whole container-boundary fix exists to reach
    instead of the old behaviour: writing the rules into the CONTAINER's own
    /etc/udev/rules.d, where udev never looks, and reporting success anyway.
    That silent local write is what left a Bazzite user stuck in a loop — the
    "install rules" dialog reopening on every launch right after a "Run" that
    claimed to have worked. So when the automatic host crossing is unavailable
    (no distrobox-host-exec) or fails (non-zero exit, a dead host socket),
    write nothing here and hand back the exact commands scripts/distrobox/
    bazzite.sh's install_udev_rules() already runs from the host side.
    """
    container_name = os.environ.get('CONTAINER_ID') or '<container-name>'
    print()
    print('=' * 70)
    print('Could not install the udev rules automatically.')
    print('ASM is running inside a container, and udev rules only take effect')
    print('once installed on the HOST. Run this in a terminal on the HOST')
    print('(not inside the container):')
    print()
    print(f'  distrobox enter {container_name} -- asm-cli udev dump-rules \\')
    print(f'      | sudo tee {rules_path} >/dev/null')
    print(f'  distrobox enter {container_name} -- asm-cli udev dump-rules --uaccess \\')
    print(f'      | sudo tee {_uaccess_rules_path(rules_path)} >/dev/null')
    print('  sudo udevadm control --reload-rules')
    print('  sudo udevadm trigger --action=add --subsystem-match=usb')
    print()
    print('Then unplug and replug the headset.')
    print('=' * 70)


def _run_script_on_host(prefix: list[str], sh_path: Path) -> subprocess.CompletedProcess | None:
    """Run an elevated script on the host, through host_exec()'s prefix.

    'sudo' and 'pkexec' are passed as bare command names, not resolved with
    shutil.which — that would answer for the CONTAINER's filesystem, and the
    binary that matters is whichever of the two exists on the HOST's PATH.
    distrobox-host-exec forwards the argv to a shell in the host namespace,
    which resolves it there. Returns None if neither elevator could complete
    the script successfully — the caller must not treat that as success.
    """
    for elevator in ('sudo', 'pkexec'):
        try:
            result = subprocess.run(
                [*prefix, elevator, str(sh_path)],
                timeout=_HOST_SCRIPT_TIMEOUT, check=False)
        except (OSError, subprocess.SubprocessError):
            continue
        if result.returncode == 0:
            return result
    return None


def _stage_elevated_script_for_host(*commands: list[str]) -> Path:
    """Build the elevated script via _make_elevated_script, then relocate it
    under _HOST_STAGE_DIR so the host side of a host_exec() call can read it.

    _make_elevated_script writes into the container's own /tmp, which is not
    shared with the host — 'install'/'sh' run there via distrobox-host-exec
    would find nothing at that path. The staged copy is the caller's to clean
    up (it lives in a shared, persistent directory, not a temp one).
    """
    _HOST_STAGE_DIR.mkdir(parents=True, exist_ok=True)
    local_path = _make_elevated_script(*commands)
    staged = _HOST_STAGE_DIR / f'{Path(local_path).name}'
    shutil.move(local_path, staged)
    os.chmod(staged, stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)
    return staged


def generate_udev_rules_content(config_paths: list[Path] | None = None) -> str:
    """Return the udev rules file content generated from device YAML files.

    Delegates to arctis_sound_manager.udev_rules so the CLI and the packaging
    script (scripts/generate_udev_rules.py) always produce byte-identical
    output. config_paths defaults to DEVICES_CONFIG_FOLDER when None.
    """
    paths = config_paths if config_paths is not None else DEVICES_CONFIG_FOLDER
    return _generate_udev_rules(paths)


def generate_uaccess_rules_content(config_paths: list[Path] | None = None) -> str:
    """Same as generate_udev_rules_content, for the 70- uaccess companion file."""
    paths = config_paths if config_paths is not None else DEVICES_CONFIG_FOLDER
    return _generate_uaccess_rules(paths)


def _uaccess_rules_path(rules_path: Path) -> Path:
    """The uaccess companion always sits in the same directory as the main file."""
    return rules_path.with_name(UDEV_UACCESS_RULES_NAME)


def write_udev_rules(rules_path: Path, create_directories: bool, force_write: bool, and_reload: bool = False) -> int:
    # Inside a distrobox/toolbox, /etc/udev/rules.d belongs to the CONTAINER —
    # udev only ever reads the HOST's copy. This check must come before
    # anything else in the function: everything below it is the original,
    # container-oblivious behaviour, left byte-for-byte as it was. It is still
    # the entire install path for every normal (non-container) user, and a
    # regression there would be worse than the bug this branch fixes.
    from arctis_sound_manager.container import running_in_container
    if running_in_container():
        return _write_udev_rules_on_host(rules_path, force_write, and_reload)

    run_with_sudo = False

    print('Writing udev rules...')

    if rules_path.is_dir():
        print(f'Cannot write to directory {rules_path}')
        print('Please specify a file.')

        return 1

    if create_directories:
        rules_path.parent.mkdir(parents=True, exist_ok=True)

    if not rules_path.parent.exists():
        print(f'Cannot write to {rules_path}')
        print('Parent directory does not exist.')

        return 2

    if rules_path.exists() and not os.access(rules_path, os.W_OK) \
        or not rules_path.exists() and not os.access(rules_path.parent, os.W_OK):
        print(f"User can't write to {rules_path}. Elevating privileges (pkexec or sudo)...")
        run_with_sudo = True

    if not force_write and rules_path.exists():
        print(f'File {rules_path} already exists.')
        print('To overwrite add option --force.')

        return 3

    file_content = generate_udev_rules_content()
    uaccess_content = generate_uaccess_rules_content()
    uaccess_path = _uaccess_rules_path(rules_path)
    if run_with_sudo:
        with tempfile.NamedTemporaryFile(mode='w', suffix='.rules', delete=False) as tmp:
            tmp.write(f'{file_content}\n')
            tmp_path = tmp.name
        with tempfile.NamedTemporaryFile(mode='w', suffix='.rules', delete=False) as tmp:
            tmp.write(f'{uaccess_content}\n')
            uaccess_tmp_path = tmp.name
        try:
            if and_reload:
                # Bundle write + reload + trigger in a single elevated call (one password prompt)
                print('Bundling write + reload in a single elevated call...')
                sh_path = _make_elevated_script(
                    ["install", "-m", "644", tmp_path, str(rules_path)],
                    ["install", "-m", "644", uaccess_tmp_path, str(uaccess_path)],
                    ["udevadm", "control", "--reload-rules"],
                    ["udevadm", "trigger", "--action=add", "--subsystem-match=usb"],
                    ["sh", "-c",
                     "for d in /sys/bus/usb/devices/*/; do "
                     "v=$(cat \"$d/idVendor\" 2>/dev/null); "
                     "[ \"$v\" = 1038 ] && echo on > \"$d/power/control\" 2>/dev/null; "
                     "true; done"],
                )
                try:
                    return sudo_it([sh_path])
                finally:
                    os.unlink(sh_path)
            else:
                sh_path = _make_elevated_script(
                    ["install", "-m", "644", tmp_path, str(rules_path)],
                    ["install", "-m", "644", uaccess_tmp_path, str(uaccess_path)],
                )
                try:
                    return sudo_it([sh_path])
                finally:
                    os.unlink(sh_path)
        finally:
            os.unlink(tmp_path)
            os.unlink(uaccess_tmp_path)
    else:
        with rules_path.open('w') as f:
            f.write(f'{file_content}\n')
        with uaccess_path.open('w') as f:
            f.write(f'{uaccess_content}\n')
        if and_reload:
            return reload_udev_rules()

    return 0


def _write_udev_rules_on_host(rules_path: Path, force_write: bool, and_reload: bool) -> int:
    """Cross into the host to install the udev rules, from inside a container.

    This is the write-side counterpart of udev_checker.py's
    _host_rules_contents(): that one already learned to *read* the host's
    rules through distrobox-host-exec, while this path kept writing into the
    container's own /etc and reporting success — the mismatch documented in
    container.py's module docstring. What follows is the same three-step
    gesture scripts/distrobox/bazzite.sh's install_udev_rules() already
    performs from the host side: dump the generated rules, write them into
    the HOST's /etc, then reload+trigger the HOST's udevd.

    Never falls back to writing locally: a local write here is invisible to
    the host's udev and indistinguishable, from the user's side, from the
    original bug — a "Run" that reports success and changes nothing.
    """
    from arctis_sound_manager.container import host_exec

    prefix = host_exec()
    if prefix is None:
        _print_manual_udev_fix(rules_path)
        return 1

    if not force_write:
        try:
            already_exists = subprocess.run(
                [*prefix, 'test', '-f', str(rules_path)],
                timeout=_HOST_PROBE_TIMEOUT, check=False,
            ).returncode == 0
        except (OSError, subprocess.SubprocessError):
            already_exists = False
        if already_exists:
            print(f'File {rules_path} already exists on the host.')
            print('To overwrite add option --force.')
            return 3

    try:
        _HOST_STAGE_DIR.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        print(f'Cannot create staging directory {_HOST_STAGE_DIR}: {e!r}')
        _print_manual_udev_fix(rules_path)
        return 1

    rules_stage = _HOST_STAGE_DIR / '91-steelseries-arctis.rules.staged'
    rules_stage.write_text(f'{generate_udev_rules_content()}\n')
    uaccess_stage = _HOST_STAGE_DIR / f'{UDEV_UACCESS_RULES_NAME}.staged'
    uaccess_stage.write_text(f'{generate_uaccess_rules_content()}\n')

    commands = [
        ["install", "-m", "644", str(rules_stage), str(rules_path)],
        ["install", "-m", "644", str(uaccess_stage), str(_uaccess_rules_path(rules_path))],
    ]
    if and_reload:
        commands += [
            ["udevadm", "control", "--reload-rules"],
            ["udevadm", "trigger", "--action=add", "--subsystem-match=usb"],
            ["sh", "-c",
             "for d in /sys/bus/usb/devices/*/; do "
             "v=$(cat \"$d/idVendor\" 2>/dev/null); "
             "[ \"$v\" = 1038 ] && echo on > \"$d/power/control\" 2>/dev/null; "
             "true; done"],
        ]

    sh_stage = None
    try:
        print('Installing udev rules on the host...')
        sh_stage = _stage_elevated_script_for_host(*commands)
        result = _run_script_on_host(prefix, sh_stage)
        if result is None or result.returncode != 0:
            code = result.returncode if result is not None else 1
            print(f'Host-side install failed (exit code {code}).')
            _print_manual_udev_fix(rules_path)
            return code or 1
        print(f'Rules installed on the host at {rules_path}.')
        return 0
    finally:
        rules_stage.unlink(missing_ok=True)
        uaccess_stage.unlink(missing_ok=True)
        if sh_stage is not None:
            sh_stage.unlink(missing_ok=True)


def reload_udev_rules() -> int:
    print('Reloading udev rules...')

    # Same crossing as write_udev_rules: udevadm run inside the container
    # talks to the container's own (irrelevant) udevd instance, never the
    # host's — reloading here would silently reload nothing that matters.
    from arctis_sound_manager.container import running_in_container
    if running_in_container():
        return _reload_udev_rules_on_host()

    if os.geteuid() == 0:
        # Already root — run both commands directly
        for cmd in [
            ["udevadm", "control", "--reload-rules"],
            ["udevadm", "trigger", "--action=add", "--subsystem-match=usb"],
            ["sh", "-c",
             "for d in /sys/bus/usb/devices/*/; do "
             "v=$(cat \"$d/idVendor\" 2>/dev/null); "
             "[ \"$v\" = 1038 ] && echo on > \"$d/power/control\" 2>/dev/null; "
             "true; done"],
        ]:
            try:
                result = subprocess.run(cmd, check=True, timeout=30).returncode
                if result:
                    return result
            except subprocess.TimeoutExpired:
                print(f'- Command timed out: {" ".join(cmd)}')
                continue
            except subprocess.CalledProcessError as e:
                print(f'- Command failed with code {e.returncode}!')
                return e.returncode
        return 0

    # Not root — bundle both udevadm calls into a single elevated invocation
    print('Bundling reload + trigger in a single elevated call...')
    sh_path = _make_elevated_script(
        ["udevadm", "control", "--reload-rules"],
        ["udevadm", "trigger", "--action=add", "--subsystem-match=usb"],
        ["sh", "-c",
         "for d in /sys/bus/usb/devices/*/; do "
         "v=$(cat \"$d/idVendor\" 2>/dev/null); "
         "[ \"$v\" = 1038 ] && echo on > \"$d/power/control\" 2>/dev/null; "
         "true; done"],
    )
    try:
        return sudo_it([sh_path])
    finally:
        os.unlink(sh_path)


def _reload_udev_rules_on_host() -> int:
    """See _write_udev_rules_on_host — the container-crossing counterpart of
    the "not root" branch above, run on the HOST instead of locally."""
    from arctis_sound_manager.container import host_exec

    prefix = host_exec()
    fallback_path = Path(UDEV_RULES_PATHS[0])
    if prefix is None:
        _print_manual_udev_fix(fallback_path)
        return 1

    try:
        _HOST_STAGE_DIR.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        print(f'Cannot create staging directory {_HOST_STAGE_DIR}: {e!r}')
        _print_manual_udev_fix(fallback_path)
        return 1

    sh_stage = None
    try:
        sh_stage = _stage_elevated_script_for_host(
            ["udevadm", "control", "--reload-rules"],
            ["udevadm", "trigger", "--action=add", "--subsystem-match=usb"],
            ["sh", "-c",
             "for d in /sys/bus/usb/devices/*/; do "
             "v=$(cat \"$d/idVendor\" 2>/dev/null); "
             "[ \"$v\" = 1038 ] && echo on > \"$d/power/control\" 2>/dev/null; "
             "true; done"],
        )
        result = _run_script_on_host(prefix, sh_stage)
        if result is None or result.returncode != 0:
            code = result.returncode if result is not None else 1
            print(f'Host-side reload failed (exit code {code}).')
            _print_manual_udev_fix(fallback_path)
            return code or 1
        return 0
    finally:
        if sh_stage is not None:
            sh_stage.unlink(missing_ok=True)

def write_desktop_entries() -> int:
    print('Writing desktop entries...')

    # 1. write the icon file
    ICONS_PATH.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(Path(__file__).parent.parent / 'gui' / 'images' / 'steelseries_logo.svg', ICON_PATH)

    # 2. write the desktop entry
    APPLICATIONS_PATH.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(Path(__file__).parent.parent / 'desktop' / 'ArctisManager.desktop', DESKTOP_WINDOW_PATH)

    asm_gui = shutil.which('asm-gui')
    if asm_gui:
        DESKTOP_WINDOW_PATH.write_text(DESKTOP_WINDOW_PATH.read_text().replace('exec asm-gui', asm_gui))

    DESKTOP_WINDOW_PATH.chmod(0o755)

    # Register arctis-asm:// as a URL scheme handler
    import subprocess as _sp
    _sp.run(
        ["xdg-mime", "default", "ArctisManager.desktop", "x-scheme-handler/arctis-asm"],
        check=False, capture_output=True,
    )
    try:
        _sp.run(
            ["update-desktop-database", str(APPLICATIONS_PATH)],
            check=False, capture_output=True,
        )
    except FileNotFoundError:
        pass  # not available on NixOS / immutable distros — safe to skip
    print("    [ok] Registered arctis-asm:// URL handler")

    # Remove legacy systray-only shortcut if present
    if DESKTOP_SYSTRAY_PATH.exists():
        DESKTOP_SYSTRAY_PATH.unlink()

    # 3. write the service files / autostart (systemd or dinit depending on init system)
    from arctis_sound_manager.init_system import (
        detect_init, HOME_DINIT_SERVICE_FOLDER, write_xdg_autostart,
    )
    if detect_init() == "dinit":
        HOME_DINIT_SERVICE_FOLDER.mkdir(parents=True, exist_ok=True)
        asm_daemon = shutil.which("asm-daemon") or "/usr/bin/asm-daemon"
        (HOME_DINIT_SERVICE_FOLDER / "arctis-manager").write_text(
            f"type = process\ncommand = {asm_daemon}\nrestart = true\n"
            "depends-on = pipewire\nlogfile = /tmp/arctis-manager.log\n")
        write_xdg_autostart()
        print(f'    [ok] Dinit service file written to {HOME_DINIT_SERVICE_FOLDER}')
        print('    [ok] XDG autostart entry written for arctis-gui')
    else:
        SYSTEMD_USER_DIR.mkdir(parents=True, exist_ok=True)
        asm_daemon = shutil.which('asm-daemon')
        if asm_daemon:
            SERVICE_PATH.write_text(_SERVICE_TEMPLATE.format(asm_daemon=asm_daemon))
            print(f'    [ok] Service file written: {SERVICE_PATH}')
        else:
            print('    [!] asm-daemon not found in PATH — skipping daemon service file.')

        asm_gui = shutil.which('asm-gui')
        if asm_gui:
            GUI_SERVICE_PATH.write_text(_GUI_SERVICE_TEMPLATE.format(asm_gui=asm_gui))
            print(f'    [ok] Service file written: {GUI_SERVICE_PATH}')
        else:
            print('    [!] asm-gui not found in PATH — skipping GUI service file.')

    return 0

def remove_desktop_entries() -> int:
    print('Removing desktop entries...')
    if ICON_PATH.exists():
        ICON_PATH.unlink()

    if DESKTOP_WINDOW_PATH.exists():
        DESKTOP_WINDOW_PATH.unlink()

    if DESKTOP_SYSTRAY_PATH.exists():
        DESKTOP_SYSTRAY_PATH.unlink()

    if GUI_SERVICE_PATH.exists():
        GUI_SERVICE_PATH.unlink()

    from arctis_sound_manager.init_system import (
        detect_init, HOME_DINIT_SERVICE_FOLDER, remove_xdg_autostart,
    )
    if detect_init() == "dinit":
        svc_path = HOME_DINIT_SERVICE_FOLDER / "arctis-manager"
        if svc_path.exists():
            svc_path.unlink()
        remove_xdg_autostart()

    return 0


def _remote_command(args) -> int:
    """asm-cli preset / route / cycle / repair / profile. Returns the exit code."""
    import json

    from arctis_sound_manager import remote_control as rc
    try:
        if args.command == 'cycle':
            from arctis_sound_manager.device_shortcuts import cycle_configured
            print(f"{args.channel}: {cycle_configured(args.channel)}")
            return 0
        if args.command == 'preset':
            if args.channel is None:
                state = rc.presets_state()
                if args.json:
                    print(json.dumps(state))
                else:
                    print(f"EQ mode: {state['mode']}")
                    for ch, info in state['channels'].items():
                        favs = ', '.join(info['favorites']) or '-'
                        print(f"{ch}: {info['active']}  (favorites: {favs})")
                return 0
            if args.name is None:
                print('asm-cli preset: give the preset name after the channel', file=sys.stderr)
                return 2
            rc.apply_preset(args.channel, args.name)
            print(f"{args.channel}: {args.name}")
            return 0
        if args.command == 'route':
            if args.app is None:
                streams = rc.list_streams()
                if args.json:
                    print(json.dumps(streams))
                else:
                    for st in streams:
                        print(f"{st['app']}: {st['channel'] or 'elsewhere'}"
                              + (f" (saved: {st['saved']})" if st['saved'] else ''))
                return 0
            if args.channel is None:
                print('asm-cli route: give the channel after the app', file=sys.stderr)
                return 2
            moved = rc.route(args.app, args.channel)
            print(f"{args.app} -> {args.channel} (saved; {moved} stream(s) moved now)")
            return 0
        if args.command == 'profile':
            if args.name is None:
                state = rc.profiles_state()
                if args.json:
                    print(json.dumps(state))
                else:
                    print(f"active: {state['active'] or '-'}")
                    out = state['output']
                    print(f"output: {out['label'] if out else '-'}")
                    for n in state['profiles']:
                        print(f"  {n}")
                return 0
            rc.apply_profile(args.name, auto=args.auto)
            print(f"profile: {args.name}")
            return 0
        result = rc.repair_audio()
        print(json.dumps(result) if not result.get('ok') else 'audio repaired: '
              + ', '.join(result.get('steps') or []))
        return 0 if result.get('ok') else 1
    except rc.RemoteError as exc:
        print(f'asm-cli {args.command}: {exc}', file=sys.stderr)
        return 2


def main():
    parser = ArgumentParser(description=f'Arctis Sound Manager CLI v {project_version()}')
    subparsers = parser.add_subparsers(dest='command', required=True)

    udev_parser = subparsers.add_parser('udev', help='UDEV rules')
    udev_subparsers = udev_parser.add_subparsers(dest='action', required=True)

    write_parser = udev_subparsers.add_parser('write-rules', help='Write the udev rules')
    write_parser.add_argument('--rules-path', default=None, type=Path)
    write_parser.add_argument('--create-directories', action='store_true')
    write_parser.add_argument('--force', action='store_true')
    write_parser.add_argument('--reload', action='store_true')

    dump_parser = udev_subparsers.add_parser('dump-rules', help='Print udev rules to stdout (for packaging)')
    dump_parser.add_argument('--devices-dir', default=None, type=Path,
                             help='Path to device YAML directory (defaults to bundled devices)')
    dump_parser.add_argument('--uaccess', action='store_true',
                             help=f'Print the {UDEV_UACCESS_RULES_NAME} companion file instead')

    reload_parser = udev_subparsers.add_parser('reload-rules', help='Reload the udev rules')

    desktop_parser = subparsers.add_parser('desktop', help='Desktop entries management')

    destkop_subparsers = desktop_parser.add_subparsers(dest='action', required=True)
    destkop_subparsers.add_parser('write', help='Write the desktop entries')
    destkop_subparsers.add_parser('remove', help='Remove the desktop entries')

    # Tools
    tools_parser = subparsers.add_parser('tools', help='Reverse engineering tools')

    usb_devices_subparser = tools_parser.add_subparsers(dest='action', required=True)
    arctis_devices_parser = usb_devices_subparser.add_parser('arctis-devices', help='List important Arctis device(s) information, like HID interfaces, alternate configs, etc.')
    arctis_devices_parser.add_argument('--vendor-id', default=0x1038, type=int)

    # Read the on-device parametric EQ curve back (issue #146): tells apart
    # "the curve never reached the headset" from "it arrived but the
    # headset isn't applying it". Talks to the running asm-daemon over
    # D-Bus — only declared for headsets whose profile confirms the
    # read-back opcodes against their own spec.
    read_eq_parser = usb_devices_subparser.add_parser(
        'read-hardware-eq',
        help="Read the parametric EQ curve currently stored in the headset "
             "(issue #146: Custom EQ sliders move but nothing audible changes)")
    read_eq_parser.add_argument('--json', action='store_true',
                                help='Print the raw JSON reply instead of a table')

    # One pass over the headset's read-only queries, for checking settings
    # taken from SteelSeries' spec on hardware we do not have: every reply
    # is saved raw, nothing on the device is changed.
    probe_parser = usb_devices_subparser.add_parser(
        'probe',
        help="Ask the headset for its state with read-only queries and save "
             "the raw replies (to attach to a GitHub issue)")
    probe_parser.add_argument('--output', default=str(Path.home() / 'asm-probe.json'),
                              help='Where to save the replies (default: ~/asm-probe.json)')

    # Volume — the piece a keybind binds to (issue #193). A command rather than
    # an in-app shortcut because on Wayland the app cannot claim a key: the
    # compositor owns that, and the GlobalShortcuts portal is neither universal
    # nor able to grant a specific key. Every desktop can bind a command.
    volume_parser = subparsers.add_parser(
        'volume',
        help='Adjust a channel volume — bind this to a key in your desktop '
             'settings (e.g. asm-cli volume game +5)')
    volume_parser.add_argument(
        'args', nargs='*', metavar='CHANNEL ACTION',
        help="pairs of channel and action: game|chat|media followed by "
             "+N, -N, a number, mute, unmute or toggle. Several pairs may be "
             "given, e.g. 'game +5 chat -5'.")
    volume_parser.add_argument(
        '--list', action='store_true',
        help='Show each channel with its current level instead of changing it')

    # Status — the headset's state for scripts and status bars (Waybar,
    # Polybar, i3blocks, desktop widgets): battery, power, mic, channel levels.
    status_parser = subparsers.add_parser(
        'status',
        help='Show the headset state (battery, power, mic, channel levels)')
    status_parser.add_argument('--json', action='store_true',
                               help='Print machine-readable JSON (for scripts and status bars)')

    # Remote control (Decky plugin, shortcuts, status bars): what the tray
    # and the mixer do, without the window.
    cycle_parser = subparsers.add_parser(
        'cycle', help='Switch to the next connected device chosen in Settings → Device shortcuts')
    cycle_parser.add_argument('channel', choices=('micro', 'game', 'chat', 'media', 'aux', 'output'))

    preset_parser = subparsers.add_parser(
        'preset',
        help='List the Sonar EQ presets (favorites and active one per channel), '
             'or apply one: asm-cli preset game "Counter-Strike 2"')
    preset_parser.add_argument('channel', nargs='?',
                               help='game, chat, media, aux, micro or output')
    preset_parser.add_argument('name', nargs='?', help='the preset to apply')
    preset_parser.add_argument('--json', action='store_true',
                               help='Print machine-readable JSON')

    route_parser = subparsers.add_parser(
        'route',
        help='List the apps playing and their channel, or send one to a channel '
             '(saved, as dragging it in the mixer): asm-cli route Firefox media')
    route_parser.add_argument('app', nargs='?', help='application name, as listed')
    route_parser.add_argument('channel', nargs='?', help='game, chat, media or aux')
    route_parser.add_argument('--json', action='store_true',
                              help='Print machine-readable JSON')

    profile_parser = subparsers.add_parser(
        'profile',
        help='List your profiles and the active output, or apply one: asm-cli profile Speakers')
    profile_parser.add_argument('name', nargs='?', help='the profile to apply')
    profile_parser.add_argument('--auto', action='store_true',
                                help='Apply it as an output change does (no output devices, '
                                     'DAC or visible cards)')
    profile_parser.add_argument('--json', action='store_true',
                                help='Print machine-readable JSON')

    subparsers.add_parser(
        'repair',
        help='Restart the audio effects and WirePlumber (never PipeWire), '
             'like the Repair button')

    # USB reset / reenumerate (#238) — manual escalation when ChatMix stays
    # dead after a resume the automatic resume-time reset did not fix.
    usb_parser = subparsers.add_parser('usb', help='USB reset / re-enumeration tools')
    usb_subparsers = usb_parser.add_subparsers(dest='action', required=True)

    usb_reset_parser = usb_subparsers.add_parser(
        'reset', help='Force a USB reset (USBDEVFS_RESET) on the connected device')
    usb_reset_parser.add_argument('--vendor-id', default=0x1038, type=lambda s: int(s, 0))

    usb_reenumerate_parser = usb_subparsers.add_parser(
        'reenumerate',
        help='Force a full unbind/rebind via sysfs authorized (root required)')
    usb_reenumerate_parser.add_argument('--vendor-id', default=0x1038, type=lambda s: int(s, 0))

    # Diagnose — full local-only dump for bug reports.
    diagnose_parser = subparsers.add_parser('diagnose', help='Dump diagnostic info for bug reports (local-only, nothing is sent).')
    diagnose_parser.add_argument('--output', '-o', type=Path, default=None,
                                 help='Write the dump to this path instead of stdout.')

    watch_parser = subparsers.add_parser(
        'watch',
        help='Behaviour watch (off by default): ASM checks its own background activity '
             'and notes anything unexpected in a local file')
    watch_sub = watch_parser.add_subparsers(dest='watch_action', required=True)
    watch_sub.add_parser('on', help='Turn the behaviour watch on')
    watch_sub.add_parser('off', help='Turn the behaviour watch off')
    watch_sub.add_parser('status', help='Show what the watch has noted')
    watch_live = watch_sub.add_parser('live', help='Follow new findings as they appear')
    watch_live.add_argument('--duration', type=float, default=0.0, metavar='S',
                            help='Stop after S seconds (default: until Ctrl+C)')

    args = parser.parse_args()

    from arctis_sound_manager.watch.counters import note_user_action
    note_user_action(f'cli:{args.command}')

    if args.command == 'watch':
        from arctis_sound_manager.watch import cli as watch_cli
        sys.exit(watch_cli.run(args.watch_action, getattr(args, 'duration', 0.0)))

    if args.command == 'volume':
        from arctis_sound_manager import channel_control
        if args.list:
            print('\n'.join(channel_control.show()))
            return
        try:
            for line in channel_control.apply_all(args.args):
                print(line)
        except channel_control.ChannelError as exc:
            print(f'asm-cli volume: {exc}', file=sys.stderr)
            sys.exit(2)
        return

    if args.command == 'status':
        from arctis_sound_manager.status_report import collect_status, format_status
        result = collect_status()
        if args.json:
            import json
            print(json.dumps(result))
        else:
            print('\n'.join(format_status(result)))
        # Non-zero when the daemon is down, so `asm-cli status && …` means
        # something. The JSON is still printed: a bar module wants to show
        # "daemon stopped", not an empty block.
        sys.exit(0 if result['daemon'] else 1)

    if args.command in ('preset', 'route', 'cycle', 'repair', 'profile'):
        sys.exit(_remote_command(args))

    if args.command == 'usb':
        from arctis_sound_manager.cli_tools import (
            usb_reenumerate_current_device, usb_reset_current_device)
        if args.action == 'reset':
            sys.exit(usb_reset_current_device(args.vendor_id))
        elif args.action == 'reenumerate':
            sys.exit(usb_reenumerate_current_device(args.vendor_id))
        return

    if args.command == 'diagnose':
        from arctis_sound_manager.diagnose import diagnose
        if args.output is not None:
            with args.output.open('w', encoding='utf-8') as fh:
                rc = diagnose(stream=fh)
            print(f'Diagnostic written to {args.output}')
            sys.exit(rc)
        sys.exit(diagnose())

    if not hasattr(args, 'action'):
        parser.print_help()
        return

    if args.command == 'udev':
        if args.action == 'write-rules':
            rules_path = args.rules_path if args.rules_path else next((Path(p) for p in UDEV_RULES_PATHS if Path(p).parent.is_dir()), None)
            if not rules_path:
                print('No valid rules path found. Please specify one with --rules-path.')
                sys.exit(1)

            result = write_udev_rules(rules_path, args.create_directories, args.force, and_reload=args.reload)
            sys.exit(result)
        elif args.action == 'dump-rules':
            config_paths = [args.devices_dir] if args.devices_dir else None
            if args.uaccess:
                sys.stdout.write(generate_uaccess_rules_content(config_paths))
            else:
                sys.stdout.write(generate_udev_rules_content(config_paths))
            sys.exit(0)
        elif args.action == 'reload-rules':
            sys.exit(reload_udev_rules())
    elif args.command == 'desktop':
        if args.action == 'write':
            return write_desktop_entries()
        elif args.action == 'remove':
            return remove_desktop_entries()
    elif args.command == 'tools':
        if args.action == 'arctis-devices':
            return arctis_usb_info(args.vendor_id)
        elif args.action == 'read-hardware-eq':
            from arctis_sound_manager.cli_tools import (
                print_hardware_eq_readback, read_hardware_eq_via_dbus)
            result = read_hardware_eq_via_dbus()
            if args.json:
                import json
                print(json.dumps(result, indent=2))
                sys.exit(0 if result.get('ok') and result.get('bands') is not None else 1)
            sys.exit(print_hardware_eq_readback(result))
        elif args.action == 'probe':
            import json
            from arctis_sound_manager.cli_tools import print_probe, probe_device_via_dbus
            result = probe_device_via_dbus()
            if not result.get('ok'):
                print(f"Probe failed: {result.get('error', 'unknown_error')}")
                sys.exit(1)
            Path(args.output).write_text(json.dumps(result, indent=2))
            answered = sum(1 for r in result['replies'] if r.get('frames') or r.get('feature'))
            print_probe(result)
            print(f"\n{result['device']}: {answered}/{len(result['replies'])} queries answered.")
            print(f"Saved to {args.output} — please attach this file to the GitHub issue.")
            sys.exit(0)

if __name__ == '__main__':
    main()
