#!/bin/bash
# Runs INSIDE the bench namespaces as the real uid. It is PID 1 of the bench
# PID namespace (reaps orphans), refuses to start unless isolation is proven,
# then runs the Python orchestrator under a private D-Bus session.
set -u

REPO=$1; shift
U=$(id -u)
RUN=/run/user/$U

die() { echo "oracle: ISOLATION CHECK FAILED: $*" >&2; exit 2; }

# --- isolation assertions: abort rather than ever touch the host session -----
[ "$$" -eq 1 ] || die "not PID 1 of a private PID namespace (pid $$)"
if [ -n "${HOME:-}" ] && [ -d "$HOME" ] && ( : > "$HOME/.oracle-ro-probe" ) 2>/dev/null; then
    rm -f "$HOME/.oracle-ro-probe"; die "the real home is writable"
fi
for d in /tmp /dev/shm; do
    grep -F " $d " /proc/self/mountinfo | grep -q " - tmpfs " || die "$d is not a private tmpfs"
    [ -z "$(ls -A "$d" 2>/dev/null)" ] || die "$d is not empty (host sockets visible?)"
done
[ -d /mnt ] && [ -w /mnt ] || die "bench root /mnt is missing"
[ -z "$(ls -A "$RUN" 2>/dev/null)" ] || die "$RUN is not empty"
grep -F " $RUN " /proc/self/mountinfo | grep -q " - tmpfs " || die "$RUN is not a tmpfs mount"
[ ! -e "$RUN/pipewire-0" ] && [ ! -e "$RUN/bus" ] || die "host session sockets visible"
for d in /dev/bus/usb /sys/bus/usb/devices /sys/class/hidraw /dev/snd /run/dbus; do
    if [ -e "$d" ] && [ -n "$(ls -A "$d" 2>/dev/null)" ]; then die "$d is not empty"; fi
done
[ "$(ls /proc | grep -c '^[0-9]')" -lt 50 ] || die "too many processes visible: /proc is not ours"
if [ -n "${ORACLE_INIT_COMM:-}" ]; then
    [ "$(cat /proc/1/comm)" = "$ORACLE_INIT_COMM" ] || die "/proc/1/comm is $(cat /proc/1/comm), expected $ORACLE_INIT_COMM"
fi
unset DBUS_SESSION_BUS_ADDRESS WAYLAND_DISPLAY DISPLAY

export ORACLE_REPO=$REPO ORACLE_ROOT=/mnt TMPDIR=/tmp
export ORACLE_ISOLATED=1
export XDG_RUNTIME_DIR=$RUN
export PYTHONPATH=$REPO/src:$REPO
export PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
# The orchestrator creates the bench HOME and re-exports the environment.
dbus-run-session -- "$REPO/.venv/bin/python" -m oracle.bench "$@" &
pid=$!
trap 'kill -TERM $pid 2>/dev/null' TERM INT
wait $pid
rc=$?
# A signal interrupted `wait`: let the orchestrator finish its teardown.
while kill -0 $pid 2>/dev/null; do wait $pid; rc=$?; done
exit $rc
