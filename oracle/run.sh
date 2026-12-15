#!/bin/sh
# ASM behaviour oracle, step 1: disposable, isolated PipeWire bench.
#
#   oracle/run.sh [--duration SECONDS=120] [--scenario idle|streams] [--gui]
#                 [--keep] [--json PATH]
#
# Exit code: 0 no untracked violation, 1 violations, 2 the bench failed to start.
#
# This script only builds the Linux namespaces. Everything that touches audio
# or ASM happens in oracle/bench/inner.sh, inside them. See oracle/README.md.
set -eu

HERE=$(cd "$(dirname "$0")" && pwd)
REPO=$(dirname "$HERE")
U=$(id -u)
G=$(id -g)

for tool in unshare mount pipewire wireplumber pipewire-pulse pw-dump pactl dbus-run-session; do
    command -v "$tool" >/dev/null 2>&1 || { echo "oracle: missing tool: $tool" >&2; exit 2; }
done
[ -x "$REPO/.venv/bin/python" ] || { echo "oracle: $REPO/.venv/bin/python not found" >&2; exit 2; }
[ -d "/run/user/$U" ] || { echo "oracle: /run/user/$U does not exist on the host" >&2; exit 2; }

# The bench directory is created on the host and bind-mounted at /mnt inside, so
# the namespace can have a private, empty /tmp (host /tmp holds live sockets,
# for instance the real GUI's single-instance socket) and still keep the bench
# files after a --keep run.
ROOT=$(mktemp -d "${TMPDIR:-/tmp}/asm-oracle-XXXXXXXX")
KEEP=0
JSON_OUT=
# The bench /tmp is private, so --json is written inside the bench root and
# copied to the requested path once the bench is gone.
n=$#
while [ "$n" -gt 0 ]; do
    a=$1; shift; n=$((n - 1))
    case "$a" in
        --keep) KEEP=1 ;;
        --json) a=$1; shift; n=$((n - 1)); JSON_OUT=$a; set -- "$@" --json /mnt/result.json; continue ;;
    esac
    set -- "$@" "$a"
done
cleanup() {
    [ -n "$JSON_OUT" ] && [ -f "$ROOT/result.json" ] && cp "$ROOT/result.json" "$JSON_OUT"
    if [ "$KEEP" = 1 ]; then echo "oracle: bench kept at $ROOT"; else rm -rf "$ROOT"; fi
}
trap cleanup EXIT

# Outer layer: new user (root-mapped), PID, mount and network namespaces.
# Inside it we hide every real audio/USB/session path behind an empty tmpfs,
# then drop to our own uid in a nested user namespace. Nothing here touches the
# host: mounts live in the private mount namespace only.
unshare -r --pid --fork --mount --mount-proc --net sh -c '
set -eu
U=$1; G=$2; REALHOME=$3; ROOT=$4; shift 4
mount --make-rprivate /
# Defence in depth: the real home becomes read-only for everything in the bench.
if [ -d "$REALHOME" ]; then
    mount --rbind "$REALHOME" "$REALHOME"
    mount -o remount,ro,bind "$REALHOME"
fi
mount --bind "$ROOT" /mnt
for d in /tmp /dev/shm /run/dbus /dev/snd /dev/bus/usb /sys/bus/usb/devices /sys/class/hidraw; do
    [ -d "$d" ] && mount -t tmpfs -o mode=1777 tmpfs "$d"
done
mount -t tmpfs -o mode=0700 tmpfs "/run/user/$U"
chown "$U:$G" "/run/user/$U" 2>/dev/null || true
exec unshare --user --map-user="$U" --map-group="$G" "$@"
' oracle-outer "$U" "$G" "$HOME" "$ROOT" "$HERE/bench/inner.sh" "$REPO" "$@"
