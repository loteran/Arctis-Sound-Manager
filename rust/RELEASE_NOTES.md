**First preview of the Rust version of Arctis Sound Manager**, for people who want to test it. The usual version is unaffected: it is still the one to use every day, and it never offers this one as an update.

The port is the work of @Denkiyaa (#485).

### Install (Arch, CachyOS and derivatives)

Download the `.pkg.tar.zst` below, then:

```bash
sudo pacman -U ./arctis-sound-manager-rs-*.pkg.tar.zst
```

It **replaces** the Python version, because both drive the same headset. Your settings are kept. Save them first anyway: `cp -a ~/.config/arctis_manager ~/arctis_manager.bak`

### Go back

```bash
sudo pacman -S arctis-sound-manager
```

(`paru -S` or `yay -S` if you installed it from the AUR.)

### Known limits

- There is no `.deb` or `.rpm`; Bazzite and SteamOS are untested.
- Missing compared with v1.7.25: device shortcuts (`asm-cli cycle`), automatic ducking, and the latest fixes, such as remembering an HDMI output.

Please say **V.R.0.1** in your bug reports.
