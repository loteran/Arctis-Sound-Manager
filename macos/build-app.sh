#!/usr/bin/env bash
# Build "Arctis Sound Manager.app" from the Rust code, and a DMG to hand it
# out: dist/<arch>/Arctis Sound Manager.app and
# dist/Arctis-Sound-Manager-<version>-<arch>.dmg. See docs/macos.md.
#
#   ./macos/build-app.sh            for this Mac's processor
#   ./macos/build-app.sh x86_64     for Intel Macs
#   ./macos/build-app.sh arm64      for Apple silicon
#
# Needs Rust with that processor's target, uv (for build-dbus.sh) and Xcode's
# command line tools.
set -euo pipefail

cd "$(dirname "$0")/.."

ARCH=${1:-$(uname -m)}
case $ARCH in
    arm64) target=aarch64-apple-darwin ;;
    x86_64) target=x86_64-apple-darwin ;;
    *) echo "usage: $0 [arm64|x86_64]" >&2; exit 2 ;;
esac

# The oldest macOS the app runs on: rustc, the C code of hidapi and
# build-dbus.sh build for it, and check-bundle.py checks every binary.
export MACOSX_DEPLOYMENT_TARGET=15.0

programs=(asm-gui asm-daemon asm-cli)
./macos/build-dbus.sh
cargo build --release --locked --manifest-path rust/Cargo.toml --target "$target" "${programs[@]/#/--package=}"

version=$(sed -n 's/^version = "\(.*\)"/\1/p' rust/Cargo.toml | head -1)
app="dist/$ARCH/Arctis Sound Manager.app"
rm -rf "$app"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
for program in "${programs[@]}"; do
    cp "rust/target/$target/release/$program" "$app/Contents/MacOS/"
done
cp build/dbus/dbus-daemon "$app/Contents/MacOS/"
sed -e "s/__VERSION__/$version/" -e "s/__MIN_MACOS__/$MACOSX_DEPLOYMENT_TARGET/" \
    macos/Info.plist > "$app/Contents/Info.plist"
plutil -lint -s "$app/Contents/Info.plist"

# What asm-base's assets::dir looks for.
for data in devices hrir_assets lang gui/images gui/presets; do
    mkdir -p "$(dirname "$app/Contents/Resources/$data")"
    cp -R "src/arctis_sound_manager/$data" "$app/Contents/Resources/$data"
done
cp LICENSE "$app/Contents/Resources/"

# The app icon, at every size macOS asks for.
iconset=build/ASM.iconset
rm -rf "$iconset" && mkdir -p "$iconset"
for size in 16 32 128 256 512; do
    double=$((size * 2))
    sips -z $size $size docs/images/asm-logo.png --out "$iconset/icon_${size}x${size}.png" >/dev/null
    sips -z $double $double docs/images/asm-logo.png --out "$iconset/icon_${size}x${size}@2x.png" >/dev/null
done
iconutil -c icns "$iconset" -o "$app/Contents/Resources/ASM.icns"

# Signed ad hoc: there is no Apple developer certificate.
for program in "${programs[@]:1}" dbus-daemon; do
    codesign --force --sign - "$app/Contents/MacOS/$program"
done
codesign --force --sign - "$app"
python3 macos/check-bundle.py "$app" "$MACOSX_DEPLOYMENT_TARGET" "$ARCH"
codesign --verify --deep --strict "$app"

# The DMG: the app next to a link to Applications, to drag it onto.
dmg="dist/Arctis-Sound-Manager-$version-$ARCH.dmg"
stage=build/dmg-$ARCH
rm -rf "$stage" && mkdir -p "$stage"
ditto "$app" "$stage/Arctis Sound Manager.app"
ln -s /Applications "$stage/Applications"
hdiutil create -quiet -volname "Arctis Sound Manager" -srcfolder "$stage" -ov -format UDZO "$dmg"
rm -rf "$stage"

echo "Built: $app"
echo "       $dmg"
