**First preview of the Rust version of Arctis Sound Manager**, for people who want to test it. The usual version is unaffected: it is still the one to use every day, and it never offers this one as an update.

The port is the work of @Denkiyaa (#485).

### Install

| System | |
|---|---|
| Arch, CachyOS | `sudo pacman -U ./arctis-sound-manager-rs-*.pkg.tar.zst` |
| Ubuntu 24.04+, Mint 22+, Debian 13 | `sudo apt install ./arctis-sound-manager-rs_*.deb` |
| Fedora 43+ | `sudo dnf install --allowerasing ./arctis-sound-manager-rs-*.rpm` |
| SteamOS, Bazzite, Silverblue | from a checkout of the `rust` branch: `bash scripts/distrobox-install.sh --rust` |

It **replaces** the Python version, because both drive the same headset. Your settings are kept. Save them first anyway: `cp -a ~/.config/arctis_manager ~/arctis_manager.bak`

On a Steam Deck with Decky Loader, the SteamOS script also installs the Game Mode plugin. By hand: Decky → Settings → Developer → *Install plugin from URL*, with the address of `arctis-sound-manager-decky.zip` below.

### Go back

Install `arctis-sound-manager` again the way you did before (on Fedora, add `--allowerasing`). In a container, run the script without `--rust`.

### Known limits

- SteamOS, Bazzite, Silverblue and the Steam Deck plugin have not been tried with this version on real devices.
- It does not remove an ASM installed with `pipx` or `pip`: run `pipx uninstall arctis-sound-manager` first.
- No repository: updates are announced in the app and installed by hand.
- The headset is only driven through hidraw. There is no libusb mode, and so no *Headset access* setting.
- Everything else in v1.7.25 is there: device shortcuts (`asm-cli cycle`), automatic ducking, the behaviour watch (`asm-cli watch`), openSUSE packages, HDMI outputs that stay selected. Some of it has only been tested without real hardware: ducking, shortcuts on Hyprland, the Arctis Pro Wireless.

Please say **V.R.0.1** in your bug reports.
