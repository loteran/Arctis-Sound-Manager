#!/bin/sh
# Remove what ASM left in the users' sessions, before the package goes away.
#
# A package cannot own files in $HOME, yet asm-setup and the GUI write some
# there: PipeWire configs (ghost "Arctis" sinks at every login, #24) and a copy
# of the tray unit, which systemd restarts every 5 s once asm-gui is gone (#492).
#
# Called on real removal, never on upgrade, by every packaging (pacman
# pre_remove, RPM %preun, deb prerm): afterwards this file no longer exists.
# Sessions come from logind, not SUDO_USER, which graphical package managers do
# not set. Commands run through /bin/sh, not the login shell: fish, the CachyOS
# default, rejects this syntax.
#
# ~/.config/arctis_manager (settings, audio profiles) is kept.
#
# Copyright (C) 2026 loteran — SPDX-License-Identifier: GPL-3.0-or-later
set -u

# Runs as the user, with HOME and the session bus set.
cleanup_session() {
    units="app-ArctisManager arctis-gui arctis-stream-guard arctis-video-router arctis-manager pipewire-filter-chain"
    config="$HOME/.config"

    # Another account that never used ASM has nothing to clean.
    [ -d "$config/arctis_manager" ] || return 0
    echo "==> Removing Arctis Sound Manager from $(id -un)'s session (settings and profiles kept)..."

    # A pipx or Distrobox install in the same home still needs these files.
    # Only a tray unit pointing at the package's own binary is ours to drop.
    if [ -x "$HOME/.local/bin/asm-daemon" ]; then
        gui="$config/systemd/user/app-ArctisManager.service"
        if grep -q '^ExecStart=/usr/bin/asm-gui' "$gui" 2>/dev/null; then
            systemctl --user disable --now app-ArctisManager.service >/dev/null 2>&1
            rm -f "$gui"
            systemctl --user daemon-reload >/dev/null 2>&1
        fi
        echo "    Another install was found in ~/.local/bin: its files are kept."
        return 0
    fi

    for unit in $units; do
        if command -v systemctl >/dev/null 2>&1; then
            systemctl --user disable --now "$unit.service" >/dev/null 2>&1
        fi
        if command -v dinitctl >/dev/null 2>&1; then
            dinitctl stop "$unit" >/dev/null 2>&1
            dinitctl disable "$unit" >/dev/null 2>&1
        fi
        # The links too: disable needs a unit file it can still read.
        rm -f "$config/systemd/user/$unit.service" \
              "$config/systemd/user/"*.wants/"$unit.service" \
              "$config/dinit.d/$unit"
    done

    ghost="$config/pipewire/pipewire.conf.d/10-arctis-virtual-sinks.conf"
    had_ghost=0
    [ -e "$ghost" ] && had_ghost=1
    rm -f "$ghost" \
          "$config/pipewire/filter-chain.conf.d/sink-virtual-surround-7.1-hesuvi"*.conf \
          "$config/pipewire/filter-chain.conf.d"/sonar-*.conf \
          "$HOME/.local/share/applications/ArctisManager.desktop" \
          "$HOME/.local/share/applications/ArctisManagerSystray.desktop"
    if command -v update-desktop-database >/dev/null 2>&1; then
        update-desktop-database "$HOME/.local/share/applications" >/dev/null 2>&1
    fi

    if command -v systemctl >/dev/null 2>&1; then
        systemctl --user daemon-reload >/dev/null 2>&1
        systemctl --user reset-failed app-ArctisManager.service >/dev/null 2>&1
        # PipeWire's own service: keep it for whoever has other filters in it.
        if ls "$config/pipewire/filter-chain.conf.d/"*.conf >/dev/null 2>&1; then
            systemctl --user try-restart filter-chain.service >/dev/null 2>&1
        else
            systemctl --user disable --now filter-chain.service >/dev/null 2>&1
        fi
        # Only the old static sinks live inside PipeWire itself.
        if [ "$had_ghost" = 1 ]; then
            systemctl --user restart pipewire pipewire-pulse >/dev/null 2>&1
        fi
    fi
    return 0
}

if [ "${1:-}" = "--session" ]; then
    cleanup_session
    exit 0
fi

command -v loginctl >/dev/null 2>&1 || exit 0
command -v runuser  >/dev/null 2>&1 || exit 0

# "loginctl list-users" prints: UID USER [LINGER] [STATE]
loginctl list-users --no-legend 2>/dev/null | while read -r uid user _rest; do
    case "$uid" in
        ''|*[!0-9]*) continue ;;
    esac
    home="$(getent passwd "$uid" | cut -d: -f6)"
    [ -n "$home" ] && [ -d "$home" ] || continue
    runuser -u "$user" -- env HOME="$home" \
        XDG_RUNTIME_DIR="/run/user/${uid}" \
        DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/${uid}/bus" \
        /bin/sh "$0" --session </dev/null || true
done

exit 0
