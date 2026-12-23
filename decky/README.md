# Arctis Sound Manager for Decky

Control [Arctis Sound Manager](https://github.com/loteran/Arctis-Sound-Manager)
from the Steam Deck's Quick Access menu, in Game Mode:

- headset state: power, battery, spare battery, noise cancelling
- volume and mute of each channel (Game, Chat, Media, Aux)
- the Sonar EQ preset of each channel, from your favorites
- which channel each playing app goes to (saved, like dragging it in the mixer)
- **Repair audio**: restarts the audio effects and WirePlumber, never PipeWire

The plugin is a remote control: it runs the `asm-cli` of the Arctis Sound
Manager installed on the machine and holds no audio logic of its own.
**Arctis Sound Manager must be installed first** (from Desktop Mode).

## Install

Decky → Settings → Developer → *Install plugin from URL*:

```
https://github.com/loteran/Arctis-Sound-Manager/releases/latest/download/arctis-sound-manager-decky.zip
```

## Build

```
scripts/build-decky-zip.sh      # from the repository root → build/decky/
```

License: GPL-3.0-or-later (see LICENSE; based on decky-plugin-template, BSD-3-Clause).
