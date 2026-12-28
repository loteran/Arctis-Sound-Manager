# Arctis Sound Manager — Rust build

A Rust port of the Go build in `../go`: the daemon, the GUI, the CLI, setup, the
stream guard, the video router and the clips recorder. It reads the same device
profiles, settings files and translations (`../src/arctis_sound_manager/…`) and
offers the same D-Bus API, so an existing configuration carries over unchanged.
The web UI is embedded from `../go/internal/gui/web` at build time.

The headset is driven through hidraw only; unlike the Python version there is no
libusb mode. Its nodes need the udev rules (`asm-cli udev write-rules`).

PipeWire and PulseAudio are followed in-process instead of by running `pw-dump`
and `pactl` over and over, which is where most of the CPU saving comes from.

## Install on Arch Linux (and derivatives)

From a checkout that has this directory:

```bash
cd rust/packaging/arch
makepkg -si
```

The package is `arctis-sound-manager-rs`. It takes the place of the Python version
(`arctis-sound-manager`), since only one can drive the headset; installing that
one again goes back. It is built for baseline x86-64, whatever `makepkg.conf` says.

## Ubuntu, Debian, Fedora

`packaging/deb/build.sh` and `packaging/rpm/build.sh` build the `.deb` and the `.rpm`.
Build on the oldest release to support: Ubuntu 24.04 (also for Debian 13) and Fedora 43.

## SteamOS, Bazzite, Silverblue

`bash scripts/distrobox-install.sh --rust` installs the newest preview in the container;
without `--rust` it puts the usual version back. On a Steam Deck with Decky Loader it also
installs the Game Mode plugin. To try a package that is not published, put it in the home
directory and set `ASM_RUST_PACKAGE=<file>`.

## When the window stays empty

`asm-gui` looks at what its window draws. If WebKit crashed, it builds the window again; if
nothing is drawn for about ten seconds, it starts again without graphics acceleration and
remembers that until the next version (`~/.config/arctis_manager/.software_rendering`); if
that does not help either, the same pages open in the browser.

## Versions

This build has its own numbers: `V.R.0.1` is workspace version `0.1.0` in
`Cargo.toml` and `pkgver=0.1` in the PKGBUILD. Pushing the tag `V.R.0.1` builds
the package and publishes it as a GitHub pre-release with `RELEASE_NOTES.md`; it
touches no channel of the Python version. The app looks for `V.R.*` releases only.

## Build elsewhere

It needs Rust ≥ 1.90, clang, lld, pkg-config and the development files of GTK 3,
WebKitGTK 4.1, librsvg, GStreamer, PipeWire, libpulse and Wayland.

```bash
cd rust
cargo build --release --locked --workspace --bins
```

`packaging/stage.sh <destination> <binaries>` puts every file in its place, for all
packages; `packaging/post-install.sh` is what they run once installed.

## Tests

```bash
cd rust
cargo test --workspace
cargo clippy --workspace --all-targets -- -D warnings
```

Most crates replay the parity data under `../go/internal/*/testdata`.
`tools/sandbox.sh <command>` runs a command with its own PipeWire, session bus and
HOME (needs `bwrap`). `PORTING.md` has the conventions.
