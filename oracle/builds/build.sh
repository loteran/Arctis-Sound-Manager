#!/bin/sh
# Build one WirePlumber / PipeWire version into a private prefix, no root.
#
#   oracle/builds/build.sh wireplumber 0.5.14
#   oracle/builds/build.sh pipewire 1.0.5
#   oracle/builds/build.sh wireplumber 0.5.14 pipewire-1.0.5   (against that PipeWire)
#
# Prints the prefix on stdout (everything else goes to stderr). Idempotent: an
# existing, complete prefix is reused. The build is isolated from the system
# (`meson --prefix`, `meson install` into ~/.cache/asm-oracle/builds), and the
# source checkouts under ~/upstream-src are never modified: the tree is
# exported (git archive) or copied into ~/.cache/asm-oracle/src first.
#
# Environment: ORACLE_CACHE (default ~/.cache/asm-oracle), UPSTREAM_SRC
# (default ~/upstream-src), JOBS (default: nproc).
set -eu

COMP=${1:-}; VER=${2:-}; AGAINST=${3:-}
[ -n "$COMP" ] && [ -n "$VER" ] || { echo "usage: $0 wireplumber|pipewire VERSION" >&2; exit 2; }
CACHE=${ORACLE_CACHE:-$HOME/.cache/asm-oracle}
UP=${UPSTREAM_SRC:-$HOME/upstream-src}
JOBS=${JOBS:-$(nproc)}
TAGN=$COMP-$VER
[ -n "$AGAINST" ] && TAGN=$COMP-$VER+$AGAINST
PREFIX=$CACHE/builds/$TAGN
SRC=$CACHE/src/$COMP-$VER
LOG=$CACHE/logs/build-$TAGN.log
mkdir -p "$CACHE/builds" "$CACHE/src" "$CACHE/logs"

for t in meson ninja gcc; do
    command -v $t >/dev/null 2>&1 || { echo "build.sh: missing tool: $t" >&2; exit 2; }
done

case "$COMP" in
    wireplumber) DONE=$PREFIX/bin/wpctl ;;
    pipewire)    DONE=$PREFIX/bin/pipewire ;;
    *) echo "build.sh: unknown component $COMP" >&2; exit 2 ;;
esac
if [ -x "$DONE" ] && [ -e "$PREFIX/.complete" ]; then echo "$PREFIX"; exit 0; fi

export_source() {
    [ -d "$SRC" ] && return 0
    tmp=$SRC.tmp.$$
    rm -rf "$tmp"; mkdir -p "$tmp"
    if [ "$COMP" = wireplumber ] && [ -d "$UP/wireplumber-$VER" ]; then
        cp -a "$UP/wireplumber-$VER/." "$tmp/"; rm -rf "$tmp/build" "$tmp/builddir"
    else
        repo=$UP/$COMP
        [ -d "$repo/.git" ] || { echo "build.sh: no source for $COMP $VER" >&2; rm -rf "$tmp"; exit 2; }
        tag=$VER
        git -C "$repo" rev-parse -q --verify "refs/tags/$tag" >/dev/null 2>&1 \
            || tag=$(git -C "$repo" tag | grep -E "^v?$VER\$" | head -1)
        [ -n "$tag" ] || { echo "build.sh: no tag $VER in $repo" >&2; rm -rf "$tmp"; exit 2; }
        git -C "$repo" archive "$tag" | tar -x -C "$tmp"
    fi
    mv "$tmp" "$SRC"
}
export_source

BUILD=$SRC/_build-$TAGN
rm -rf "$BUILD"
if [ -n "$AGAINST" ]; then
    PWP=$CACHE/builds/$AGAINST
    [ -e "$PWP/.complete" ] || { echo "build.sh: $AGAINST is not built" >&2; exit 2; }
    export PKG_CONFIG_PATH=$PWP/lib/pkgconfig${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}
    export LDFLAGS="-Wl,-rpath,$PWP/lib ${LDFLAGS:-}"
fi
echo "build.sh: $COMP $VER -> $PREFIX (log: $LOG)" >&2
if [ "$COMP" = wireplumber ]; then
    OPTS=""
    for o in "introspection=disabled" "doc=disabled" "tests=false" "dbus-tests=false" \
             "systemd=disabled" "elogind=disabled" "system-lua=true" "system-lua-version=5.4"; do
        k=${o%%=*}
        grep -Eq "option\(\s*'$k'" "$SRC/meson_options.txt" 2>/dev/null && OPTS="$OPTS -D$o"
    done
    # shellcheck disable=SC2086
    meson setup "$BUILD" "$SRC" --prefix="$PREFIX" --libdir=lib --buildtype=release $OPTS \
        >"$LOG" 2>&1 || { tail -25 "$LOG" >&2; exit 1; }
else
    OPTS=""
    # Options absent in older trees are dropped by probing meson_options.txt.
    for o in "docs=disabled" "man=disabled" "tests=disabled" "examples=disabled" \
             "gstreamer=disabled" "gstreamer-device-provider=disabled" "systemd=disabled" \
             "bluez5=disabled" "jack=disabled" "pipewire-jack=disabled" "libcamera=disabled" \
             "v4l2=disabled" "pw-cat=enabled" "alsa=enabled" "avahi=disabled" "libusb=disabled" \
             "ffado=disabled" "roc=disabled" "raop=disabled" "lv2=disabled" "libmysofa=disabled" \
             "sdl2=disabled" "x11=disabled" "x11-xfixes=disabled" "libcanberra=disabled" \
             "vulkan=disabled" "snap=disabled" "session-managers=[]" "selinux=disabled" \
             "pipewire-v4l2=disabled" "readline=disabled" "ebur128=disabled" "libffado=disabled" \
             "bluez5-codec-aac=disabled" "bluez5-codec-aptx=disabled" "bluez5-codec-ldac=disabled" \
             "bluez5-codec-lc3=disabled" "bluez5-codec-opus=disabled" "bluez5-codec-g722=disabled" \
             "bluez5-codec-lc3plus=disabled" "opus=disabled" "compress-offload=disabled" \
             "sndfile=enabled" \
             "dbus=enabled" "pw-cat-ffmpeg=disabled" "videotestsrc=disabled" "audiotestsrc=enabled" \
             "tests=disabled" "test=disabled" "volume=enabled" "evl=disabled" "libpulse=disabled" \
             "avb=disabled" "flatpak=disabled" "mpris=disabled" "logind=disabled" "libsystemd=disabled"; do
        k=${o%%=*}
        if grep -Eq "option\(\s*'$k'" "$SRC/meson_options.txt" 2>/dev/null; then
            OPTS="$OPTS -D$o"
        fi
    done
    # shellcheck disable=SC2086
    meson setup "$BUILD" "$SRC" --prefix="$PREFIX" --libdir=lib --sysconfdir=etc --buildtype=release \
        -Dudevrulesdir="$PREFIX/lib/udev/rules.d" $OPTS \
        >"$LOG" 2>&1 || { tail -25 "$LOG" >&2; exit 1; }
fi
ninja -C "$BUILD" -j "$JOBS" >>"$LOG" 2>&1 || { tail -40 "$LOG" >&2; exit 1; }
meson install -C "$BUILD" >>"$LOG" 2>&1 || { tail -25 "$LOG" >&2; exit 1; }
touch "$PREFIX/.complete"
echo "$PREFIX"
