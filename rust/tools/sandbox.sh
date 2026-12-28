#!/bin/bash
# sandbox.sh <cmd...>: runs a command with its own PipeWire, WirePlumber,
# pipewire-pulse, session bus, HOME and /tmp, away from the real session.
# The repository is readable at its usual path; IN=<dir> also appears as /tmp/in.
# There is no display and no hardware access (/dev is a minimal one).
set -e
ulimit -c 0
repo=$(cd "$(dirname "$0")/../.." && pwd)
d=$(mktemp -d); trap 'rm -rf "$d"' EXIT
mkdir -p "$d/run" "$d/home/.config"; chmod 700 "$d/run"
bwrap --ro-bind / / --dev /dev --proc /proc --unshare-pid --unshare-ipc --die-with-parent \
  --tmpfs /tmp --tmpfs /run/user --bind "$d/run" "/run/user/$(id -u)" --bind "$d/home" "$HOME" \
  --ro-bind "$repo" "$repo" --ro-bind "${IN:-$repo}" /tmp/in \
  --setenv XDG_RUNTIME_DIR "/run/user/$(id -u)" --unsetenv DBUS_SESSION_BUS_ADDRESS \
  --unsetenv WAYLAND_DISPLAY --unsetenv DISPLAY --unsetenv PIPEWIRE_REMOTE \
  --unsetenv XDG_CONFIG_HOME --unsetenv XDG_STATE_HOME --unsetenv XDG_CACHE_HOME --unsetenv XDG_DATA_HOME \
  --chdir "$HOME" dbus-run-session --config-file="$repo/rust/tools/bus.conf" -- bash -c '
    pipewire >/tmp/pw.log 2>&1 & sleep .4
    wireplumber >/tmp/wp.log 2>&1 & pipewire-pulse >/tmp/pp.log 2>&1 & sleep 1
    "$@"' _ "$@"
