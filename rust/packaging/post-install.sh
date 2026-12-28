#!/bin/bash
# After the files are in place, as root, for every package:
#   post-install.sh           a first installation: sets ASM up for the user
#   post-install.sh upgrade   only restarts what runs
udevadm control --reload-rules 2>/dev/null
# Only SteelSeries (1038): anything wider disturbs other devices.
udevadm trigger --action=add --subsystem-match=usb --attr-match=idVendor=1038 2>/dev/null
udevadm trigger --action=add --subsystem-match=hidraw 2>/dev/null

# Whoever ran sudo or answered a graphical prompt (pkexec), else the only
# user with a graphical session: some software centres say nothing.
find_user() {
    if [ -n "${SUDO_USER:-}" ]; then
        echo "$SUDO_USER"
    elif [ "${PKEXEC_UID:-0}" != 0 ]; then
        id -nu "$PKEXEC_UID"
    elif command -v loginctl >/dev/null; then
        local id users
        users="$(loginctl list-sessions --no-legend 2>/dev/null | while read -r id _; do
            loginctl show-session "$id" -p Name -p Type -p Active -p Remote 2>/dev/null | awk -F= '
                {v[$1] = $2}
                END {if (v["Type"] ~ /^(x11|wayland)$/ && v["Active"] == "yes" && v["Remote"] == "no" &&
                         v["Name"] != "root") print v["Name"]}'
        done | sort -u)"
        [ "$(wc -w <<<"$users")" = 1 ] && echo "$users"
    fi
}

if [ "${1:-}" != upgrade ]; then
    user="$(find_user)"
    uid="$(id -u "${user:-root}" 2>/dev/null)"
    if [ -n "$user" ] && [ "${uid:-0}" != 0 ] && [ -S "/run/user/$uid/bus" ]; then
        echo "==> Running asm-setup for $user..."
        session=(HOME="$(getent passwd "$user" | cut -d: -f6)" XDG_RUNTIME_DIR="/run/user/$uid"
            DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$uid/bus")
        # How ASM starts at login depends on the desktop, unknown to root.
        while IFS='=' read -r name value; do
            case "$name" in
                XDG_CURRENT_DESKTOP|XDG_SESSION_DESKTOP|DESKTOP_SESSION) session+=("$name=$value") ;;
            esac
        done < <(runuser -u "$user" -- env "${session[@]}" systemctl --user show-environment 2>/dev/null)
        runuser -u "$user" -- env "${session[@]}" asm-setup </dev/null \
            || echo "  [!] asm-setup failed — run it yourself: asm-setup"
    else
        echo "==> Run asm-setup as your own user to finish (it also runs at the next login)."
    fi
fi

# The programs of the version this one replaced may still run.
/usr/lib/arctis-sound-manager/restart-user-services.sh
exit 0
