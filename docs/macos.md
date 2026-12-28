# Arctis Sound Manager on macOS

ASM's Rust build runs on macOS for **headset control** and the **equaliser**. The other audio features are Linux only for now.

## What works on macOS

- **Headset settings**: sidetone, mic volume, auto shutdown, and the other settings on the Headset page.
- **Headset status**: battery, power state, the ChatMix dial position.
- **DAC page and OLED**: on base stations that have them. With **Turn screen off while the session is locked or idle**, the base's screen goes dark while the Mac is locked, its display asleep, or nobody has used the keyboard or mouse for 5 minutes.
- **Sleep**: after the Mac wakes, ASM takes the headset back and sends its settings again, as after a replug.
- **The Mac's output follows the headset** (Headset › Events, the rows for the headset connecting and disconnecting):
  - **Redirect Audio on Connect** (on by default) makes the headset the Mac's output when it comes online, or the equaliser's BlackHole while the equaliser runs;
  - **Redirect Audio on Disconnect** moves the output to the device picked below it when the headset goes off, or to the Mac's own speakers when none is picked or it is unplugged. An output you already moved elsewhere is left alone. Picking another device while the headset is away moves the sound there at once.
- **The microphone follows the headset** (Headset › Events, the connect, disconnect and mic-muted rows): **Switch the mic** moves to the alternate microphone picked under it while the headset is off or its mic muted, and back to the headset's after. While the equaliser processes the microphone, apps keep recording its BlackHole and only the mic it reads changes; otherwise the Mac's input moves.
- **Separate left and right volume** (Headset page): while the Sonar equaliser plays the Mac's sound, it sets each ear's level itself. Otherwise the headset's own **Balance** (the one in System Settings › Sound) carries the difference between the two sides, on headsets that have one; on the others the levels only apply with the equaliser on. While the equaliser plays, ASM keeps that Balance centred so the difference is not applied twice, and it only puts back a Balance it set itself.
- **Generic mode** (Settings › Without a SteelSeries headset): ASM without a SteelSeries headset. Pick the output, and optionally the microphone, under it: the equaliser and the Micro tab then run on them as on a headset, when their own **Play on** and **Microphone** are left on automatic.
- **Equaliser** (Equalizer page), see [Equaliser](#equaliser):
  - the headset's own 10-band EQ (Custom EQ), on headsets that have one (Arctis Nova family, GameBuds);
  - the Sonar EQ on the Mac's sound, on every headset: parametric curve, Sonar presets, Bass / Voice / Treble, Boost, Smart Volume and Spatial Audio, for stereo and 5.1 / 7.1 sources;
  - the Micro channel on the headset's microphone: curve, presets, noise reduction, noise gate and compressor;
  - **Automatic preset per game**, see [below](#automatic-preset-per-game).
- **At login** (Headset › Events, **When you log in**): **Start Arctis Sound Manager**, see [Start at login](#start-at-login), and **Download new Sonar presets**, which fetches the community presets when the app starts.
- **Themes**, including **Follow the system**, which takes macOS's light or dark appearance and accent colour.
- **Tray**: battery and status in the menu bar, the Sonar presets, and **Maintenance › Restart the daemon**.
- **Updates**: when the daemon still runs the code from before an update, the window offers to restart it, see [Restart the daemon](#restart-the-daemon).
- **CLI**: `asm-cli status` and the `asm-cli tools` probes.

The ChatMix dial still mixes game and chat as usual. On headsets that have one, such as the Arctis 9, the mix is done in the dongle itself. ASM only shows the dial position.

## What does not work on macOS

Everything built on PipeWire is hidden on macOS:

- the Game / Chat / Media / Aux channels and their mixer (Home page): the Sonar EQ runs on the Mac's whole sound, as one channel;
- the microphone's noise cancelling (RNNoise, DeepFilterNet): they are Linux plugins;
- Streamer mode (the Stream Mix for OBS);
- Clips, the media router and Stream Guard.

macOS has no equivalent of PipeWire's virtual sinks and filter-chain. Splitting the sound per app would mean writing a CoreAudio driver.

Also not supported yet:

- the GameBuds charging case;
- "Now playing" on the base's screen: it reads MPRIS, which macOS does not have;
- the **Chat/Mix Overlay** and **DAC Wheel Overlay**, and the global device shortcuts: they follow PipeWire's streams, or are the desktop's.

## How it works

The headset is driven through **hidapi** (IOHIDManager) where Linux has hidraw, and its interfaces are shared with the system. The sound goes through CoreAudio, in the daemon (`rust/crates/asm-macos`).

The window is the same web page as on Linux, shown in the system's WebKit; the icon is a menu bar item.

The daemon and the GUI talk over D-Bus: Homebrew's session bus when its LaunchAgent runs, otherwise a bus of ASM's own. The first of them to start runs it with the `dbus-daemon` the app ships (or Homebrew's, from a checkout), its socket in `/tmp/arctis-<uid>/dbus-session`, and it keeps running after both quit, as a session bus would.

## Install

### The app

The app needs **macOS 15 (Sequoia) or later**, and nothing else: no
Homebrew. BlackHole is only needed for the
[equaliser](#equaliser).

1. Take the DMG for your Mac's processor: `arm64` for Apple silicon (M1 and
   later), `x86_64` for Intel. **About This Mac** says which (**Chip** or
   **Processor**).
2. Open the DMG and drag **Arctis Sound Manager** onto **Applications**.
3. Open it once from **Applications**. macOS refuses: the app is not
   notarised by Apple, which takes a paid Apple developer account. Click
   **Done** (not **Move to Bin**), open **System Settings › Privacy &
   Security**, scroll to **Security**, click **Open Anyway** next to
   *"Arctis Sound Manager" was blocked*, then **Open Anyway** again and your
   password. macOS then opens it like any other app. From a terminal, this
   does the same, before the first opening:

   ```bash
   xattr -dr com.apple.quarantine "/Applications/Arctis Sound Manager.app"
   ```

   Right-clicking the app and choosing **Open** no longer works since
   macOS 15.

The app lives in the menu bar (no Dock icon) and starts the daemon itself.
To start both at login, see [Start at login](#start-at-login).

### From the source

You need Rust 1.90 or later, Xcode's command line tools, and a `dbus-daemon`
(ASM starts a session bus of its own with it when none runs):

```bash
brew install rust dbus
```

```bash
cargo build --release --manifest-path rust/Cargo.toml -p asm-gui -p asm-daemon -p asm-cli
```

## Run

The GUI starts the daemon itself:

```bash
rust/target/release/asm-gui
```

To keep only the menu bar icon, start it with `--systray`. To see the
daemon's messages, start it first in a terminal of its own:

```bash
rust/target/release/asm-daemon
```

To check the headset from the command line:

```bash
rust/target/release/asm-cli status
```

## Equaliser

The Equalizer page works as on Linux, with what macOS allows:

- **Custom EQ** writes the 10 bands into the headset itself. Only the
  headsets that have an on-device EQ offer it (the Arctis Nova family, the
  GameBuds). Nothing has to run on the Mac.
- **Sonar** runs the Sonar EQ on the Mac's sound. An app cannot filter what
  the Mac plays without a driver, so this goes through
  [BlackHole](https://github.com/ExistentialAudio/BlackHole), a free loopback
  driver:

  ```bash
  brew install blackhole-2ch
  ```

  Then, at the top of the Sonar EQ, turn on **Apply the EQ to the Mac's
  sound**. The daemon moves the system output to BlackHole 2ch, reads it,
  runs the Game tab's curve (presets, bands, Bass / Voice / Treble, Boost,
  Smart Volume, Spatial Audio)
  and plays the result on the headset. **Play on** picks another output,
  for instance a headset whose name does not contain Arctis or SteelSeries.

  Turning it off, switching to Custom EQ, unplugging the headset or
  stopping the daemon puts the system output back where it was. If you
  pick another output in the menu bar while it runs, ASM leaves it there.

  Reading BlackHole counts as using the microphone for macOS. From a
  terminal, the terminal's own permission covers it. The app asks for it
  the first time the EQ starts: allow it, or the EQ plays silence. A denied
  or stale permission is under **System Settings › Privacy & Security ›
  Microphone**, or reset with
  `tccutil reset Microphone com.github.arctis-sound-manager`. A rebuilt
  app is a new app to macOS and may ask again.

  **Spatial Audio** places the Mac's sound on virtual speakers around you,
  through the **Surround profile** chosen under it (the same
  HeSuVi set as on Linux). Immersion, Distance (a plate reverb, as on
  Linux) and the speakers' levels apply. A stereo source has only the two
  front speakers; for the others, see 7.1 sources below. Speakers mode
  folds the speakers to stereo, with their levels, as on Linux.

  The EQ adds about 10 ms of latency, 15 ms with Spatial Audio.

- **7.1 sources.** BlackHole 2ch only carries stereo, so for films and
  games in 5.1 or 7.1 the Mac's sound goes through BlackHole 16ch instead
  (`brew install blackhole-16ch`):

  1. Open **Audio MIDI Setup**, select **BlackHole 16ch**, click
     **Configure Speakers**, and pick **7.1 Surround** (or 5.1) under
     **Multichannel**. Apps only play surround to a device set up for it.
  2. Turn on **7.1 sources** at the top of the Sonar EQ.

  The daemon reads the speakers set for BlackHole 16ch and runs the EQ on
  each of them. With Spatial Audio, each speaker gets its own place, as
  with HeSuVi on Linux; without it, the speakers are folded to stereo (the
  centre and surrounds at -3 dB, the LFE left out, as on Linux). "Only for
  surround sources" works too: macOS does not tell what an app plays, so
  ASM treats the sound as surround while anything comes out of the
  speakers beyond the front pair, and for 10 seconds after. Spatial Audio
  only turns on once those speakers have played for 10 seconds, with
  pauses of 2 seconds at most: a web page that opens a short 8-channel
  stream (Cloudflare's browser check) does not flip the sound.

  The microphone then goes through BlackHole 2ch instead of 16ch (the next
  item): both BlackHoles are needed for both.

- **The Micro tab** runs on the headset's microphone, through a second
  BlackHole: whatever is written to a BlackHole comes out of it, and the
  2ch one already carries the Mac's sound (with 7.1 sources on, the two
  swap: the microphone goes through BlackHole 2ch).

  ```bash
  brew install blackhole-16ch
  ```

  Turn on **Process the microphone** at the top of the Sonar EQ. The daemon
  reads the headset's microphone (or the one picked next to the switch),
  runs the Micro tab's curve, Background and Impact Noise Reduction, the
  noise gate and the compressor, and writes the result to BlackHole 16ch,
  which becomes the Mac's input. Apps that use the system microphone hear
  the processed voice; in an app with its own microphone setting, pick
  BlackHole 16ch. Turning it off puts the input back, as for the output. The headset's ChatMix dial and its
  chat output are not affected: only the system output goes through the
  EQ.

## Automatic preset per game

**Automatic preset per game**, at the top of the Sonar EQ, applies a Game
tab preset while a game runs, as on Linux: the preset named like the game,
or the one you pick for it in the menu bar (**Preset for <game>**). A
preset you pick by hand while the game runs is remembered for it.

macOS cannot tell which app is playing sound, so ASM looks at the running
apps instead:

- a **Steam game**: anything running from a Steam library's
  `steamapps/common` folder. It is known by its Steam id, as on Linux, so a
  preset tied to a game on one follows it on the other;
- any other **app filed under Games** (its `LSApplicationCategoryType`):
  Mac App Store and Apple Arcade games, and most games sold outside the
  store.

Launchers that file themselves under Games (Steam, Apple's Games app,
Epic, Battle.net, GOG Galaxy, Heroic) and cloud or remote play clients
(GeForce NOW, Parsec) are left out. Windows games run through CrossOver
or Whisky are not recognised. The preset changes without cutting the
sound.

## Build the app

`macos/build-app.sh` builds **Arctis Sound Manager.app**, with the GUI, the
daemon, `asm-cli` and a `dbus-daemon`, and a DMG to hand it out. It needs
Rust, [uv](https://docs.astral.sh/uv/) (to build `dbus-daemon`) and Xcode's
command line tools (`xcode-select --install`):

```bash
./macos/build-app.sh            # this Mac's processor
./macos/build-app.sh x86_64     # Intel
./macos/build-app.sh arm64      # Apple silicon
```

Building for the other processor needs its Rust target, which rustup
installs (`rustup target add x86_64-apple-darwin`) and Homebrew's Rust does
not have.

Each run gives `dist/<arch>/Arctis Sound Manager.app` and
`dist/Arctis-Sound-Manager-<version>-<arch>.dmg`. To install the one you
built:

```bash
cp -R "dist/$(uname -m)/Arctis Sound Manager.app" /Applications/
```

What the script does:

- builds `dbus-daemon` from the D-Bus release (`macos/build-dbus.sh`, once,
  into `build/dbus/`): one binary for both processors, linked only against
  what macOS has;
- builds the programs for macOS 15 and puts them in the app with the device
  profiles, translations, images, presets and surround profiles;
- signs the app *ad hoc*, without a developer certificate: enough for macOS
  to run it, not to trust a downloaded copy without **Open Anyway** (see
  [The app](#the-app));
- checks every binary in the app (`macos/check-bundle.py`): each must hold
  code for that processor and run on macOS 15.

Built on this Mac, the app opens directly: only downloaded files are
checked by Gatekeeper. Each build signs it anew, so macOS asks again for
the microphone (the equaliser's BlackHole) after an update.

Opening the app also starts the daemon in the background, when none is
running; quitting the app leaves the daemon running. The daemon logs to
`~/Library/Logs/asm-daemon.log`. The CLI is inside the app:

```bash
"/Applications/Arctis Sound Manager.app/Contents/MacOS/asm-cli" status
```

If you move the app after turning on **Start Arctis Sound Manager** (see
[Start at login](#start-at-login)), turn it off and on again so the
LaunchAgents point at the new place.

## Start at login

In the GUI, open the **Headset** page, then in the **Events** card the
**When you log in** row, and turn on **Start Arctis Sound Manager**. It writes two LaunchAgents in `~/Library/LaunchAgents`, one for the daemon
(`com.github.arctis-sound-manager.daemon`) and one for the menu bar icon
(`com.github.arctis-sound-manager.gui`). They point at the programs next to
the GUI that wrote them: the app's, or your checkout's.

The agents start at the next login: turning the switch on does not start a
second daemon or icon next to the ones already running. Turning it off
deletes the agents and leaves the running processes alone.

The daemon logs to `~/Library/Logs/asm-daemon.log`.

## Restart the daemon

**Maintenance › Restart the daemon** in the menu bar, or **Restart** next to
**Daemon** on the Settings page, stops asm-daemon and starts it again: after
replugging a dongle, or when the equaliser or the headset settings stop
answering. It stops the daemon cleanly (the equaliser gives the system
output and input back), kills it if it does not stop within 10 seconds, then
starts it through its LaunchAgent when **Start Arctis Sound Manager** is on,
or from the app otherwise. From a terminal, with the LaunchAgent loaded:

```bash
launchctl kickstart -k gui/$(id -u)/com.github.arctis-sound-manager.daemon
```

Nothing restarts the daemon after an update: a new copy of the app, or a
new build in a checkout, leaves the old daemon running. It then ignores
settings it does not know, and their switches flip back. The window notices
it and shows a banner over every page, with a **Restart** button that
restarts the daemon. The check compares the program the daemon started from
with the one on disk.

## Troubleshooting

- **`No D-Bus session bus, and no dbus-daemon to start one` in the log.** From a checkout: `brew install dbus`. The app has its own; this means it was damaged, so copy it again.
- **`dbus-daemon did not start` or `does not answer` in the log.** ASM's own bus could not start in `/tmp/arctis-<uid>`. Check that the folder belongs to you; deleting it and restarting the app starts a new bus.
- **`bus name name.giacomofurlan.ArctisManager.Next is already taken`.**
  Another program holds the daemon's name on the session bus, most often
  the Python version's daemon. Quit it, or stop it with
  `launchctl bootout gui/$(id -u)/com.github.arctis-sound-manager.daemon`
  when a LaunchAgent started it.
- **macOS asks for Input Monitoring.** Grant it to the app, or to your terminal. Reading some HID interfaces needs it, depending on the headset.
