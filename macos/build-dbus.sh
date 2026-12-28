#!/usr/bin/env bash
# Build the dbus-daemon that ASM.app ships, into build/dbus/dbus-daemon.
#
# The daemon and the GUI talk over a D-Bus session bus. Homebrew's dbus
# needs Homebrew, a manual LaunchAgent step and the macOS it was built on,
# so the app brings its own: built here from the release tarball, for
# arm64 and Intel in one binary, for the macOS the app supports, linked
# only against what macOS itself has (libexpat, libSystem).
# Called by build-app.sh; needs uv and Xcode's command line tools.
set -euo pipefail

cd "$(dirname "$0")/.."

VERSION=1.16.4
SHA256=d08b05526c2cb7966a5fb79210d6112b1aca3d135f315c1b302e14b4b0297dac
MIN_MACOS=${MACOSX_DEPLOYMENT_TARGET:-15.0}

out=build/dbus
work=$out/work
mkdir -p "$work"

if [[ -x $out/dbus-daemon && -f $out/.built && $(cat $out/.built) == "$VERSION $MIN_MACOS" ]]; then
    echo "dbus-daemon $VERSION (macOS $MIN_MACOS) already built"
    exit 0
fi

tarball=$work/dbus-$VERSION.tar.xz
if [[ ! -f $tarball ]]; then
    curl -fsSL "https://dbus.freedesktop.org/releases/dbus/dbus-$VERSION.tar.xz" -o "$tarball.part"
    mv "$tarball.part" "$tarball"
fi
echo "$SHA256  $tarball" | shasum -a 256 -c - >/dev/null
rm -rf "$work/src" && mkdir -p "$work/src"
tar -xf "$tarball" -C "$work/src" --strip-components 1

# meson and ninja in their own environment.
tools=$work/tools
[[ -x $tools/bin/meson ]] || { uv venv -q "$tools" && uv pip install -q --python "$tools" meson ninja; }
export PATH="$PWD/$tools/bin:$PATH"

# Expat from the SDK, and nothing from Homebrew: pkg-config sees only this.
sdk=$(xcrun --show-sdk-path)
mkdir -p "$work/pkgconfig"
cat > "$work/pkgconfig/expat.pc" <<EOF
Name: expat
Description: macOS's libexpat
Version: 2.0.0
Cflags: -I$sdk/usr/include
Libs: -L$sdk/usr/lib -lexpat
EOF
export PKG_CONFIG_LIBDIR="$PWD/$work/pkgconfig" PKG_CONFIG_PATH=

arch_flags="-arch arm64 -arch x86_64 -mmacosx-version-min=$MIN_MACOS"
rm -rf "$work/build"
meson setup "$work/build" "$work/src" --buildtype=release -Ddefault_library=static \
    -Dc_args="$arch_flags" -Dc_link_args="$arch_flags" \
    -Dtools=false -Dmodular_tests=disabled -Dinstalled_tests=false -Dstats=false \
    -Ddoxygen_docs=disabled -Dducktype_docs=disabled -Dxml_docs=disabled -Dqt_help=disabled \
    -Dlaunchd=disabled -Dx11_autolaunch=disabled -Dsystemd=disabled -Dselinux=disabled \
    -Dapparmor=disabled -Dlibaudit=disabled -Duser_session=false >/dev/null
ninja -C "$work/build" bus/dbus-daemon >/dev/null

cp "$work/build/bus/dbus-daemon" "$out/dbus-daemon"
strip -x "$out/dbus-daemon"
codesign --force --sign - "$out/dbus-daemon"

# Only macOS's own libraries, both architectures.
if otool -L "$out/dbus-daemon" | grep -v -e ':$' -e '^\s*/usr/lib/' -e '^\s*/System/'; then
    echo "dbus-daemon links against a library macOS does not have" >&2
    exit 1
fi
echo "$VERSION $MIN_MACOS" > "$out/.built"
echo "Built: $out/dbus-daemon ($(lipo -archs "$out/dbus-daemon"), macOS $MIN_MACOS+)"
