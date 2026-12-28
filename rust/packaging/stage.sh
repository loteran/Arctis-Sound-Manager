#!/bin/bash
# Puts everything the packages ship (Arch, deb, rpm) under a directory.
#   stage.sh <destination> <directory of the release binaries>
set -euo pipefail
dest="$1" bins="$2"
repo="$(cd "$(dirname "$0")/../.." && pwd)"
src="$repo/src/arctis_sound_manager"
share="$dest/usr/share/arctis-sound-manager"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

# Binaries, under the names the units, desktop entries and scripts use.
install -Dm755 "$bins/asm-daemon"       "$dest/usr/bin/asm-daemon"
install -Dm755 "$bins/asm-gui"          "$dest/usr/bin/asm-gui"
install -Dm755 "$bins/asm-clipd"        "$dest/usr/bin/asm-clipd"
install -Dm755 "$bins/asm-stream-guard" "$dest/usr/bin/asm-stream-guard"
install -Dm755 "$bins/asm-video-router" "$dest/usr/bin/asm-router"
install -Dm755 "$bins/asm-cli"          "$dest/usr/bin/asm-cli"
install -Dm755 "$bins/asm-setup"        "$dest/usr/bin/asm-setup"
install -Dm755 "$bins/asm-diag-dinit"   "$dest/usr/bin/asm-diag-dinit"

# Refuse to ship binaries a v1/v2 CPU's loader would reject (see build()).
for bin in "$dest"/usr/bin/*; do
    if readelf -n "$bin" | grep -q 'x86 ISA needed:.*x86-64-v[34]'; then
        echo "$bin needs x86-64-v3/v4 — it will not start on older CPUs" >&2
        exit 1
    fi
done

# Data (asm_base::assets looks here).
install -Dm644 "$src"/devices/*.yaml -t "$share/devices/"
cp -r --no-preserve=ownership "$src/hrir_assets" "$share/hrir_assets"
cp -r --no-preserve=ownership "$src/lang" "$share/lang"
mkdir -p "$share/gui"
cp -r --no-preserve=ownership "$src/gui/images" "$share/gui/images"
cp -r --no-preserve=ownership "$src/gui/presets" "$share/gui/presets"
find "$share" -type d -exec chmod 755 {} + ; find "$share" -type f -exec chmod 644 {} +

# udev rules, generated from the device YAMLs by asm-cli itself.
mkdir -p "$tmp/udev"
"$bins/asm-cli" udev dump-rules --devices-dir "$src/devices" > "$tmp/udev/91-steelseries-arctis.rules"
"$bins/asm-cli" udev dump-rules --uaccess --devices-dir "$src/devices" > "$tmp/udev/70-steelseries-arctis-uaccess.rules"
[ -s "$tmp/udev/91-steelseries-arctis.rules" ]
[ -s "$tmp/udev/70-steelseries-arctis-uaccess.rules" ]
install -Dm644 "$tmp/udev/91-steelseries-arctis.rules" "$dest/usr/lib/udev/rules.d/91-steelseries-arctis.rules"
install -Dm644 "$tmp/udev/70-steelseries-arctis-uaccess.rules" "$dest/usr/lib/udev/rules.d/70-steelseries-arctis-uaccess.rules"

# Desktop entry, icon, AppStream metainfo.
install -Dm644 "$src/desktop/ArctisManager.desktop" "$dest/usr/share/applications/ArctisManager.desktop"
# asm-cli desktop write (run by asm-setup) copies the entry into
# ~/.local/share/applications from the data dir, not from the one above.
install -Dm644 "$src/desktop/ArctisManager.desktop" "$share/desktop/ArctisManager.desktop"
install -Dm644 "$src/gui/images/steelseries_logo.svg" "$dest/usr/share/icons/hicolor/scalable/apps/arctis-manager.svg"
install -Dm644 "$src/desktop/com.github.loteran.arctis-sound-manager.metainfo.xml" \
    "$dest/usr/share/metainfo/com.github.loteran.arctis-sound-manager.metainfo.xml"

# Plasma 6 widget and GNOME Shell OSD extension (talk to the daemon over D-Bus).
p="$dest/usr/share/plasma/plasmoids/com.github.loteran.arctis-sound-manager"
install -Dm644 "$src/desktop/plasmoid/metadata.json" "$p/metadata.json"
for f in "$src"/desktop/plasmoid/contents/ui/*; do
    [ "$(basename "$f")" = strings.js ] && continue
    install -Dm644 "$f" "$p/contents/ui/$(basename "$f")"
done
# strings.js from lang/*.ini (build-time tool, not installed).
"$bins/asm-gen-plasmoid-strings" "$src/lang" "$tmp/strings.js"
install -Dm644 "$tmp/strings.js" "$p/contents/ui/strings.js"
for f in metadata.json extension.js; do
    install -Dm644 "$src/desktop/gnome-shell/asm-chatmix-osd@loteran.github.com/$f" \
        "$dest/usr/share/gnome-shell/extensions/asm-chatmix-osd@loteran.github.com/$f"
done

# systemd user units, dinit templates, helpers.
for f in arctis-manager arctis-video-router arctis-stream-guard app-ArctisManager; do
    install -Dm644 "$repo/systemd/$f.service" "$dest/usr/lib/systemd/user/$f.service"
done
for f in arctis-manager arctis-video-router arctis-stream-guard arctis-gui pipewire-filter-chain; do
    install -Dm644 "$repo/dinit/$f" "$share/dinit/$f"
done
install -Dm755 "$repo/scripts/restart-user-services.sh" "$dest/usr/lib/arctis-sound-manager/restart-user-services.sh"
install -Dm755 "$repo/scripts/cleanup-user-session.sh" "$dest/usr/lib/arctis-sound-manager/cleanup-user-session.sh"
install -Dm644 "$repo/scripts/pipewire/10-arctis-virtual-sinks.conf" "$share/pipewire/10-arctis-virtual-sinks.conf"
install -Dm644 "$repo/scripts/pipewire/sink-virtual-surround-7.1-hesuvi.conf" "$share/pipewire/sink-virtual-surround-7.1-hesuvi.conf"
install -Dm644 "$repo/scripts/filter-chain.service" "$share/filter-chain.service"

install -Dm755 "$repo/rust/packaging/post-install.sh" "$dest/usr/lib/arctis-sound-manager/post-install.sh"

# First-run autostart (asm-setup on first graphical login).
install -Dm644 "$repo/debian/asm-first-run.desktop" "$dest/etc/xdg/autostart/asm-first-run.desktop"
