# Arctis Sound Manager — Go build

A Go port of Arctis Sound Manager: the daemon, the GUI (an embedded web UI in
a GTK/WebKitGTK window), the CLI, the stream guard, the video router and the
clips recorder. It reads the same device profiles, settings files and
translations as the Python version (`src/arctis_sound_manager/…`), so an
existing configuration carries over unchanged.

## Install on Arch Linux (and derivatives)

```bash
git clone https://github.com/loteran/Arctis-Sound-Manager.git
cd Arctis-Sound-Manager/go/packaging/arch
makepkg -si
systemctl --user daemon-reload
systemctl --user restart arctis-manager
```

`makepkg -si` pulls everything it needs from the official repositories: the
build tools (`go` ≥ 1.27, `pkgconf`) and the runtime dependencies (GTK3,
WebKitGTK 4.1, GStreamer, PipeWire, WirePlumber, `libpulse`, `swh-plugins`,
`curl`). Optional features (RNNoise mic noise cancellation, Bluetooth
reconnects, clip encoding) are listed as `optdepends`; pacman shows them after
the install.

The package has the same name as the Python one and replaces it in place.

## Build on other distributions

There is no `.deb` / `.rpm` for the Go build yet. The binaries build on any
distribution with Go ≥ 1.27 (when the distribution ships an older one, the
official tarball from go.dev works) and these development packages:

| | Debian / Ubuntu | Fedora |
|---|---|---|
| Build | `golang` (≥ 1.27), `gcc`, `pkg-config`, `libgtk-3-dev`, `libwebkit2gtk-4.1-dev`, `librsvg2-dev`, `libwayland-dev`, `libgstreamer1.0-dev`, `libgstreamer-plugins-base1.0-dev` | `golang` (≥ 1.27), `gcc`, `pkgconf`, `gtk3-devel`, `webkit2gtk4.1-devel`, `librsvg2-devel`, `wayland-devel`, `gstreamer1-devel`, `gstreamer1-plugins-base-devel` |
| Run | `pipewire`, `pipewire-pulse`, `wireplumber`, `pulseaudio-utils`, `swh-plugins`, `curl` | `pipewire`, `pipewire-pulseaudio`, `wireplumber`, `pulseaudio-utils`, `ladspa-swh-plugins`, `curl` |

```bash
cd go
for b in asm-daemon asm-gui asm-clipd asm-stream-guard asm-video-router asm-cli asm-setup asm-diag-dinit; do
    go build -trimpath -o bin/$b ./cmd/$b
done
```

`packaging/arch/PKGBUILD` (`package()`) is the reference for where each file
goes (binaries, device profiles, udev rules, systemd user units, desktop
entries).

## Tests

```bash
cd go
go vet ./...
go test ./...
```

Most packages carry a `testdata/parity.json` recorded from the Python
implementation; the tests replay it against the Go code.
