# Arctis Sound Manager — Rust build

A Rust port of the Go build in `../go`: the daemon, the GUI, the CLI, setup, the
stream guard, the video router and the clips recorder. It reads the same device
profiles, settings files and translations (`../src/arctis_sound_manager/…`) and
offers the same D-Bus API, so an existing configuration carries over unchanged.
The web UI is embedded from `../go/internal/gui/web` at build time.

This port is the work of [Denkiyaa](https://github.com/Denkiyaa) ([#485](https://github.com/loteran/Arctis-Sound-Manager/pull/485)). Thank you!

The headset is driven through hidraw only; unlike the Python version there is no
libusb mode. Its nodes need the udev rules (`asm-cli udev write-rules`).

On Linux 7.3+, do not blacklist the kernel's `hid_steelseries_arctis` driver: the headsets it
supports (Arctis 7 2018/2019, Arctis 9, Nova 5X, Nova 7…) then have no hidraw node at all, and this
version cannot reach them. If you need that blacklist, use the Python version, which falls back to
libusb.

## What changes from the usual version

**Different**

- **One small set of programs** instead of a Python installation: no Python, no PySide6, no pip.
- **PipeWire and PulseAudio are followed from inside** instead of starting `pw-dump`, `pactl` and
  `systemctl` over and over.
- **The window is a web page** drawn by WebKitGTK. If it stays empty, ASM repairs it by itself
  ([how](#when-the-window-stays-empty)).
- **hidraw only**: there is no libusb mode, and no *Headset access* setting.
- **Settings page**: one separated line per setting, with more room.
- **DualSense card** on the Channels page while the controller is plugged in as a sound card: one level
  and mute for its speaker (or jack), one for its vibrations. Sounds that a game sends to the controller
  stay there, and the levels come back after unplugging.
- **Channels page**: Master comes first, Aux before Chat, shorter faders, everything centred.
- **Its own numbers**: `V.R.0.1`, `V.R.0.2`… Updates are announced in the app and installed by hand.

**The same**

- Your settings, EQ presets, profiles and themes: the files are shared with the usual version.
- Everything in v1.7.25, the commands (`asm-cli`, `asm-gui`, `asm-setup`…), the services, the
  D-Bus API and the Steam Deck plugin.

**Not tried yet on real devices**: SteamOS, Bazzite, Silverblue and the Steam Deck plugin.
The installer and the window were tried on the SteamOS 3.9 and Bazzite system images, without
a headset or Game Mode.

## Before you install

Save your settings:

```bash
cp -a ~/.config/arctis_manager ~/arctis_manager.bak
```

The package of the usual version is removed for you, since only one can drive the headset.
An ASM installed with `pipx` or `pip` is not: remove that one first.

```bash
pipx uninstall arctis-sound-manager
```

## Install

The packages are on the [V.R.0.2 release page](https://github.com/loteran/Arctis-Sound-Manager/releases/tag/V.R.0.2).

### Arch Linux, CachyOS, Manjaro, EndeavourOS

```bash
curl -fLO https://github.com/loteran/Arctis-Sound-Manager/releases/download/V.R.0.2/arctis-sound-manager-rs-0.2-1-x86_64.pkg.tar.zst
sudo pacman -U ./arctis-sound-manager-rs-0.2-1-x86_64.pkg.tar.zst
```

### Ubuntu 24.04+, Linux Mint 22+, Debian 13+

```bash
curl -fLO https://github.com/loteran/Arctis-Sound-Manager/releases/download/V.R.0.2/arctis-sound-manager-rs_0.2-1_amd64.deb
sudo apt install ./arctis-sound-manager-rs_0.2-1_amd64.deb
```

Ubuntu 22.04 and Debian 12 are too old: their system libraries do not have the versions it needs.

### Fedora 43+

```bash
curl -fLO https://github.com/loteran/Arctis-Sound-Manager/releases/download/V.R.0.2/arctis-sound-manager-rs-0.2-1.fc43.x86_64.rpm
sudo dnf install --allowerasing ./arctis-sound-manager-rs-0.2-1.fc43.x86_64.rpm
```

### openSUSE Tumbleweed

The Fedora package works there too. It is not signed, hence the option:

```bash
curl -fLO https://github.com/loteran/Arctis-Sound-Manager/releases/download/V.R.0.2/arctis-sound-manager-rs-0.2-1.fc43.x86_64.rpm
sudo zypper install --allow-unsigned-rpm ./arctis-sound-manager-rs-0.2-1.fc43.x86_64.rpm
```

### SteamOS, Bazzite, Silverblue

ASM runs in a container there. The script downloads the newest `V.R.*` release:

```bash
git clone --branch rust --depth 1 https://github.com/loteran/Arctis-Sound-Manager.git
cd Arctis-Sound-Manager
bash scripts/distrobox-install.sh --rust
```

On a Steam Deck with Decky Loader, it also installs the Game Mode plugin.

### Build the package yourself

```bash
git clone --branch rust --depth 1 https://github.com/loteran/Arctis-Sound-Manager.git
cd Arctis-Sound-Manager
```

- **Arch**: `cd rust/packaging/arch && makepkg -si`
- **Debian, Ubuntu, Mint** (Rust 1.90 or later, from [rustup.rs](https://rustup.rs)):

  ```bash
  sudo apt install build-essential clang lld pkg-config dpkg-dev libgtk-3-dev \
    libwebkit2gtk-4.1-dev librsvg2-dev libgstreamer-plugins-base1.0-dev \
    libpipewire-0.3-dev libpulse-dev libwayland-dev
  rust/packaging/deb/build.sh
  ```
- **Fedora**:

  ```bash
  sudo dnf install rpm-build dnf5-plugins
  sudo dnf builddep rust/packaging/rpm/arctis-sound-manager-rs.spec
  rust/packaging/rpm/build.sh
  ```

To try a package you built in the container of SteamOS, Bazzite or Silverblue, copy it to your home
directory and name it: `ASM_RUST_PACKAGE="$HOME/<package>" bash scripts/distrobox-install.sh --rust`.

## After installing

```bash
asm-gui                  # the window
asm-cli status           # headset, battery, channel levels
asm-setup                # only if the package says it could not run it
```

If something is wrong:

```bash
asm-cli repair                               # restart the audio effects
systemctl --user restart arctis-manager      # restart ASM's service
journalctl --user -u arctis-manager -n 100   # what it says
```

Please say **V.R.0.2** in your bug reports.

## Go back to the usual version

Your settings stay. Install `arctis-sound-manager` again the way you did before (on Fedora, add
`--allowerasing` to the `dnf install` command). On SteamOS, Bazzite and Silverblue, run
`bash scripts/distrobox-install.sh` without `--rust`.

## When the window stays empty

`asm-gui` looks at what its window draws. If WebKit crashed, it builds the window again; if
nothing is drawn for about ten seconds, it starts again without graphics acceleration and
remembers that until the next version (`~/.config/arctis_manager/.software_rendering`); if
that does not help either, the same pages open in the browser.

## Versions

This build has its own numbers: `V.R.0.2` is workspace version `0.2.0` in
`Cargo.toml` and `pkgver=0.2` in the PKGBUILD. Pushing the tag `V.R.0.2` builds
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
`../oracle/run.sh --rust` watches the built programs at rest in a disposable PipeWire (see
`../oracle/README.md`). `tools/sandbox.sh <command>` runs a command with its own PipeWire, session bus and
HOME (needs `bwrap`). `PORTING.md` has the conventions.
