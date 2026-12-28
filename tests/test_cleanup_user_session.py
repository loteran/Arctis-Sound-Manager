# SPDX-License-Identifier: GPL-3.0-or-later
"""Discussion #492: a removed package must not leave the tray unit behind.

systemd restarted it every 5 s for ever. The old cleanup needed SUDO_USER, and
ran sh syntax through the login shell, which fish rejects.
"""
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "cleanup-user-session.sh"


@pytest.fixture
def box(tmp_path):
    home, bindir, log = tmp_path / "home", tmp_path / "bin", tmp_path / "log"
    bindir.mkdir()

    def stub(name, body):
        (bindir / name).write_text(f"#!/bin/sh\n{body}\n")
        (bindir / name).chmod(0o755)

    stub("systemctl", f'echo "$HOME $*" >> "{log}"')
    stub("dinitctl", "exit 0")
    stub("update-desktop-database", "exit 0")
    stub("loginctl", "echo '1000 someone no active'")
    stub("getent", f"echo 'someone:x:1000:1000::{home}:/usr/bin/fish'")
    stub("runuser", 'shift 3; exec "$@"')

    def put(rel, text=""):
        f = home / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
        return f

    env = {k: v for k, v in os.environ.items() if k not in ("SUDO_USER", "PKEXEC_UID")}
    env |= {"HOME": "/root", "PATH": f"{bindir}:/usr/bin:/bin"}

    put(".config/arctis_manager/settings/general_settings.yaml")

    def run():
        subprocess.run(["/bin/sh", str(SCRIPT)], env=env, check=True, capture_output=True)
        return log.read_text() if log.exists() else ""

    return home, put, run


def test_tray_unit_and_its_link_go_without_sudo_user(box):
    home, put, run = box
    unit = put(".config/systemd/user/app-ArctisManager.service", "ExecStart=/usr/bin/asm-gui --systray\n")
    link = home / ".config/systemd/user/graphical-session.target.wants/app-ArctisManager.service"
    link.parent.mkdir()
    link.symlink_to("/usr/lib/systemd/user/app-ArctisManager.service")  # already dangling
    conf = put(".config/pipewire/filter-chain.conf.d/sink-virtual-surround-7.1-hesuvi-media.conf")
    entry = put(".local/share/applications/ArctisManager.desktop")
    other = put(".config/pipewire/filter-chain.conf.d/mine.conf")
    profile = put(".config/arctis_manager/profiles/a.json")

    calls = run()

    assert not unit.exists() and not link.is_symlink() and not conf.exists()
    assert not entry.exists(), "a ghost launcher entry would outlive the package"
    assert other.exists() and profile.exists()
    assert f"{home} --user disable --now app-ArctisManager.service" in calls
    assert "restart pipewire" not in calls
    # mine.conf still needs PipeWire's own service.
    assert "disable --now filter-chain" not in calls and "try-restart filter-chain" in calls


def test_filter_chain_goes_when_only_asm_used_it(box):
    _, put, run = box
    put(".config/pipewire/filter-chain.conf.d/sonar-game-eq.conf")
    assert "disable --now filter-chain.service" in run()


def test_an_account_that_never_used_asm_is_not_touched(box):
    home, put, run = box
    (home / ".config/arctis_manager/settings/general_settings.yaml").unlink()
    (home / ".config/arctis_manager/settings").rmdir()
    (home / ".config/arctis_manager").rmdir()
    assert run() == ""


def test_pipewire_restarts_only_to_drop_the_old_static_sinks(box):
    _, put, run = box
    put(".config/pipewire/pipewire.conf.d/10-arctis-virtual-sinks.conf")
    assert "restart pipewire" in run()


def test_another_install_in_the_same_home_is_left_alone(box):
    _, put, run = box
    put(".local/bin/asm-daemon").chmod(0o755)
    daemon = put(".config/systemd/user/arctis-manager.service")
    conf = put(".config/pipewire/filter-chain.conf.d/sonar-game-eq.conf")
    tray = put(".config/systemd/user/app-ArctisManager.service", "ExecStart=/usr/bin/asm-gui --systray\n")
    run()
    assert daemon.exists() and conf.exists() and not tray.exists()


@pytest.mark.parametrize("path", [
    "aur/PKGBUILD", "aur/arctis-sound-manager.install", "arctis-sound-manager.spec",
    "debian/rules", "debian/build-deb.sh", "debian/prerm"])
def test_every_packaging_ships_or_calls_the_script(path):
    assert "cleanup-user-session.sh" in (ROOT / path).read_text()


def test_it_runs_before_the_files_go_and_never_on_upgrade():
    pacman = (ROOT / "aur/arctis-sound-manager.install").read_text()
    assert "cleanup-user-session" in pacman.split("pre_remove() {")[1].split("\n}")[0]
    assert '"$1" = "remove"' in (ROOT / "debian/prerm").read_text()
    preun = (ROOT / "arctis-sound-manager.spec").read_text().split("\n%preun\n")[1].split("\n%postun\n")[0]
    assert "cleanup-user-session" in preun.split("if [ $1 -eq 0 ]; then")[1].split("\nfi")[0]


def test_tray_unit_copies_do_not_start_without_their_binary():
    from arctis_sound_manager import autostart
    from arctis_sound_manager.gui import device_page
    from arctis_sound_manager.scripts import cli
    for module in (autostart, device_page, cli):
        assert "ConditionPathExists=/x/asm-gui\n" in module._GUI_SERVICE_TEMPLATE.format(asm_gui="/x/asm-gui")
