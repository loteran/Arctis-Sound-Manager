**Second preview of the Rust version of Arctis Sound Manager**, for people who want to test it. The usual version is unaffected: it stays the one to use every day, and it never offers this one as an update.

**A huge thank you to @Denkiyaa**, who wrote this port: the daemon, the window, the command line, the setup, the router and Clips (#485).

### New in V.R.0.2

- **Aux has its own Spatial Audio settings, and they apply.** They were saved over Media's: check your Media settings if you moved them on the Aux tab (#499, thanks @pouya6672).
- **Volume Boost and Smart Volume changed on the Aux tab apply too**, and every tab shows their current value.
- **Bluetooth on/off is no longer reversed** on the Arctis Nova 7 Gen 2 and 7P Gen 2 (#497, diagnosed by @samu112).
- **A headset hidden by a blacklisted kernel driver is explained** in the log and the bug report (#479).

### What changes from the usual version

- Small native programs: no Python, no PySide6, no pip.
- PipeWire is followed from inside instead of starting `pw-dump`, `pactl` and `systemctl` over and over. In the measurements of #485, against the Go build it comes from, the background services used 7 CPU ticks instead of 211 over 40 seconds.
- A new window, with roomier pages.
- A card for the DualSense: one level for its speaker, one for its vibrations.
- The headset is only driven through hidraw. There is no libusb mode, and so no *Headset access* setting.

The rest follows v1.7.27, with the same settings, presets, profiles and `asm-cli` commands.

### Install

Save your settings first. They are kept, but this is a preview:

```bash
cp -a ~/.config/arctis_manager ~/arctis_manager.bak
```

Download the package for your system below, then:

| System | Command |
|---|---|
| Arch, CachyOS, Manjaro | `sudo pacman -U ./arctis-sound-manager-rs-0.2-1-x86_64.pkg.tar.zst` |
| Ubuntu 24.04+, Mint 22+, Debian 13+ | `sudo apt install ./arctis-sound-manager-rs_0.2-1_amd64.deb` |
| Fedora 43+ | `sudo dnf install --allowerasing ./arctis-sound-manager-rs-0.2-1.fc43.x86_64.rpm` |
| openSUSE Tumbleweed | `sudo zypper install --allow-unsigned-rpm ./arctis-sound-manager-rs-0.2-1.fc43.x86_64.rpm` |

SteamOS, Bazzite, Silverblue:

```bash
git clone --branch rust --depth 1 https://github.com/loteran/Arctis-Sound-Manager.git
cd Arctis-Sound-Manager
bash scripts/distrobox-install.sh --rust
```

It **replaces** the usual version, because both drive the same headset. An ASM installed with `pipx` or `pip` is not removed: run `pipx uninstall arctis-sound-manager` first.

On a Steam Deck with Decky Loader, the script also installs the Game Mode plugin. By hand: Decky → Settings → Developer → *Install plugin from URL*, with the address of `arctis-sound-manager-decky.zip` below.

### Go back

Install `arctis-sound-manager` again the way you did before (on Fedora, add `--allowerasing`). On SteamOS, Bazzite and Silverblue, run the script without `--rust`. Your settings stay.

### Known limits

- The packages were installed and the window opened on every system above, but without a headset, and in a container for SteamOS and Bazzite. Real use so far: CachyOS.
- Not tried on real devices: the Steam Deck plugin, automatic ducking, shortcuts on Hyprland, the Arctis Pro Wireless.
- There is no package repository: updates are announced in the app and installed by hand.
- Some texts are still in English in the other languages.

Please say **V.R.0.2** in your bug reports.
