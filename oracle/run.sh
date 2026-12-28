#!/bin/sh
# ASM behaviour oracle, step 1: disposable, isolated PipeWire bench.
#
#   oracle/run.sh [--duration SECONDS=120] [--scenario idle|streams] [--gui]
#                 [--keep] [--json PATH]
#                 [--explore N] [--seed N] [--replay JSON] [--action-settle S]
#                 [--self-test] [--wireplumber X.Y.Z] [--pipewire X.Y.Z]
#                 [--init systemd|dinit|openrc] [--steamos-dsp]
#                 [--rust]  judge the Rust programs of rust/target/release
#                 [--from-report BUGREPORT.md | --from-dir HOME_LIKE_DIR]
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
# shellcheck source=oracle/preflight.sh
. "$HERE/preflight.sh"

# Options this layer needs before the bench exists (the rest goes to the
# orchestrator untouched).
INIT=systemd
WP_VER=
PW_VER=
prev=
for a in "$@"; do
    case "$prev" in
        --init) INIT=$a ;;
        --wireplumber) WP_VER=$a ;;
        --pipewire) PW_VER=$a ;;
    esac
    prev=$a
done
case "$INIT" in systemd|dinit|openrc) ;; *) echo "oracle: --init must be systemd, dinit or openrc" >&2; exit 2 ;; esac

SKIP=
[ -n "$WP_VER" ] && SKIP="$SKIP wireplumber"
[ -n "$PW_VER" ] && SKIP="$SKIP pipewire pipewire-pulse pw-dump pw-cli pw-link"
# shellcheck disable=SC2086
MISSING=$(oracle_missing_tools $SKIP | tr '\n' ' ')
if [ -n "$MISSING" ]; then
    echo "oracle: missing tool(s): $MISSING" >&2
    echo "oracle: usually: $(oracle_install_hint)" >&2
    exit 2
fi
oracle_check_userns || exit 2
[ -x "$REPO/.venv/bin/python" ] || { echo "oracle: $REPO/.venv/bin/python not found (create it: python -m venv .venv && .venv/bin/pip install -e '.[dev]')" >&2; exit 2; }
[ -d "/run/user/$U" ] || { echo "oracle: /run/user/$U does not exist on the host" >&2; exit 2; }

# Alternative versions: build them (once, in ~/.cache/asm-oracle, no root).
ORACLE_PW_PREFIX=
ORACLE_WP_PREFIX=
if [ -n "$WP_VER$PW_VER" ]; then
    PLAN=$("$REPO/.venv/bin/python" -I -c '
import sys; sys.path.insert(0, sys.argv[1])
from oracle.bench import versions
try:
    p = versions.plan(sys.argv[2] or None, sys.argv[3] or None)
except versions.VersionError as e:
    print("ERROR", e); raise SystemExit(0)
print("PW", p["pw_name"] or "-"); print("WP", p["wp_name"] or "-"); print("WPV", p["wp_version"] or "-")
for c, v, a in p["builds"]:
    print("BUILD", c, v, a or "-")
' "$REPO" "$WP_VER" "$PW_VER") || { echo "oracle: cannot plan the builds" >&2; exit 2; }
    case "$PLAN" in ERROR*) echo "oracle: ${PLAN#ERROR }" >&2; exit 2 ;; esac
    CACHE=${ORACLE_CACHE:-$HOME/.cache/asm-oracle}
    echo "$PLAN" | while read -r kind c v a; do
        [ "$kind" = BUILD ] || continue
        [ "$a" = - ] && a=
        "$HERE/builds/build.sh" "$c" "$v" $a >/dev/null || { echo "oracle: build of $c $v failed" >&2; exit 1; }
    done || exit 2
    pwn=$(echo "$PLAN" | sed -n 's/^PW //p'); wpn=$(echo "$PLAN" | sed -n 's/^WP //p')
    [ "$pwn" != - ] && ORACLE_PW_PREFIX=$CACHE/builds/$pwn
    [ "$wpn" != - ] && ORACLE_WP_PREFIX=$CACHE/builds/$wpn
    ORACLE_WP_VERSION=$(echo "$PLAN" | sed -n 's/^WPV //p')
    [ "$ORACLE_WP_VERSION" = - ] && ORACLE_WP_VERSION=
fi
export ORACLE_PW_PREFIX ORACLE_WP_PREFIX
export ORACLE_WP_VERSION="${ORACLE_WP_VERSION:-}"

# pid 1 of the bench is a symlink to inner.sh named like the init it stands for:
# that is what ASM reads in /proc/1/comm.
case "$INIT" in systemd) INIT_COMM=systemd ;; dinit) INIT_COMM=dinit ;; openrc) INIT_COMM=openrc-init ;; esac
export ORACLE_INIT="$INIT" ORACLE_INIT_COMM="$INIT_COMM"
WP_OVERLAY=
if [ -n "$ORACLE_WP_VERSION" ]; then
    WP_OVERLAY=$("$REPO/.venv/bin/python" -I -c '
import sys; sys.path.insert(0, sys.argv[1])
from oracle.bench import versions
print(versions.lib_overlay_name(sys.argv[2]))' "$REPO" "$ORACLE_WP_VERSION")
fi

# The bench directory is created on the host and bind-mounted at /mnt inside, so
# the namespace can have a private, empty /tmp (host /tmp holds live sockets,
# for instance the real GUI's single-instance socket) and still keep the bench
# files after a --keep run.
ROOT=$(mktemp -d "${TMPDIR:-/tmp}/asm-oracle-XXXXXXXX")
mkdir -p "$ROOT/init"
ln -s "$HERE/bench/inner.sh" "$ROOT/init/$INIT_COMM"
KEEP=0
JSON_OUT=
# The bench /tmp is private, so --json is written inside the bench root and
# copied to the requested path once the bench is gone.
n=$#
while [ "$n" -gt 0 ]; do
    a=$1; shift; n=$((n - 1))
    case "$a" in
        --keep) KEEP=1 ;;
        --rust) # $ORACLE_RUST_BIN: programs built elsewhere
                  ORACLE_RUST_BIN=${ORACLE_RUST_BIN:-$REPO/rust/target/release}; export ORACLE_RUST_BIN
                  [ -x "$ORACLE_RUST_BIN/asm-daemon" ] || { echo "oracle: no asm-daemon in $ORACLE_RUST_BIN (cd rust && cargo build --release --workspace --bins)" >&2; exit 2; }
                  continue ;;
        --json) a=$1; shift; n=$((n - 1)); JSON_OUT=$a; set -- "$@" --json /mnt/result.json; continue ;;
        --from-report) a=$1; shift; n=$((n - 1)); cp "$a" "$ROOT/seed-report" || exit 2
                  ORACLE_SEED_NAME=$(basename "$a"); export ORACLE_SEED_NAME
                  set -- "$@" --from-report /mnt/seed-report; continue ;;
        --from-dir) a=$1; shift; n=$((n - 1)); [ -d "$a" ] || { echo "oracle: --from-dir: $a is not a directory" >&2; exit 2; }
                  cp -a "$a" "$ROOT/seed-dir" || exit 2
                  set -- "$@" --from-dir /mnt/seed-dir; continue ;;
        --replay) a=$1; shift; n=$((n - 1)); cp "$a" "$ROOT/replay.json" || exit 2
                  set -- "$@" --replay /mnt/replay.json; continue ;;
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
U=$1; G=$2; REALHOME=$3; ROOT=$4; WPLIB=$5; shift 5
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
# Only the init under test may exist: hide the host binaries of the others.
for t in systemctl dinitctl rc-service rc-update rc-status; do
    case "$ORACLE_INIT:$t" in systemd:systemctl|dinit:dinitctl|openrc:rc-*) continue ;; esac
    for dir in /usr/bin /usr/sbin /bin /sbin; do
        [ -f "$dir/$t" ] && ! [ -L "$dir/$t" ] && mount --bind /dev/null "$dir/$t" 2>/dev/null || true
    done
done
# ASM reads the WirePlumber version from the name of /usr/lib/libwireplumber-0.N.so.0.*
# (pw_utils.wireplumber_version), a file the bench cannot replace: overlay /usr/lib
# with the bench version name and whiteouts for the host one.
if [ -n "$WPLIB" ]; then
    mkdir -p /mnt/ov/up /mnt/ov/work
    : > "/mnt/ov/up/$WPLIB"
    for f in /usr/lib/libwireplumber-0.*.so.0.*.*; do
        [ -e "$f" ] && [ "$(basename "$f")" != "$WPLIB" ] && mknod "/mnt/ov/up/$(basename "$f")" c 0 0
    done
    mount -t overlay overlay -o "lowerdir=/usr/lib,upperdir=/mnt/ov/up,workdir=/mnt/ov/work" /usr/lib \
        || echo "oracle: warning: could not overlay /usr/lib: ASM will see the host WirePlumber version" >&2
fi
mount -t tmpfs -o mode=0700 tmpfs "/run/user/$U"
chown "$U:$G" "/run/user/$U" 2>/dev/null || true
exec unshare --user --map-user="$U" --map-group="$G" "$@"
' oracle-outer "$U" "$G" "$HOME" "$ROOT" "$WP_OVERLAY" "/mnt/init/$INIT_COMM" "$REPO" "$@"
