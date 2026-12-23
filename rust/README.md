# Arctis Sound Manager — Rust build

A Rust port of the Go build in `../go`: the daemon, the GUI, the CLI, setup, the
stream guard, the video router and the clips recorder. It reads the same device
profiles, settings files and translations (`../src/arctis_sound_manager/…`) and
offers the same D-Bus API, so an existing configuration carries over unchanged.
The web UI is embedded from `../go/internal/gui/web` at build time.

PipeWire and PulseAudio are followed in-process instead of by running `pw-dump`
and `pactl` over and over, which is where most of the CPU saving comes from.

## Install on Arch Linux (and derivatives)

From a checkout that has this directory:

```bash
cd rust/packaging/arch
makepkg -si
```

The package keeps the name `arctis-sound-manager` and replaces the Python or Go
one in place. It is built for baseline x86-64, whatever `makepkg.conf` says.

## Build elsewhere

There is no `.deb` / `.rpm` yet. It needs Rust ≥ 1.90, clang, pkg-config and the
development files of GTK 3, WebKitGTK 4.1, librsvg, GStreamer, PipeWire,
libpulse and Wayland.

```bash
cd rust
cargo build --release --locked --workspace --bins
```

`packaging/arch/PKGBUILD` (`package()`) is the reference for where each file goes.

## Tests

```bash
cd rust
cargo test --workspace
cargo clippy --workspace --all-targets -- -D warnings
```

Most crates replay the parity data under `../go/internal/*/testdata`.
`tools/sandbox.sh <command>` runs a command with its own PipeWire, session bus and
HOME (needs `bwrap`). `PORTING.md` has the conventions.
