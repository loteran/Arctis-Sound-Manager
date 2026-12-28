#!/bin/bash
# Builds arctis-sound-manager-rs_<version>_amd64.deb next to this script.
# Run it on the oldest release to support (Ubuntu 24.04): the package needs
# the libraries of the machine it was built on, or newer ones.
#   build-essential clang lld pkg-config dpkg-dev libgtk-3-dev libwebkit2gtk-4.1-dev librsvg2-dev
#   libgstreamer-plugins-base1.0-dev libpipewire-0.3-dev libpulse-dev libwayland-dev, and Rust >= 1.90
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
rust="$here/../.."
version="$(sed -n 's/^version = "\(.*\)\.0"$/\1/p' "$rust/Cargo.toml" | head -1)"
target="${CARGO_TARGET_DIR:-$rust/target}"

export RUSTFLAGS="-C target-cpu=x86-64 -C link-arg=-fuse-ld=lld --remap-path-prefix=$HOME=~"
(cd "$rust" && CARGO_TARGET_DIR="$target" cargo build --release --locked --workspace --bins)

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
root="$work/debian/pkg"
mkdir -p "$root/DEBIAN"
"$here/../stage.sh" "$root" "$target/release"
strip --strip-unneeded "$root"/usr/bin/*

# The libraries, and the versions of them this build needs.
printf 'Source: x\n\nPackage: x\nArchitecture: amd64\n' > "$work/debian/control"
libs="$(cd "$work" && dpkg-shlibdeps -O "$root"/usr/bin/* | sed -n 's/^shlibs:Depends=//p')"

cat > "$root/DEBIAN/control" <<EOF
Package: arctis-sound-manager-rs
Version: $version-1
Architecture: amd64
Section: sound
Priority: optional
Maintainer: loteran <loteran@users.noreply.github.com>
Homepage: https://github.com/loteran/Arctis-Sound-Manager
Installed-Size: $(du -sk --exclude=DEBIAN "$root" | cut -f1)
Provides: arctis-sound-manager
Conflicts: arctis-sound-manager
Replaces: arctis-sound-manager
Depends: $libs, pipewire, pipewire-pulse, wireplumber, pipewire-bin, pulseaudio-utils, swh-plugins, curl, udev
Recommends: noise-suppression-for-voice, gstreamer1.0-pipewire, gstreamer1.0-plugins-base, gstreamer1.0-plugins-good, gstreamer1.0-plugins-bad, gstreamer1.0-plugins-ugly, ffmpeg
Suggests: gstreamer1.0-vaapi, bluez
Description: Linux app for SteelSeries Arctis headsets (Rust preview)
 Mixer with Game, Chat, Media and Aux channels, Sonar equalizer and presets,
 virtual surround, noise cancelling and headset settings, on PipeWire.
 This is the Rust version; it takes the place of arctis-sound-manager.
EOF
echo /etc/xdg/autostart/asm-first-run.desktop > "$root/DEBIAN/conffiles"

cat > "$root/DEBIAN/postinst" <<'EOF'
#!/bin/sh
set -e
if [ "$1" = configure ]; then
    # $2 is the version that was there before, if any.
    /usr/lib/arctis-sound-manager/post-install.sh ${2:+upgrade} || true
fi
EOF
cat > "$root/DEBIAN/prerm" <<'EOF'
#!/bin/sh
set -e
# Before the files go: the script is one of them.
if [ "$1" = remove ] && [ -x /usr/lib/arctis-sound-manager/cleanup-user-session.sh ]; then
    /usr/lib/arctis-sound-manager/cleanup-user-session.sh || true
fi
EOF
cat > "$root/DEBIAN/postrm" <<'EOF'
#!/bin/sh
set -e
udevadm control --reload-rules 2>/dev/null || true
EOF
chmod 755 "$root"/DEBIAN/{postinst,prerm,postrm}
dpkg-deb --root-owner-group --build "$root" "$here/arctis-sound-manager-rs_$version-1_amd64.deb"
