<p align="center">
  <img src="docs/images/asm-logo.png" alt="Arctis Sound Manager logo" width="150">
</p>

<h1 align="center">Arctis Sound Manager</h1>

<p align="center"><a href="https://ko-fi.com/W7W31VXIVC"><img src="https://ko-fi.com/img/githubbutton_sm.svg" alt="ko-fi"></a></p>


[![Latest release](https://img.shields.io/github/v/release/loteran/Arctis-Sound-Manager)](https://github.com/loteran/Arctis-Sound-Manager/releases/latest)
[![License: GPL-3.0](https://img.shields.io/badge/license-GPL--3.0-blue)](LICENSE)
[![Platform](https://img.shields.io/badge/platform-Linux-lightgrey)](https://github.com/loteran/Arctis-Sound-Manager)
[![Crowdin](https://badges.crowdin.net/arctis-sound-manager/localized.svg)](https://crowdin.com/project/arctis-sound-manager)
[![Discord](https://img.shields.io/badge/Discord-Join%20us-5865F2?logo=discord&logoColor=white)](https://discord.gg/tbG4D5AnVz)
[![ASM Presets](https://img.shields.io/badge/EQ%20Presets-Community%20site-FB4A00)](https://loteran.github.io/asm-presets/)
[![ASM Themes](https://img.shields.io/badge/Themes-Community%20site-8B5CF6)](https://loteran.github.io/asm-presets/#themes)
[![Steam Deck](https://img.shields.io/badge/Steam%20Deck-Decky%20plugin-1A9FFF?logo=steamdeck&logoColor=white)](#steam-deck-control-from-game-mode-decky)

> [!IMPORTANT]
> ## 🦀 You are on the `rust` branch
> This is the **Rust preview** of ASM (`V.R.0.2`), for testing. It keeps your settings and takes the place of the usual version. To install it on Arch, CachyOS and derivatives:
>
> ```bash
> git clone --branch rust --depth 1 https://github.com/loteran/Arctis-Sound-Manager.git
> cd Arctis-Sound-Manager/rust/packaging/arch && makepkg -si
> ```
>
> **[What changes, the other distributions, and how to go back →](rust/README.md)** · The rest of this page describes the [usual version](https://github.com/loteran/Arctis-Sound-Manager/tree/main), which is still the one to use every day.

> [!NOTE]
> ## 🔬 Help map your headset
> SteelSeries' specifications list more settings for most headsets than ASM offers today (base station screen, line out, stream mix, mic and Bluetooth EQ…). With ASM **1.6.2** or later and your headset on, run this once — read-only, about a minute, nothing is changed:
>
> ```bash
> asm-cli tools probe
> ```
>
> Then attach `~/asm-probe.json` to **[#331](https://github.com/loteran/Arctis-Sound-Manager/issues/331)** with your headset's name. One file per model is enough to add what its specification defines.

The SteelSeries GG and Sonar alternative for Linux: manage your **SteelSeries Arctis headset on Linux** — device settings, 4-channel audio mixer (Game / Chat / Media / Output), automatic media routing, and a full **Sonar EQ** system powered by PipeWire filter-chain. New here? [What works on Linux out of the box, and what ASM adds](https://loteran.github.io/Arctis-Sound-Manager/steelseries-headset-linux.html).

<p align="center">
  <a href="https://youtu.be/j8nwJNg1EzA">
    <img src="https://i.ytimg.com/vi/j8nwJNg1EzA/maxresdefault.jpg" alt="Arctis Sound Manager — SteelSeries GG &amp; Sonar for Linux, presentation video on YouTube" width="800">
  </a>
  <br>
  <em>▶ <a href="https://youtu.be/j8nwJNg1EzA">Watch the presentation on YouTube</a> (2:48) · <a href="https://github.com/loteran/Arctis-Sound-Manager/blob/main/docs/images/asm-demo.mp4">short demo</a></em>
</p>

**Supported Arctis headsets on Linux:** Arctis Nova Pro Wireless, Arctis Nova Pro Wired, Arctis Nova Pro Omni, Arctis Nova Elite, Arctis Nova 7 (Gen 1 & Gen 2), Arctis Nova 7P, Arctis Nova 5 / 5X, Arctis Nova 3 / 3P / 3X, Arctis 7, Arctis 7+, Arctis 5 (2017 & 2018), Arctis 9 Wireless, Arctis Pro Wireless, Arctis 1 / 7X / 7P Wireless, and Arctis GameBuds / GameBuds X — full list with Product IDs in [Supported devices](#supported-devices).

> 🎚️ **[ASM Presets](https://loteran.github.io/asm-presets/)** — browse and share community EQ presets!
> 🎨 **[ASM Themes](https://loteran.github.io/asm-presets/)** — browse and share color themes, previewed on a miniature of the app!
> 🎮 **[Steam Deck plugin (Decky)](#steam-deck-control-from-game-mode-decky)** — control ASM from Game Mode's Quick Access menu: channel volumes and mute, EQ presets, app routing and audio repair, no desktop needed!
> 💬 **[Join the Discord](https://discord.gg/tbG4D5AnVz)** — chat, share presets and get help from the community!
> 📝 **[Share your experience in Discussions](https://github.com/loteran/Arctis-Sound-Manager/discussions)** — feedback helps improve compatibility for everyone!


---

## Table of contents

- [Arctis Sound Manager](#arctis-sound-manager)
  - [Table of contents](#table-of-contents)
  - [Features](#features)
    - [🎚️ Audio mixer](#️-audio-mixer)
    - [🎛️ EQ \& audio processing](#️-eq--audio-processing)
    - [🎬 Clips](#-clips)
    - [🛡️ Stream Guard](#️-stream-guard)
    - [🎧 Device control](#-device-control)
    - [⚙️ App \& system](#️-app--system)
  - [Screenshots](#screenshots)
  - [Supported devices](#supported-devices)
  - [Installation](#installation)
  - [First launch](#first-launch)
    - [System tray mode](#system-tray-mode)
    - [Autostart at login](#autostart-at-login)
  - [Upgrading](#upgrading)
  - [How the mixer works](#how-the-mixer-works)
  - [Sharing and downloading EQ presets](#sharing-and-downloading-eq-presets)
    - [Exporting a preset](#exporting-a-preset)
    - [Importing a preset](#importing-a-preset)
    - [Community site — ASM Presets](#community-site--asm-presets)
  - [Controlling channels from a key](#controlling-channels-from-a-key)
  - [Headset status in scripts and status bars](#headset-status-in-scripts-and-status-bars)
  - [EQ presets, app routing and repair from the command line](#eq-presets-app-routing-and-repair-from-the-command-line)
  - [Steam Deck: control from Game Mode (Decky)](#steam-deck-control-from-game-mode-decky)
  - [Virtual surround 7.1](#virtual-surround-71)
  - [Themes](#themes)
    - [Custom themes](#custom-themes)
    - [Sharing and downloading themes](#sharing-and-downloading-themes)
    - [Community site — ASM Themes](#community-site--asm-themes)
  - [Translations](#translations)
  - [Community stats](#community-stats)
  - [Uninstall](#uninstall)
  - [Troubleshooting](#troubleshooting)
    - [Safe mode (EQ auto-disabled after a crash)](#safe-mode-eq-auto-disabled-after-a-crash)
  - [Reporting a bug](#reporting-a-bug)
    - [In-app reporter (recommended)](#in-app-reporter-recommended)
    - [CLI equivalents](#cli-equivalents)
    - [Behaviour watch (for bug hunting)](#behaviour-watch-for-bug-hunting)
    - [Tips for a good report](#tips-for-a-good-report)
  - [Development](#development)
  - [Project structure](#project-structure)
  - [💬 Share your experience](#-share-your-experience)
  - [Contributors](#contributors)

---

## Features

### 🎚️ Audio mixer

#### Channels

- **Game, Chat and Media** — three virtual sinks, like Sonar, plus an optional **Aux** channel.
- **Output channel** — a fifth card for an external device: HDMI, speakers, another sound card.
- **Mic card** — the volume of what your apps record, which microphone feeds it, and which apps are recording.
- **Master card** — the headset's own output. On a base station or GameDAC, a gauge shows where its volume wheel sits.
- **Show only the cards you use** — hide any card from the *Channels* menu; the channel keeps working.
- **Per-card output and EQ preset** — each card shows the device it plays on, and a picker for that channel's favourite presets.

#### ChatMix and ducking

- **Software ChatMix bar** — balances Chat against the channels you include, follows the headset's ChatMix dial, and fades like Sonar.
- **Automatic ducking** _(off by default)_ — while someone speaks on Chat, Game, Media and Aux go down (light, medium or strong), then come back.
- **On-screen overlays** — turning the ChatMix dial or a base station's wheel shows a bar, even over fullscreen games (KDE, wlroots, X11, GNOME).

#### Apps and routing

- **Apps as icons** — every card shows the apps playing through it. Drag an icon onto another card, or click it, to move the app; the choice is remembered.
- **Automatic media routing** — browsers and video players (Firefox, VLC, mpv…) go to Media on their own.
- **Smart stream adoption** — apps already playing when ASM starts are pulled into Media instead of staying elsewhere.
- **Bring audio to headset** — one click in the tray menu moves every app stuck on the wrong output back to your headset.
- **Native PipeWire apps** — apps that bypass PulseAudio (mpv, Haruna…) are detected too.

#### Streaming and control

- **Streamer mode** — a second, independent mix of Game, Chat, Media, Aux and your processed mic, delivered as a *Stream Mix* source for OBS. Viewers hear the clean game; your own mix is untouched.
- **True multichannel output** — 5.1 / 7.1 goes to a receiver or TV as is, and is folded cleanly into stereo for a stereo device.
- **Keyboard control** — `asm-cli volume game +5`, `chat mute`, `media 40`… bind it to any key or macropad dial in your desktop's shortcut settings ([details](#controlling-channels-from-a-key)).

### 🎛️ EQ & audio processing

#### Sonar EQ (Game, Chat and Mic)

- **Parametric EQ** — interactive curve, up to 10 bands per channel, applied live.
- **Presets** — 353 Game, 9 Chat and 14 Mic presets, searchable, with 9 favourite slots. A Mic preset also sets the mic processing.
- **Automatic preset per game** — the matching preset is applied when a game starts (Steam, Lutris, Heroic or by executable), like GG's QuickSet. A preset you pick by hand is remembered for that game. Works in the Steam Deck's Game Mode too.
- **Macro sliders** — Bass, Voice and Treble (±12 dB).
- **Volume Boost** — up to +12 dB at the end of the chain.
- **Smart Volume** — Sonar's loudness targets: Quiet, Balanced, Loud.

#### Spatial Audio (Game, Media and Aux)

- **Virtual 7.1** — HeSuVi surround fed with the game's real surround channels.
- **Immersion and Distance** — 0–12 dB of immersion and a reverb slider.
- **Virtual speakers** — Sonar-style speakers around the head; click one to set its level.
- **Only for surround sources** — an option that leaves stereo audio alone.

#### More processing

- **Custom 10-band EQ** — fixed bands from 31 Hz to 16 kHz, with your own presets.
- **Hardware equaliser** — on eleven models ASM drives the headset's own EQ, so the curve stays on the device (Nova Elite and Nova Pro Omni still in testing).
- **Microphone processing** — ClearCast (rnnoise) or **DeepFilterNet**, noise gate, compressor, and automatic switching between your headset mic and a desk mic.
- **Audio profiles** — save and restore your whole setup in one click: EQ, presets, Spatial Audio, volumes, visible cards. Switch from the Home page, the tray, `asm-cli profile <name>`, or automatically when the output changes (headset → TV).

### 🎬 Clips

_Opt-in: off by default, and it installs what it needs when you turn it on._

- **Rolling 30-second capture** — the last thirty seconds of your screen stay in memory and are written to disk only when you press Save.
- **One audio track per channel** — game, chat, media and microphone stay separate, so a clip can be re-mixed afterwards.
- **Editor with a live mixer** — every track plays at once with its own level and mute; trim and levels are saved per clip.
- **Global shortcut** — save without leaving your game.
- **Automatic arming** — the buffer arms when a game starts playing audio, and is released when the game is gone.
- **Your folder** — clips go to `ASM Clips` in your video folder; change it from the Clips page.

### 🛡️ Stream Guard

- **Screen shares carry only what you allow** — Discord's Linux client captures every playback stream, so the whole system's audio goes out to the call. Stream Guard cuts the channels you have not allowed ([details](#how-the-mixer-works)).

### 🎧 Device control

#### Status and settings

- **Device status** — battery (and the base station's spare battery), mic mute, sidetone, and more.
- **ANC / Transparent mode** — follows the physical button in real time.
- **Headset page** — sidetone, mic volume, volume limiter, sleep timer, ANC and everything else your model supports, one card per group, next to the live status.
- **Several headsets** — choose which Arctis ASM drives.

#### Automatic behaviour

- **Events** — tiles on the Settings page show what happens when the headset connects or disconnects, its mic is muted, it sits unused, you take it off or you log in. Click a tile to change it.
- **Sound follows the headset** — with the headset off, the sound goes to the device you picked, or the best other output, never to a stale default.
- **Let the headset sleep** _(experimental)_ — release the audio after N minutes without sound, so the headset's own auto-off can engage.

#### Health and repair

- **Health strip** — dots on the Home page show PipeWire, audio effects, USB and headset at a glance.
- **Automatic repair** — if the sound stops answering, ASM restarts the audio effects service (then WirePlumber, never PipeWire itself), at most twice an hour. A **Repair** button does it by hand.
- **Settings check at startup** — inconsistent settings are cleared and reported on the Home page.
- **Report a problem now** — in the tray's *Maintenance* menu, captures what is playing and the recent routing log while the problem happens.

#### Model-specific settings

| Model | What ASM adds |
|---|---|
| Nova Elite, Nova Pro Omni | Base station: line out (speaker or stream, with stream mix volumes), mic sidetone, screensaver, home screen, mic and Bluetooth EQ presets |
| Nova Pro Wireless, Nova Elite, Nova Pro Omni | Settings changed on the base or in GG are read back at start, not reset |
| Arctis Pro GameDAC _(in testing)_ | Sidetone (four levels), DAC gain, line out with stream mix, screen brightness |
| Arctis Nova Pro Wired _(in testing)_ | Line out with stream mix, screen dim timer, gain, mic volume, sidetone |
| Arctis Pro Wireless _(in testing)_ | Volume limiter, muted-mic LED, screensaver, Bluetooth at power-up, game mute during calls |
| Arctis 7 and Arctis 1 Wireless families _(in testing)_ | Microphone volume |
| Arctis GameBuds _(in testing)_ | Audio source (2.4 GHz dongle or Bluetooth), button remapping for 1- and 2-tap gestures |
| Arctis Nova 5 _(in testing)_ | Audio source: the 2.4 GHz dongle alone, or Bluetooth too (Bluetooth media then plays alongside the dongle and the dongle's microphone goes silent), and which one the QuickSwitch button picked |

#### DAC OLED display

_Nova Pro Wireless / X, Nova Elite, Nova Pro Omni, Arctis Pro GameDAC, Arctis Pro Wireless base._

- **Original or custom screen** — brightness, timeout, scroll speed, per-element font size (7–30 pt).
- **Your elements, your order** — time, battery, profile, EQ preset, now playing, spare battery, ANC mode, weather (°C / °F).
- **Follows what you hear** — the EQ line shows the channel you are listening to ("Media: Bass Boost").
- **Sleeps with the session** — off while the session is locked or idle, back on when you return.

<details>
<summary><strong>Headset access: hidraw or libusb</strong></summary>

ASM talks to the headset through **hidraw** by default: the kernel keeps the headset's interfaces, and the system keeps seeing the battery. If hidraw cannot open, ASM falls back to **libusb** on its own; libusb also stays available in Settings.

udev rules written before 1.7.0 lack the hidraw lines; the setup dialog offers to rewrite them (`asm-cli udev write-rules --force --reload` does the same).

On Linux 7.3+, the kernel's `hid-steelseries-arctis` driver already polls the Arctis 1 Xbox, Arctis 7 (2018/2019) and Arctis 9 battery every 3 s. With hidraw, ASM reads those replies instead of sending the same request again.
</details>

### ⚙️ App & system

#### Everyday use

- **Works without a SteelSeries headset** — channels, Sonar EQ, Spatial Audio, routing and Clips work on any output device. Off by default; a connected Arctis always wins.
- **Plasma 6 widget** — power, battery, spare battery, ANC, mic state and ChatMix balance; the tray tooltip shows battery and ChatMix too.
- **Themes** — 6 built-in themes and a custom theme editor with live preview; share yours on the [community site](https://loteran.github.io/asm-presets/) ([details](#themes)).
- **Translations** — new languages from [Crowdin](https://crowdin.com/project/arctis-sound-manager) arrive on their own, no release needed.
- **Help page** — a built-in manual in English, French and Spanish.

#### Steam Deck and command line

- **Steam Deck Game Mode** — a Decky plugin brings volumes, mute, EQ presets, routing and repair to the Quick Access menu ([details](#steam-deck-control-from-game-mode-decky)).
- **Command line** — `asm-cli preset`, `asm-cli route`, `asm-cli repair` ([details](#eq-presets-app-routing-and-repair-from-the-command-line)).
- **Status for scripts and bars** — `asm-cli status --json` feeds Waybar, Polybar or any script ([details](#headset-status-in-scripts-and-status-bars)).

#### Maintenance

- **Self-healing dependencies** — at startup ASM checks every system component (LADSPA plugins, HRIR, PipeWire, udev rules…) and installs what is missing with one `pkexec` prompt.
- **Updates** — an in-app button checks GitHub right away.
- **One-click bug reports** — a full diagnostic is uploaded as a gist and a pre-filled issue opens.
- **Diagnostics** — `asm-daemon --verify-setup`, `asm-cli diagnose -o file.txt`, and `asm-cli tools probe` (read-only queries to the headset; its result helps map your model in [#331](https://github.com/loteran/Arctis-Sound-Manager/issues/331)).
- **Log level** — `ARCTIS_LOG_LEVEL=debug|info|warning`, honoured by the daemon, the GUI and the router.
- **Behaviour watch** _(off by default)_ — ASM checks its own background activity (anything started while idle, growing memory or file handles, log floods) and notes it in a local file. See [Behaviour watch](#behaviour-watch-for-bug-hunting).

<details>
<summary><strong>Light on your system</strong></summary>

- Switching Aux off or Spatial Audio to Off unloads their chains, and an EQ that changes nothing is a plain pass-through.
- Toggling Spatial Audio Off ↔ On, or leaving a flat EQ, restarts the audio engine once (a couple of seconds); Auto never does.
- ASM's periodic checks reuse one long-lived PulseAudio connection per process, so other audio clients (Discord) no longer see ASM connect and disconnect every few seconds.
- The media router keeps one D-Bus connection to the daemon instead of reconnecting every few seconds.
- The daemon and the router follow the PipeWire graph through one long-lived `pw-dump --monitor` instead of re-reading it every few seconds.
- The daemon only asks systemd/dinit about the filter-chain when that graph shows a problem.
- Audio actions run one at a time, so connecting, battery swaps and output changes can't hang the sound server.
</details>

---

## Screenshots

| Home — mixer | Sonar EQ |
|---|---|
| ![Home](https://raw.githubusercontent.com/loteran/Arctis-Sound-Manager/main/docs/images/screenshot_home.png) | ![Sonar](https://raw.githubusercontent.com/loteran/Arctis-Sound-Manager/main/docs/images/screenshot_sonar.png) |

| Custom EQ | Settings |
|---|---|
| ![Equalizer](https://raw.githubusercontent.com/loteran/Arctis-Sound-Manager/main/docs/images/screenshot_equalizer.png) | ![Settings](https://raw.githubusercontent.com/loteran/Arctis-Sound-Manager/main/docs/images/screenshot_settings.png) |

| Headset status | DAC — OLED display control |
|---|---|
| ![Headset](https://raw.githubusercontent.com/loteran/Arctis-Sound-Manager/main/docs/images/screenshot_headset.png) | ![DAC](https://raw.githubusercontent.com/loteran/Arctis-Sound-Manager/main/docs/images/screenshot_dac.png) |

---

## Supported devices

<!-- STATS:DEVICES:START -->
| Device | Working | Users | Product ID(s) |
|---|---|---|---|
| Arctis 1 / 7X / 7P Wireless | ✅ | 11 | $\color{royalblue}{\textbf{12b3}}$, $\color{royalblue}{\textbf{12b6}}$, $\color{royalblue}{\textbf{12d5}}$, $\color{royalblue}{\textbf{12d7}}$ |
| Arctis 5 (2018) | ✅ |  | $\color{royalblue}{\textbf{12aa}}$ |
| Arctis 7 / 7 2019 / Pro GameDAC | ✅ | 65 | $\color{royalblue}{\textbf{1260}}$, $\color{royalblue}{\textbf{12ad}}$, $\color{royalblue}{\textbf{1280}}$ |
| Arctis Pro 2019 (wired, audio only) | ✅ |  | $\color{royalblue}{\textbf{1252}}$ |
| Arctis 7+ / PS5 / Xbox / Destiny | ✅ | 69 | $\color{royalblue}{\textbf{220e}}$, $\color{royalblue}{\textbf{2212}}$, $\color{royalblue}{\textbf{2216}}$, 2236 |
| Arctis 9 Wireless | ✅ | 34 | $\color{royalblue}{\textbf{12c2}}$ |
| Arctis Pro Wireless | ✅ | 84 | $\color{royalblue}{\textbf{1290}}$, $\color{royalblue}{\textbf{1294}}$ |
| Arctis Nova Pro Wireless / X | ✅ | 714 | $\color{royalblue}{\textbf{12e0}}$, $\color{royalblue}{\textbf{12e5}}$, $\color{royalblue}{\textbf{225d}}$ |
| Arctis Nova Pro Wired / Xbox Wired | ✅ | 88 | $\color{royalblue}{\textbf{12cb}}$, $\color{royalblue}{\textbf{12cd}}$ |
| Arctis Nova Pro Omni | ✅ | 126 | $\color{royalblue}{\textbf{2290}}$ |
| Arctis Nova 3 | ✅ | 21 | $\color{royalblue}{\textbf{12ec}}$ |
| Arctis Nova 3P / 3X Wireless | ✅ | 83 | $\color{royalblue}{\textbf{2269}}$, $\color{royalblue}{\textbf{226d}}$ |
| Arctis Nova 5 / 5X | ✅ | 211 | $\color{royalblue}{\textbf{2232}}$, $\color{royalblue}{\textbf{2253}}$, $\color{royalblue}{\textbf{2255}}$, $\color{royalblue}{\textbf{2264}}$ |
| Arctis Nova 7 Gen 1 | ✅ | 89 | $\color{royalblue}{\textbf{2202}}$, $\color{royalblue}{\textbf{2206}}$, $\color{royalblue}{\textbf{223a}}$, $\color{royalblue}{\textbf{227a}}$, $\color{royalblue}{\textbf{22a4}}$ |
| Arctis Nova 7 Gen 2 | ✅ | 352 | $\color{royalblue}{\textbf{22a1}}$, $\color{royalblue}{\textbf{227e}}$, $\color{royalblue}{\textbf{2258}}$, $\color{royalblue}{\textbf{229e}}$, $\color{royalblue}{\textbf{22a9}}$, $\color{royalblue}{\textbf{22a5}}$, $\color{royalblue}{\textbf{22ab}}$ |
| Arctis Nova 7P | ✅ | 25 | $\color{royalblue}{\textbf{220a}}$, $\color{royalblue}{\textbf{22a7}}$ |
| Arctis Nova Elite | ✅ | 75 | $\color{royalblue}{\textbf{2244}}$, 2249, $\color{royalblue}{\textbf{2270}}$ |
| Arctis GameBuds / GameBuds X | ✅ | 51 | $\color{royalblue}{\textbf{230a}}$, $\color{royalblue}{\textbf{2317}}$ |
<!-- STATS:DEVICES:END -->

> ✅ Confirmed by at least one opted-in user
> 🔵 Product IDs shown in **blue** are actively in use — detected on real users' devices through the app's anonymous usage stats
> 🔴 Seen in telemetry but not yet declared in a device YAML — support pending

Your model is listed but a setting you know from SteelSeries GG is missing? Run `asm-cli tools probe` and attach `~/asm-probe.json` to [#331](https://github.com/loteran/Arctis-Sound-Manager/issues/331) — one file per model is enough to add what its specification defines.

**Arctis GameBuds charging case** (`230c`, GameBuds X `231a`): when the case is plugged into the computer over USB, the Headset page also shows its battery, charging state, lid and which earbuds are seated in it. The case is read alongside the dongle, never instead of it, so plugging or unplugging it does not touch your audio.

**Find your headset's Product ID** (the 4 hex digits after `1038:`):

```bash
lsusb -d 1038:
```

If your PID isn't listed above, ASM doesn't recognise your headset yet — here's how to get it added.

<details>
<summary><b>My headset isn't recognised — how to add it (create the device YAML)</b></summary>

ASM describes each headset with a small YAML "device profile". Adding a new headset means creating (or extending) one of these. Many "new" headsets are just an existing model with a fresh Product ID (e.g. a new colorway) — in that case adding the single PID is enough.

**1. Collect your device's USB details**

```bash
lsusb -d 1038:                         # your PID = the 4 hex digits after "1038:"
lsusb -v -d 1038:XXXX > lsusb.log      # full interface/endpoint layout (replace XXXX with your PID)
asm-cli diagnose -o asm-diagnose.txt   # ASM's view of the device
```

**2. New variant of a model already in the table?**

Open the matching profile in `~/.config/arctis_manager/devices/` (e.g. `nova_elite.yaml`) and add your PID under `product_ids:`:

```yaml
product_ids:
  - 0x2244
  - 0x2270   # ← your PID
```

Then restart the daemon and test:

```bash
systemctl --user restart arctis-manager.service
```

If the device controls respond, it works. If the daemon log shows `Failed to find interface`, your command interface differs: set `command_interface_index: [<interface>, <alt_setting>]` to the HID interface from your `lsusb -v` that carries the 64-byte interrupt endpoint (often `[3, 0]`).

> ℹ️ Edits under `~/.config/arctis_manager/devices/` are perfect for testing, but may be overwritten on update — do step 3 to make support permanent.

**3. Open an issue so it ships for everyone**

[Open an issue](https://github.com/loteran/Arctis-Sound-Manager/issues/new) and attach `lsusb.log` + `asm-diagnose.txt` (and mention whether the quick edit above worked). Brand-new models can need their HID control protocol reverse-engineered from a Windows USB capture, but the `lsusb` layout is enough to get most variants added in the next release.

</details>

---

## Installation

**Quick install — any distribution, one command:**

```bash
curl -fsSL https://loteran.github.io/Arctis-Sound-Manager/install.sh | bash
```

It detects your distribution, installs the matching native package (pacman repository / COPR / PPA — or a Distrobox container on Bazzite / Silverblue / SteamOS), and runs `asm-setup` for you. Prefer to read it first? `curl … -o asm-install.sh`, inspect it, then `bash asm-install.sh`.

Or install manually for your distribution below. All native packages (AUR / COPR / PPA) pull in every dependency automatically. After installing, run `asm-setup` once — it configures udev rules, systemd services, PipeWire and downloads the HRIR file.

<details open>
<summary><strong>Arch Linux / CachyOS / Manjaro (signed repository — recommended)</strong></summary>

Needs no AUR helper, compiles nothing, and — unlike the AUR — is visible to
Discover and GNOME Software, so ASM can be installed and updated from your
software centre like any other application.

The repository is signed with this key — check that it is the one you trust:

```
76AA 4ED4 A738 B4FF 07E1  70A2 49F4 994D 1453 1BD4
```

```bash
curl -fsSL https://github.com/loteran/Arctis-Sound-Manager/releases/download/pacman-repo/arctis-sound-manager.key -o /tmp/asm.key
sudo pacman-key --add /tmp/asm.key
sudo pacman-key --lsign-key 76AA4ED4A738B4FF07E170A249F4994D14531BD4

sudo tee -a /etc/pacman.conf <<'EOF'

[arctis-sound-manager]
Server = https://github.com/loteran/Arctis-Sound-Manager/releases/download/pacman-repo
EOF

sudo pacman -Sy arctis-sound-manager
asm-setup
```

Updates then arrive with `sudo pacman -Syu`, or through your desktop's update
notifier.

For ASM to actually show up in Discover or GNOME Software, those need a
PackageKit backend — which most Arch-family installs do not ship by default.
On KDE:

```bash
sudo pacman -S --needed packagekit packagekit-qt6   # GNOME: packagekit only
```

Without `packagekit-qt6`, Discover loads no pacman backend at all and searching
for "arctis" returns nothing, however well the repository is configured. The repository also carries `python-pulsectl` and
`noise-suppression-for-voice`, which are AUR-only on plain Arch; if your distro
already provides them (CachyOS does), its own versions keep priority.
</details>

<details>
<summary><strong>Arch Linux / CachyOS / Manjaro (AUR)</strong></summary>

```bash
paru -S arctis-sound-manager
asm-setup
```
</details>

<details>
<summary><strong>Fedora / Nobara (COPR)</strong></summary>

```bash
sudo dnf copr enable loteran/arctis-sound-manager
sudo dnf install arctis-sound-manager
asm-setup
```
</details>

<details>
<summary><strong>Debian / Ubuntu (PPA)</strong></summary>

```bash
sudo add-apt-repository ppa:loteran/arctis-sound-manager
sudo apt update && sudo apt install arctis-sound-manager
asm-setup
```

> The PPA builds for Ubuntu 24.04 (Noble) and 26.04 (Resolute), and both always get the latest release.
>
> **Ubuntu 25.10 (Questing) users: the PPA is stuck on 1.2.8 for you, and `apt` will not say so.** Ubuntu ended support for 25.10 in July 2026, and Launchpad refuses new uploads for a retired series. Either:
> - **upgrade to Ubuntu 26.04** (your system stopped getting security updates anyway) — the PPA then updates ASM normally;
> - or install the `.deb` from the [latest release](https://github.com/loteran/Arctis-Sound-Manager/releases/latest), as on any other series and on Debian:
>
> ```bash
> sudo add-apt-repository -r ppa:loteran/arctis-sound-manager   # if you added it
> curl -fsSL https://api.github.com/repos/loteran/Arctis-Sound-Manager/releases/latest \
>   | grep -o 'https://[^"]*_all\.deb' | head -1 | xargs curl -fLO
> sudo apt install ./arctis-sound-manager_*.deb
> ```
>
> The [installer](#installation) does this for you: it checks what the PPA really offers before trusting it.
</details>

<details>
<summary><strong>Immutable distros (Bazzite, SteamOS, Silverblue)</strong></summary>

ASM runs inside a [Distrobox](https://distrobox.it/) container and is exported transparently to the host. Run the script for your distro directly — no need to clone:

**Bazzite** (full deps including noise-suppression-for-voice):
```bash
bash <(curl -fsSL https://raw.githubusercontent.com/loteran/Arctis-Sound-Manager/main/scripts/distrobox/bazzite.sh)
```

**SteamOS / Steam Deck:**
```bash
bash <(curl -fsSL https://raw.githubusercontent.com/loteran/Arctis-Sound-Manager/main/scripts/distrobox/steamos.sh)
```
> udev rules in `/etc/udev/rules.d/` are reset on major SteamOS updates — re-run the script after each upgrade.

**Fedora Silverblue / Kinoite:**
```bash
bash <(curl -fsSL https://raw.githubusercontent.com/loteran/Arctis-Sound-Manager/main/scripts/distrobox/silverblue.sh)
```

Each script is idempotent. Flags: `--reinstall` (rebuild container), `--no-services` (skip systemd).

**Troubleshooting — text displays as blocks (font rendering issue)**

If the ASM interface shows only squares instead of text, your fontconfig cache is likely corrupted. Run inside the Distrobox container:
```bash
rm -rf ~/.cache/fontconfig/*
fc-cache -f -v
```
Then restart ASM. *(Thanks to [H0DG3](https://github.com/H0DG3) for identifying this fix!)*

**Troubleshooting — Spatial Audio is silent / audio cuts out inside the container**

Inside a Distrobox, ASM's daemon is supposed to talk to your **host** PipeWire through the sockets the install script forwards (`pipewire-0` / `pipewire-0-manager`) — it must **not** run a second PipeWire daemon of its own. Two symptoms point at a broken container/host audio split:

- **A second PipeWire is running in the container.** The container should only *connect* to the host graph, never start its own `pipewire.service`. Check both sides:
  ```bash
  # inside the ASM container
  systemctl --user is-active pipewire filter-chain
  pipewire --version
  # on the host (a normal terminal, NOT `distrobox enter`)
  pipewire --version
  ```
  If the container and host report **different PipeWire versions**, the container's `filter-chain` (which links to the host daemon across the forwarded socket) can be unstable — a client/server version skew. Align the container's `pipewire` package with the host's, or run ASM natively.

- **`filter-chain` keeps crashing on PipeWire 1.6.7.** A shutdown race in filter-chain 1.6.7 can SIGSEGV when the service is restarted while audio is flowing (which ASM does on EQ/Spatial changes), killing the surround sink. If `coredumpctl list pipewire` shows repeated crashes tied to toggling Spatial Audio, this is the cause; a PipeWire update on the side that runs filter-chain resolves it.
</details>

<details>
<summary><strong>NixOS (flakes or classic)</strong></summary>

ASM ships a first-class NixOS module (`nix/module.nix`) that wires up udev rules, systemd user services, PipeWire filter-chain, and all LADSPA plugins automatically. The module replaces `asm-setup`, so you normally don't need to run it — but running it is safe, which is useful for the HRIR repair described below.

**Flake-based config** — add to your `flake.nix`:

```nix
inputs.arctis-sound-manager = {
  url = "github:loteran/Arctis-Sound-Manager?dir=nix";
  inputs.nixpkgs.follows = "nixpkgs";
};
```

Then in your `nixosSystem` modules:

```nix
inputs.arctis-sound-manager.nixosModules.default

{
  services.pipewire = { enable = true; alsa.enable = true; pulse.enable = true; };
  services.arctis-sound-manager.enable = true;
}
```

**Classic config** (flakes disabled):

```bash
git clone https://github.com/loteran/Arctis-Sound-Manager.git /etc/nixos/Arctis-Sound-Manager
```

In `/etc/nixos/configuration.nix`:

```nix
imports = [ /etc/nixos/Arctis-Sound-Manager/nix/module.nix ];
services.pipewire = { enable = true; alsa.enable = true; pulse.enable = true; };
services.arctis-sound-manager.enable = true;
```

Then rebuild and replug the headset once so udev applies the new rules:

```bash
sudo nixos-rebuild switch
```

> **⚠️ Spatial Audio first run — required for Game & Media audio:** open ASM → **Settings → Spatial Audio** and pick any HRIR profile. This copies the selected WAV to `~/.local/share/pipewire/hrir_hesuvi/hrir.wav` (profiles are bundled, no download needed). **Without this step, the Game and Media channels are silent** — the filter-chain convolver fails to load and only the Chat channel (which has no convolver) produces audio.

> **Stub HRIR file (installs older than v1.1.68):** the HRIR file shipped in the Nix store is a read-only 3.6 KB stub (epoch timestamp) that leaves Game and Media silent. Since v1.1.68, `asm-setup` detects undersized HRIR files and replaces them automatically. On an older install, repair it manually:
>
> ```bash
> rm ~/.local/share/pipewire/hrir_hesuvi/hrir.wav && asm-setup
> ```

> **KDE audio popup:** the small "Audio Volume" widget in the KDE taskbar only shows physical hardware sinks. The ASM virtual channels (Arctis_Game / Arctis_Chat / Arctis_Media) appear in `pavucontrol` → Playback tab or in KDE System Settings → Audio → Applications. Use those to route each app to the right channel.

Full module docs and options: [`nix/README.md`](nix/README.md).
</details>

<details>
<summary><strong>Other distros (from source)</strong></summary>

Install system deps first:
```bash
# Debian / Ubuntu
sudo apt install pipx libusb-1.0-0 libpulse0 libudev1 swh-plugins curl
# noise-suppression-for-voice (rnnoise LADSPA) is not packaged for Debian/Ubuntu —
# ASM builds it from source automatically when you enable ClearCast mic suppression.

# Fedora / Nobara
sudo dnf install pipx libusb1 pulseaudio-libs systemd-libs ladspa-swh-plugins curl
sudo dnf copr enable lkiesow/noise-suppression-for-voice
sudo dnf install ladspa-realtime-noise-suppression-plugin
```

Then install ASM:
```bash
git clone --branch main https://github.com/loteran/Arctis-Sound-Manager.git
cd Arctis-Sound-Manager
bash scripts/install.sh
```

> **PATH tip:** if `asm-cli` or `asm-daemon` are not found after install, run:
> `echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.bashrc && source ~/.bashrc`

> **USB permissions:** if the headset isn't detected, ASM shows a one-click **Install rules** dialog at startup. Manual fallback: `sudo asm-cli udev write-rules --force --reload`
</details>

---

## First launch

After `asm-setup` completes, launch the GUI with:

```bash
asm-gui
```

Or find **Arctis Sound Manager** in your application launcher (KDE, GNOME, etc.).

> The daemon (`arctis-manager.service`) starts automatically at login — the GUI is separate and must be opened manually the first time.

### System tray mode

```bash
asm-gui --systray
```

Starts minimised to the system tray. From there you can switch Audio Profiles, open the full window, or quit. This is the recommended mode for daily use.

### Autostart at login

The easiest way is the in-app toggle: **Settings → General → Start with system** — ASM handles the correct setup for your desktop environment automatically.

If the toggle doesn't work for your DE, use the manual method:

<details>
<summary><strong>KDE Plasma / GNOME (systemd user session)</strong></summary>

```bash
systemctl --user enable --now arctis-gui.service
```

An `arctis-gui.service` unit is installed by `asm-setup`. If missing:

```bash
asm-cli desktop write
systemctl --user daemon-reload
systemctl --user enable --now arctis-gui.service
```
</details>

<details>
<summary><strong>Hyprland / Sway / other wlroots compositors</strong></summary>

**Hyprland 0.55 and later (Lua config)** — add to `~/.config/hypr/hyprland.lua` (or the file it loads your autostart from, e.g. `autostart.lua`):

```lua
hl.on("hyprland.start", function()
    hl.exec_cmd("asm-gui --systray")
end)
```

**Older Hyprland (`hyprland.conf`)**, Sway and other compositors — add to the startup config:

```ini
exec-once = asm-gui --systray
```

(Sway: `exec asm-gui --systray` in `~/.config/sway/config`.)
</details>

<details>
<summary><strong>i3 / bspwm / other X11 WMs</strong></summary>

Add to your WM startup file (`~/.config/i3/config`, `~/.xinitrc`, etc.):

```bash
asm-gui --systray &
```

Or create an XDG autostart entry:

```bash
asm-cli desktop write   # writes ~/.config/autostart/arctis-sound-manager.desktop
```
</details>

---

## Upgrading

<details>
<summary><strong>Arch / CachyOS / Manjaro</strong></summary>

```bash
paru -Syu arctis-sound-manager && asm-setup
```
</details>

<details>
<summary><strong>Fedora (COPR)</strong></summary>

```bash
sudo dnf upgrade arctis-sound-manager && asm-setup
```
</details>

<details>
<summary><strong>Debian / Ubuntu (PPA)</strong></summary>

```bash
sudo apt update && sudo apt upgrade arctis-sound-manager && asm-setup
```
</details>

<details>
<summary><strong>From source</strong></summary>

```bash
cd Arctis-Sound-Manager && git pull
pipx install --force .
asm-cli desktop write
asm-cli udev write-rules --force --reload
systemctl --user daemon-reload && systemctl --user restart arctis-manager.service
```

> `pipx upgrade` may fail on wheel installs — use `pipx install --force .` instead.
</details>

---

## How the mixer works

ASM creates virtual sinks on top of your Arctis device plus one external output:

| Sink | Default use | Key |
|---|---|---|
| **Arctis_Game** | Games, general audio | G |
| **Arctis_Chat** | Voice apps (Discord, TeamSpeak…) | C |
| **Arctis_Media** | Browsers, video players | M |
| **Arctis_Aux** | Anything you want kept apart — off unless you turn it on | A |
| **External Output** | HDMI, USB speakers, sound card… (5.1 / 7.1 native) | O |

Each channel can also be sent to another device than the headset, from its card on the Home page or next to its EQ.

**Streamer mode** (off by default, switch next to the *Channels* menu) adds a second mix for OBS or any recorder. Each `Arctis_<Ch>` monitor (Game, Chat, Media, Aux) and the processed Mic feed a small stream-mix filter-chain, which publishes one stereo source, `<device> Stream Mix` (`effect_output.sonar-stream-mix`). It is tapped before the personal volumes and before the per-channel EQ and spatial audio, so the headphone EQ/HRTF and the ChatMix dial never reach it; 7.1 game audio is downmixed to stereo with the centre kept. Each channel has its own volume and mute (the *Stream* slider on its card), applied live. Turning the mode on or off restarts the filter-chain once, a short dropout like switching a preset. In OBS, add the source as an *Audio Input Capture* and remove separate desktop and mic captures.

The **media router** (`asm-router`) automatically moves browsers and video players to `Arctis_Media`. Moving an app yourself — by dragging its icon onto a card, or from its menu — is saved as a persistent override. Game clip recorders (Steam Game Recording, gpu-screen-recorder) reading a channel monitor are pointed at `Arctis_Game.monitor`; any other recorder, such as an audio visualiser, keeps the monitor it was set to.

The **stream guard** (`asm-stream-guard`) decides which of these channels a screen share is allowed to carry. Discord's Linux client offers no source picker: it creates its own capture node and links every playback stream into it, continuously, so the whole system's audio goes out to the call. Pick the allowed channels in the bar at the top of the Sonar page — Game only, by default — and the guard cuts everything else as PipeWire announces it. Sources are matched by the channel they play on, so moving an app to another channel is all it takes to include or exclude it.

The External Output card routes audio **directly** to the physical sink, bypassing virtual stereo sinks — this preserves true 5.1 / 7.1 passthrough. Pick its device from the Output card. With **Passthrough (no EQ)** on the Output tab, every app on that channel is moved onto the device itself: multichannel PCM keeps its channels and Dolby / DTS streams (for example `mpv --audio-spdif=eac3`) go out as bitstream, with no EQ. ASM also switches an HDMI card from `hdmi-stereo` to its widest available profile (`hdmi-surround71`) so 7.1 is not folded to stereo — turn off *Use the most channels the output device offers* in Settings to keep your own profile. Pins on a device survive that profile change.

---

## Sharing and downloading EQ presets

New Sonar presets that SteelSeries adds to GG are fetched from this repository at each start (one small request). To turn that off, switch off **Download new Sonar presets at startup** in **Settings**: nothing is requested any more, and the presets you already have stay.

ASM lets you share any Sonar EQ preset with one click and import presets shared by the community.

### Exporting a preset

1. Open the **Sonar EQ** tab and select or create a preset.
2. Click the **Share** button (export icon) next to the preset name.
3. Choose how to share:
   - **Copy link** — copies an `arctis-asm://import?data=…` deep link to your clipboard.
   - **Save as file** — saves a `.json` file you can send directly.
   - **Publish to community** — opens a browser form pre-filled with your preset data; sign in with GitHub and submit.

### Importing a preset

1. Open the **Sonar EQ** tab.
2. Click **Import preset** (import icon).
3. Paste one of the supported link formats, then click **Import**:
   - **ASM deep link** — `arctis-asm://import?data=…` (generated by ASM's Share button)
   - **SteelSeries community link** — `https://www.steelseries.com/deeplink/gg/sonar/config/v1/import?url=…` (links from the SteelSeries community or GG software)

ASM automatically detects the link format, downloads the preset if needed, and saves it locally.

> You can also double-click an `arctis-asm://` link in a browser if you registered the URL handler with `asm-setup`.

### Community site — ASM Presets

**[loteran.github.io/asm-presets](https://loteran.github.io/asm-presets/)** — browse, vote for, and download EQ presets shared by the community.

| Action | How |
|---|---|
| Browse presets | Open the site — no login required |
| Filter by channel / device | Use the search bar and dropdowns |
| Import a preset into ASM | Click **Import in ASM** on any card |
| Vote for a preset | Click the ♡ button (requires GitHub login) |
| Publish a preset | Click **Share a Preset**, sign in with GitHub, fill in the form |
| Delete your preset | Click 🗑 on your own preset card (only visible when logged in) |

---

## Controlling channels from a key

Sonar on Windows let you bind a key to a channel's volume. On Linux the same
thing is available, from the other end: ASM exposes the action as a command,
and your desktop binds the key.

```bash
asm-cli volume game +5          # five points up
asm-cli volume chat -5          # five points down
asm-cli volume media 40         # set an exact level
asm-cli volume game mute        # mute, unmute, or toggle
asm-cli volume game +5 chat -5  # several channels from one key
asm-cli volume --list           # what each channel is at right now
```

Bind those in your desktop's keyboard settings — KDE's *Custom Shortcuts*,
GNOME's *Custom Shortcuts*, or your window manager's config. A macropad that
sends an otherwise unused key (F20, F21…) works exactly like any other key
here, which is the usual way to get physical dials for the channels.

On Wayland, the compositor controls global shortcuts. Binding a command in
desktop settings also works where the shortcut portal is unavailable.

The volume is applied straight to PipeWire, so a bound key works whether or
not the ASM window is open, and the new level is remembered the same way the
sliders' are.

### Cycle devices per Sonar channel

Open **Device shortcuts** from the tray menu or **Settings → General**.
In each tab, check at least two devices, drag them into the desired order,
then choose a preferred key and save. For example, assign F16 to Mic to
alternate between a desk microphone and a headset. A second key can switch
Game between headphones and speakers while Chat stays on the headset.

Each press skips disconnected devices and wraps to the beginning. If none
of the selected alternatives are connected, the current route stays in
place. **Clear channel** removes that list and its shortcut. Mic changes the
input to Sonar Micro EQ, so applications can keep using the processed source.
Run the matching daemon in Sonar mode with the channel available. If a
microphone cannot be disconnected, ASM checks the capture links before
connecting the next input. A failed switch attempts to restore the previous
route, unless another selection has since taken its place. With Output
passthrough enabled, the router moves the channel's streams on its next pass.

The tray requests shortcuts through the desktop's
[GlobalShortcuts portal](https://flatpak.github.io/xdg-desktop-portal/docs/doc-org.freedesktop.portal.GlobalShortcuts.html)
using PyGObject. The desktop can assign a different key. Reopen the editor
to see the binding it reports, or use **Desktop settings** where available.

On [Hyprland with Lua](https://wiki.hypr.land/0.57.0/configuring/core/binds/),
check **Bind directly in Hyprland while ASM is running** for each channel
you want ASM to handle. This is optional. It works even if the portal
leaves the key unassigned. ASM checks existing bindings with `hyprctl`,
listens for [Hyprland events](https://wiki.hypr.land/ipc/), and restores
its bindings on startup and configuration reload. It leaves your config
files untouched and releases its own bindings on exit. If a key is in use,
pick a free one or keep your existing desktop binding and use the CLI.
Linux keyboards may report F16 as Launch (7). Other function keys can
share the mic mute or touchpad controls. ASM uses libxkbcommon and the
keyboard layouts reported by Hyprland to check key names and numeric
bindings. When Hyprland omits whether an existing binding ignores modifiers,
ASM treats its key as reserved even with different modifiers. Custom XKB
files may differ from the reported layout.

For an exact desktop binding or a macropad, leave the preferred key blank,
save your list, and use **Copy command**. These commands use the same lists
and work with the tray closed as long as the daemon is running.

```bash
asm-cli cycle micro
asm-cli cycle game
asm-cli cycle chat
asm-cli cycle media
asm-cli cycle aux
asm-cli cycle output
```

---

## Headset status in scripts and status bars

`asm-cli status` prints the headset's state; `--json` makes it readable by
Waybar, Polybar, i3blocks, desktop widgets or any script:

```bash
asm-cli status --json | jq .status.headset_battery_charge   # 90
```

```json
{"schema": 1, "daemon": true,
 "device": {"name": "Arctis Nova Pro Wireless", "vendor_id": "0x1038", "product_id": "0x12e0"},
 "power": "on",
 "status": {"headset_battery_charge": 90, "mic_status": "muted", "...": "..."},
 "channels": {"game": {"present": true, "volume": 100, "muted": false}, "...": {}}}
```

- `power` is `on`, `off` or `unknown`, the same on every headset family.
- `status` holds whatever your headset reports (battery, mic, ANC, base
  station…), under the variable names of its profile.
- The exit code is `1` when `asm-daemon` is not running; the JSON is printed
  anyway, with `"daemon": false`.

Example Waybar module showing the battery, hidden when the headset is off:

```jsonc
"custom/headset": {
    "exec": "asm-cli status --json | jq -c 'if .power == \"on\" then {text: \"🎧 \\(.status.headset_battery_charge)%\", tooltip: .device.name} else {text: \"\"} end'",
    "return-type": "json",
    "interval": 30,
    "on-click": "asm-gui"
}
```

## EQ presets, app routing and repair from the command line

What the tray and the mixer do, without the window — for shortcuts, scripts
and the Steam Deck plugin below:

```bash
asm-cli preset                       # active preset and favorites of each channel
asm-cli preset game "Counter-Strike 2"   # apply a Sonar preset (Sonar mode only)
asm-cli route                        # the apps playing and their channel
asm-cli route Firefox media          # send an app to a channel, saved like a drag in the mixer
asm-cli repair                       # restart the audio effects and WirePlumber (never PipeWire)
asm-cli profile                      # your profiles and the output playing now
asm-cli profile Speakers             # apply a profile
```

`preset` and `route` take `--json`. An app saved with `route` keeps its
channel next time it plays, even if it is not playing now.

## Steam Deck: control from Game Mode (Decky)

In Game Mode there is no tray and no ASM window. The **Decky plugin** puts ASM
in the Quick Access menu (the `…` button): headset state and battery, volume
and mute of each channel, the Sonar preset of each channel from your
favorites, the channel each playing app goes to, and **Repair audio**.

It needs [Decky Loader](https://decky.xyz) and ASM itself installed (from
Desktop Mode). **On SteamOS the ASM installer adds the plugin by itself** when
Decky Loader is already there, and updates it each time you run it again to
update ASM. Installed Decky after ASM? Run the installer once more. Or add it by
hand: Decky → Settings → Developer → *Install plugin from URL*:

```
https://github.com/loteran/Arctis-Sound-Manager/releases/latest/download/arctis-sound-manager-decky.zip
```

The plugin is only a remote control for the installed `asm-cli`: it updates
with each ASM release and never holds audio logic of its own.

It also works on a desktop PC in Steam's Big Picture mode: install Decky
Loader, start Big Picture and press **Ctrl+2** to open the Quick Access menu.

**Steam Deck owners wanted:** the plugin is tested on a desktop, not yet on a
Deck. If you try it, please report in
[#467](https://github.com/loteran/Arctis-Sound-Manager/issues/467), working or not.

---

## Virtual surround 7.1

Virtual 7.1 surround is included automatically with the install — it deploys a PipeWire HeSuVi filter-chain and downloads the HRIR file. **57 HRIR profiles** from [HeSuVi](https://sourceforge.net/projects/hesuvi/) are bundled and selectable from the **Settings** tab with instant apply.

The Game, Media and Aux channels accept 5.1 / 7.1, so a game set to surround sends its real centre and rear channels to Spatial Audio instead of a stereo mix. With **Only for surround sources** ticked, the virtual surround turns itself on only while something plays 5.1 / 7.1. A channel sent to a surround receiver or TV gets its channels untouched; on a stereo device with Spatial Audio off, surround is folded into stereo (centre and surrounds at -3 dB).

```
                  ┌──────────────────────────┐
 7.1 audio source │  Virtual Surround Sink   │
 (game, movie…) ──►  (PipeWire filter-chain) ├──► Headset (stereo)
                  └──────────────────────────┘
```

> Also available as a **standalone repo**: [arctis-virtual-surround](https://github.com/loteran/arctis-virtual-surround) — install virtual surround independently with a single `bash install.sh`.

<details>
<summary>Manual setup (alternative)</summary>

```bash
bash scripts/setup-surround.sh
```

This installs the filter-chain config in `~/.config/pipewire/filter-chain.conf.d/`, downloads the HRIR file, and enables the `filter-chain` systemd user service.

Advanced: replace `~/.local/share/pipewire/hrir_hesuvi/hrir.wav` with any 14-channel HeSuVi-compatible WAV and restart filter-chain manually.
</details>

---

## Themes

ASM ships **6 built-in color themes**: SteelSeries (default), Aurora Glass, Neon Pulse, Slate Premium, Arctic and Matcha SV. Switch themes from the dropdown in **Settings → Interface Theme** — the change applies live to every page, dialog and the tray menu, no restart needed.

### Custom themes

Click **Create theme** in Settings to open the theme editor:

- **15 color pickers** grouped into Backgrounds, Accents, Text and Audio channels
- **Live preview** — the whole app restyles as you pick colors
- Start from scratch or duplicate any existing theme via **Duplicate from**

User themes are saved as `.ini` files in `~/.config/arctis-sound-manager/themes/`.

### Sharing and downloading themes

Themes are shared exactly like EQ presets, from **Settings → Export theme** (or the **Share** button in the theme editor):

- **Copy link** — copies an `arctis-asm://import-theme?data=…` deep link to your clipboard.
- **Save as file** — saves an `.ini` file you can send directly.
- **Publish to community** — opens a browser form pre-filled with your theme; sign in with GitHub and submit.

**Import theme** accepts either form: paste a deep link, load an `.ini` file, or browse the community site.

### Community site — ASM Themes

**[loteran.github.io/asm-presets](https://loteran.github.io/asm-presets/)** — the same site as the EQ presets, under the **Themes** tab: browse, vote for, and import themes shared by the community.

Every theme is shown as a **miniature of ASM's home page** painted in its colors — the sidebar, the four channel cards and their volume sliders — so you can see how a theme actually looks before importing it, not just its palette.

| Action | How |
|---|---|
| Browse themes | Open the site, **Themes** tab — no login required |
| Import a theme into ASM | Click **Import in ASM** on any card |
| Vote for a theme | Click the ♡ button (requires GitHub login) |
| Publish a theme | Use **Publish to community** from ASM, or **Share a Theme** on the site |
| Delete your theme | Click 🗑 on your own theme card (only visible when logged in) |

> Built-in themes cannot be edited or deleted — duplicate one into a custom theme instead.

---

## Translations

[![Crowdin](https://badges.crowdin.net/arctis-sound-manager/localized.svg)](https://crowdin.com/project/arctis-sound-manager)

ASM supports community translations via [Crowdin](https://crowdin.com/project/arctis-sound-manager). No release is needed — the app checks GitHub on every startup and silently downloads any updated `.ini` files.

| Language | Status |
|---|---|
| English | Source (always complete) |
| Français | Bundled |
| Español | Bundled |
| _Your language?_ | [Contribute on Crowdin ↗](https://crowdin.com/project/arctis-sound-manager) |

**How it works:**
- Every day at 06:00 UTC, a GitHub Action pulls approved translations from Crowdin and opens a PR
- On each startup, ASM fetches updated files and saves them to `~/.config/arctis_manager/lang/`
- The language selector in Settings updates immediately — no restart needed
- Languages below **80% coverage** fall back string-by-string to English

To request a new language, open a [GitHub issue](https://github.com/loteran/Arctis-Sound-Manager/issues). See [CONTRIBUTING.md](CONTRIBUTING.md) for full details.

---

## Community stats

<!-- STATS:META:START -->
_Based on **2188** unique users (**90712** anonymous data points) — last updated 2026-12-28_
<!-- STATS:META:END -->

> Anonymous usage data shared voluntarily by opted-in users.
> [View interactive dashboard →](https://loteran.github.io/Arctis-Sound-Manager/stats)

<details>
<summary>Tested distributions</summary>

<!-- STATS:TESTED_DISTROS:START -->
| Distribution | Install method | Users |
|---|---|---|
| CachyOS | 🎯 AUR | 👥 873 |
| Arch Linux | 🎯 AUR | 👥 460 |
| Linux Mint 22.3 | 🎯 PPA | 👥 99 |
| Ubuntu 26.04.1 LTS | 🎯 PPA | 👥 90 |
| Nobara Linux 44 (KDE Plasma Desktop Edition) | 🎯 COPR | 👥 71 |
| Fedora Linux 44 (KDE Plasma Desktop Edition) | 🎯 COPR | 👥 68 |
| Fedora Linux 45 (KDE Plasma Desktop Edition) | 🎯 COPR | 👥 60 |
| Nobara | 🎯 COPR | 👥 56 |
| Omarchy | 🎯 AUR | 👥 43 |
| Pop!_OS 24.04 LTS | 🎯 PPA | 👥 41 |
| EndeavourOS | 🎯 AUR | 👥 38 |
| Fedora Linux 44 (Workstation Edition) | 🎯 COPR | 👥 24 |
| Fedora Linux 45 (Workstation Edition) | 🎯 COPR | 👥 20 |
| Ubuntu 26.04 LTS | 🎯 PPA | 👥 17 |
| Garuda Linux | 🎯 AUR | 👥 17 |
| Nobara Linux 44 | 🎯 COPR | 👥 15 |
| Nobara Linux 43 (KDE Plasma Desktop Edition) | 🎯 COPR | 👥 14 |
| Manjaro Linux | 🎯 AUR | 👥 14 |
| Linux Mint 27 | 🎯 PPA | 👥 12 |
| Ubuntu 26.10 | 🎯 PPA | 👥 11 |
| NixOS 26.11 (Zokor) | 📦 Source | 👥 10 |
| Debian GNU/Linux 13 (trixie) | 🎯 PPA | 👥 10 |
| Ubuntu 24.04.5 LTS | 🎯 PPA | 👥 9 |
| Bazzite | 📦 Source | 👥 9 |
| Ubuntu 24.04.4 LTS | 🎯 PPA | 👥 8 |
| Zorin OS 18.1 | 🎯 PPA | 👥 7 |
| PikaOS 4 | 📦 Source | 👥 7 |
| NixOS 27.05 (Axolotl) | 📦 Source | 👥 6 |
| NixOS 26.05 (Yarara) | 📦 Source | 👥 6 |
| Fedora Linux 44 (Forty Four) | 🎯 COPR | 👥 6 |
<!-- STATS:TESTED_DISTROS:END -->
</details>

<details>
<summary>Most used headsets & distros</summary>

<!-- STATS:HEADSETS:START -->
| Headset | Installs |
|---|---|
| Arctis Nova Pro Wireless | 714 |
| Arctis Nova 7 (Gen 2) | 352 |
| Arctis Nova 5 Wireless | 211 |
| Arctis Nova Pro Omni | 126 |
| Arctis Nova 7 (Gen 1) | 89 |
| Arctis Nova Pro Wired | 88 |
| Arctis Pro Wireless | 84 |
| Arctis Nova 3 Wireless | 83 |
| Arctis Nova Elite | 75 |
| Arctis 7+ | 69 |
| Arctis 7/Pro Gaming | 51 |
| Arctis GameBuds | 51 |
| Arctis Nova 7P (Gen 2) | 35 |
| Arctis 9 Wireless | 34 |
| Arctis Nova 3 | 21 |
| Arctis Pro GameDAC | 14 |
| Arctis 1/7X/7P Wireless | 11 |
<!-- STATS:HEADSETS:END -->

<!-- STATS:DISTROS:START -->
| Distribution | Installs |
|---|---|
| CachyOS | 873 |
| Arch Linux | 460 |
| Linux Mint 22.3 | 99 |
| Ubuntu 26.04.1 LTS | 90 |
| Nobara Linux 44 (KDE Plasma Desktop Edition) | 71 |
| Fedora Linux 44 (KDE Plasma Desktop Edition) | 68 |
| Fedora Linux 45 (KDE Plasma Desktop Edition) | 60 |
| Nobara | 56 |
| Omarchy | 43 |
| Pop!_OS 24.04 LTS | 41 |
| EndeavourOS | 38 |
| Fedora Linux 44 (Workstation Edition) | 24 |
| Fedora Linux 45 (Workstation Edition) | 20 |
| Ubuntu 26.04 LTS | 17 |
| Garuda Linux | 17 |
<!-- STATS:DISTROS:END -->
</details>

---

## Uninstall

Native packages ship a cleanup hook — `paru -R` / `dnf remove` / `apt remove` removes PipeWire configs and restarts pipewire automatically. Audio profiles in `~/.config/arctis_manager/profiles/` are **preserved** by default.

```bash
paru -R arctis-sound-manager        # Arch / CachyOS / Manjaro
sudo dnf remove arctis-sound-manager  # Fedora
sudo apt remove arctis-sound-manager  # Debian / Ubuntu
```

For source/pipx installs or a full wipe, use the standalone uninstaller:

```bash
bash scripts/uninstall.sh           # interactive, auto-detects install method
# or without cloning:
curl -fsSL https://raw.githubusercontent.com/loteran/Arctis-Sound-Manager/main/scripts/uninstall.sh | bash
```

<details>
<summary>Uninstall flags</summary>

```bash
--pipx          # only the pipx install
--pkg           # only the distro package
--all           # both (for duplicate installs)
--all --purge   # also wipe PipeWire configs, HRIR, systemd units, udev rules
--yes           # non-interactive
```

`--purge` still preserves `~/.config/arctis_manager/profiles/`. A final prompt offers to delete them too for a true clean slate.
</details>

---

## Troubleshooting

### Graph monitor (`pw-dump --monitor`)

The daemon and the media router keep one long-lived `pw-dump --monitor` and read
the PipeWire graph from it (ASM's own graph changes are re-read directly for a
couple of seconds). It is off automatically on PipeWire older than 0.3.52. If
you suspect it, set `ASM_PW_MONITOR=0` in the environment of the services to
get the previous behaviour (one `pw-dump` per read).

### Safe mode (EQ auto-disabled after a crash)

ASM has a safety net for the PipeWire audio **filter-chain**. If that service
crashes in a loop (a known issue with very large HeSuVi 7.1 graphs on some
builds, e.g. SteamOS), instead of leaving you with audio that cuts in and out,
ASM **disables the EQ configs and keeps a stable, flat audio path** — this is
*safe mode*. While it's active, the Sonar EQ and the virtual 7.1 surround are
turned off.

When safe mode is on, a banner appears at the top of the **Sonar** page:

- Click **Re-enable EQ** to clear it: ASM restores the EQ configs and restarts
  the filter-chain. If the graph genuinely still crashes, safe mode re-arms
  automatically, so you can't get stuck in a crash loop.
- You usually won't need the button: ASM **auto-clears safe mode** on its own
  after an ASM or PipeWire version change (the most common way the underlying
  crash gets fixed), then re-tests the audio graph.

The safe-mode state (and the disabled configs) also show up in the in-app bug
report, under *Filter-chain safe mode & config presence*.

---

### The GUI does not open on X11 (Linux Mint, Ubuntu 24.04…)

If `asm-gui` in a terminal ends with *"xcb-cursor0 or libxcb-cursor0 is needed
to load the Qt xcb platform plugin"*, Qt is missing one system library. This
happens when PySide6 was installed with pip (Ubuntu 24.04 / Mint 22 have no
PySide6 package). Install it and start ASM again:

```bash
sudo apt install libxcb-cursor0      # Debian / Ubuntu / Mint
sudo dnf install xcb-util-cursor     # Fedora
sudo pacman -S xcb-util-cursor       # Arch
```

The `.deb` now depends on it, and `asm-gui` names the package instead of
crashing.

---

### An app has no sound / plays on the wrong device

Sometimes an application ends up playing to the wrong output — a TV over HDMI,
an S/PDIF port, or another sound card — instead of your headset, so you hear
nothing. This happens when PipeWire/WirePlumber remembers an old output for that
app.

Open the **system tray** menu → *Bring audio to headset* to fix it in one
click. It finds every app currently playing on a non-Arctis device and moves it
back to your default Arctis sink (a notification reports how many apps were
moved); apps already on a channel are left untouched. It does not change a
channel's own output: if you sent a channel to another device, pick the headset
on that channel's card to bring it back.

It is safe to click at any time — if nothing is misrouted, it does nothing.

---

## Reporting a bug

### In-app reporter (recommended)

Open ASM → **Help page** → **Report a Bug**. The dialog collects a full diagnostic (version, libs, distro, PipeWire state, USB devices, udev rules, last 100 log lines) and either:

- **Submits automatically** via `gh` CLI — uploads as a secret gist and opens a pre-filled issue
- **Opens GitHub** manually — saves the report to `~/.cache/arctis-sound-manager/reports/` for drag-and-drop

### CLI equivalents

```bash
asm-daemon --verify-setup           # preflight checks, exits 0/1 with per-distro install hints
asm-cli diagnose -o /tmp/asm.txt    # full local diagnostic dump
asm-cli tools probe                 # read-only queries to the headset, raw replies saved to ~/asm-probe.json

ARCTIS_LOG_LEVEL=debug systemctl --user restart arctis-manager
journalctl --user -u arctis-manager -f
```

### Behaviour watch (for bug hunting)

For problems that build up slowly (high CPU at rest, memory creeping up, sound sputtering after hours), turn the watch on, use ASM as usual, and look at what it noted. It is **off by default** and costs nothing while off.

```bash
asm-cli watch on        # or Settings → Advanced → Behaviour watch
asm-cli watch status    # what was noted, per process (daemon, router, stream guard)
asm-cli watch live      # follow new findings as they appear (--duration S to stop by itself)
asm-cli watch off
```

Each ASM process looks at itself once a minute and writes only when it finds something new: processes or connections started while nothing was going on (S1), memory / file-handle / thread growth over 30+ minutes (S2), and log floods or restart loops (S3). Findings stay in `~/.local/state/arctis_manager/watch/` on your machine and are never sent anywhere. "Show findings" and `asm-cli watch status` list those of the last 24 hours; older ones stay in the file. Every bug report also carries a short **Behaviour check** section (what ASM spawned or connected to in the last 15 minutes), whether or not the watch is on.

### Tips for a good report

- Describe **expected vs actual behaviour** — "Game channel silent after switching to Sonar EQ" beats "audio broken"
- Include **steps to reproduce**
- One issue per report

→ [Open a new issue](https://github.com/loteran/Arctis-Sound-Manager/issues/new)

---

## Development

```bash
python src/arctis_sound_manager/scripts/daemon.py          # daemon
python src/arctis_sound_manager/scripts/gui.py --no-enforce-systemd  # GUI
python src/arctis_sound_manager/scripts/video_router.py    # media router
```

---

## Project structure

<details>
<summary><strong>Show project structure</strong></summary>

```
src/arctis_sound_manager/
│
├── scripts/                       # Entry points (installed as CLI commands)
│   ├── daemon.py                  # asm-daemon  — device manager service
│   ├── gui.py                     # asm-gui     — graphical interface
│   ├── video_router.py            # asm-router  — automatic media routing
│   ├── stream_guard.py            # asm-stream-guard — screen-share audio filter
│   ├── cli.py                     # asm-cli     — udev / desktop / diagnose tools
│   └── setup.py                   # asm-setup   — post-install automation
│
├── gui/                           # PySide6 user interface
│   ├── main_app.py                # Main window + sidebar navigation
│   ├── home_page.py               # Audio mixer (Game / Chat / Media / Output cards)
│   ├── sonar_page.py              # Sonar EQ — presets, Spatial Audio, macro sliders
│   ├── equalizer_page.py          # Custom EQ mode toggle + 10-band sliders
│   ├── headset_page.py            # Device info and live status (battery, mic, ANC)
│   ├── device_page.py             # App settings (language, startup, update check)
│   ├── dac_page.py                # GameDAC OLED control (clock, weather, brightness)
│   ├── help_page.py               # Built-in user manual (EN / FR / ES)
│   ├── theme.py                   # Theme engine — built-in + user themes, QSS
│   ├── theme_editor_page.py       # Custom theme editor with live preview
│   ├── eq_curve_widget.py         # Interactive parametric EQ curve (biquad RBJ)
│   ├── sonar_toggle_widget.py     # Sonar ↔ custom EQ toggle + spatial audio switch
│   ├── anc_widget.py              # ANC / Transparent mode control
│   ├── profile_bar.py             # Audio profile quick-switch bar
│   ├── systray_app.py             # System tray icon + single-instance IPC
│   ├── tray_eq_presets.py         # Tray menu EQ preset switcher
│   ├── status_widget.py           # Headset status widget (battery, mic, sidetone)
│   ├── settings_widget.py         # Settings panel (theme, language, paths)
│   ├── preset_import_dialog.py    # Preset import (ASM link / SteelSeries link / file)
│   ├── preset_export_dialog.py    # Preset export (copy link / save file / publish)
│   ├── preset_share.py            # Preset sharing helpers (deep link encode/decode)
│   ├── report_dialog.py           # One-click bug report (gist + GitHub issue)
│   ├── system_deps_dialog.py      # Self-healing deps check dialog
│   ├── install_dialogs.py         # Package install confirmation dialogs
│   ├── udev_dialog.py             # udev rules install / reload dialog
│   ├── first_run_dialog.py        # First-run wizard (udev, services, HRIR)
│   ├── telemetry_dialog.py        # Anonymous telemetry opt-in dialog
│   ├── dbus_wrapper.py            # Synchronous D-Bus client (daemon ↔ GUI bridge)
│   ├── components.py              # Reusable UI components (cards, sliders, buttons)
│   ├── ui_utils.py                # UI helpers (DPI scaling, icon loading)
│   ├── base_app.py                # Shared QApplication base
│   ├── main_app_proto_widget.py   # Prototype widget base for pages
│   └── presets/                   # Bundled Sonar presets (Game / Chat / Mic)
│
├── core.py                        # CoreEngine — USB lifecycle, polling, device init
├── config.py                      # Device YAML parsing + settings definitions
├── constants.py                   # XDG-compliant path constants (config, data, lang)
├── device_state.py                # Shared physical-node names for audio routing
├── dbus_service.py                # D-Bus interfaces (Settings / Status / Config)
├── loopback_manager.py            # Dynamic pw-loopback sinks (Arctis_Game/Chat/Media)
├── sonar_to_pipewire.py           # PipeWire filter-chain (EQ) config generator
├── pw_utils.py                    # Native PipeWire stream management + routing overrides
├── pactl.py                       # PulseAudio / PipeWire sink and stream helpers
├── service_control.py             # Single entry point for systemctl / dinitctl
├── profile_manager.py             # Audio profiles — snapshot, save, load, apply
├── settings.py                    # Persistent settings (JSON, XDG-compliant)
├── preset_sync.py                 # EQ preset sync (cloud ↔ local)
├── eq_types.py                    # EQ band data types (EqBand, BandType…)
├── oled_renderer.py               # OLED image renderer (PIL)
├── oled_protocol.py               # OLED HID framing (per-device interface / report id)
├── oled_manager.py                # OLED scroll / animation loop + weather clock
├── weather_service.py             # Weather fetch for the OLED (Open-Meteo)
├── hrir_catalog.py                # HRIR profile catalog (57 bundled profiles)
├── bug_reporter.py                # Diagnostic collector for bug reports
├── diagnose.py                    # asm-cli diagnose — full system diagnostic dump
├── system_deps_checker.py         # Startup self-healing dependency checker
├── udev_rules.py                  # udev rule generation (SteelSeries USB rules)
├── udev_checker.py                # udev rule presence / content verifier
├── update_checker.py              # GitHub release update checker
├── lang_updater.py                # Online translation updater (GitHub → ~/.config)
├── telemetry.py                   # Anonymous opt-in usage telemetry
├── autostart.py                   # Autostart management (systemd / XDG / DE-specific)
├── init_system.py                 # Init system detection (systemd vs dinit)
├── systemd.py                     # systemd user unit helpers
├── status_parser_fn.py            # USB HID status frame parser (battery, mic, ANC…)
├── usb_devices_monitor.py         # USB hotplug monitor (pyudev)
├── cli_tools.py                   # Shared CLI utilities
├── log_setup.py                   # Logging configuration (ARCTIS_LOG_LEVEL)
├── i18n.py                        # Translation singleton with EN fallback
├── utils.py                       # Misc helpers
├── lang/                          # Bundled translation files (.ini, one per language)
└── devices/                       # Per-device configuration YAMLs

scripts/
├── install.sh                     # Source installer
├── uninstall.sh                   # Interactive uninstaller (pipx / pkg / all)
├── setup-surround.sh              # Standalone virtual surround setup
├── distrobox/                     # Distrobox scripts (Bazzite, SteamOS, Silverblue)
├── pipewire/                      # PipeWire config templates
└── reverse-engineering/           # USB capture + opcode-decode helpers (new devices)

nix/                               # NixOS module
├── module.nix                     # NixOS module (udev, systemd, filter-chain, LADSPA)
├── package.nix                    # Nix derivation
└── README.md                      # NixOS-specific documentation
```
</details>

---

## 💬 Share your experience

Tried ASM on your headset or distro? Found a bug or have a feature idea?

**[Join GitHub Discussions →](https://github.com/loteran/Arctis-Sound-Manager/discussions)**

Your feedback helps improve compatibility for everyone — especially for headsets not yet confirmed working.

---

## Maintainers

| Area | Maintainer |
|---|---|
| Arctis Sound Manager | [loteran](https://github.com/loteran) |
| **Clips** — capture, library, editor, sharing, and the `asm-clipd` daemon | [**Denkiyaa**](https://github.com/Denkiyaa) |

Clips was designed and written by [Denkiyaa](https://github.com/Denkiyaa) ([#156](https://github.com/loteran/Arctis-Sound-Manager/issues/156), [#159](https://github.com/loteran/Arctis-Sound-Manager/pull/159)), who maintains it: questions, bug reports and pull requests touching the clip capture pipeline, the editor or the opt-in installer go to them. `.github/CODEOWNERS` requests their review automatically.

---

## Contributors

Thanks to everyone who has contributed code, fixes, or community support:

| Contributor | Contribution |
|---|---|
| [Denkiyaa](https://github.com/Denkiyaa) | Designed and built the Clips feature — rolling screen capture with one audio track per Sonar channel, poster-frame library, trim/mix editor and sharing, the opt-in package installer, and the `asm-clipd` daemon ([#159](https://github.com/loteran/Arctis-Sound-Manager/pull/159)); the Channels output-device picker; stopped the Home page rebuilding its application lists twice a second ([#187](https://github.com/loteran/Arctis-Sound-Manager/pull/187)); clips at the game's real frame rate, GPU export and wheel-proof dropdowns ([#323](https://github.com/loteran/Arctis-Sound-Manager/pull/323)); the headset's settings on the Headset page in cards, and a Settings page that no longer scrolls sideways ([#333](https://github.com/loteran/Arctis-Sound-Manager/pull/333)); sidetone left off for headsets nobody configured ([#332](https://github.com/loteran/Arctis-Sound-Manager/pull/332)) |
| [Michsior14](https://github.com/Michsior14) | Fix Arctis 7+ power status recognition ([#67](https://github.com/loteran/Arctis-Sound-Manager/pull/67)) |
| [H0DG3](https://github.com/H0DG3) | Identified the fontconfig cache fix for font rendering on Bazzite/Distrobox |
| [cookiekiller](https://github.com/cookiekiller) | Diagnosed the loopback watchdog orphan-recreation bug ([#84](https://github.com/loteran/Arctis-Sound-Manager/issues/84)); detailed analysis and fix suggestions for per-channel EQ coupling, Discord routing override, and weather log spam ([#85](https://github.com/loteran/Arctis-Sound-Manager/issues/85)) |
| [emoeckel](https://github.com/emoeckel) | Located the missing `sudo` on the SteamOS read-only toggle, which stopped the Distrobox installer half way through while looking as though it had worked, and supplied the fix ([#188](https://github.com/loteran/Arctis-Sound-Manager/issues/188)); SteamOS testing on [#181](https://github.com/loteran/Arctis-Sound-Manager/issues/181) |
| [baccatuesday](https://github.com/baccatuesday) | Reported and tested the SteamOS Game/Media channels having no sound, and found why the headset went undetected after quitting ASM in Distrobox ([#181](https://github.com/loteran/Arctis-Sound-Manager/issues/181)); showed that `pw-link` works from the host but not inside the container, which pinned down the Sonar silence |
| [crusardri](https://github.com/crusardri) | Diagnosed the PipeWire hang on headset power-on and battery swap with the idle release on, down to the cut links and the overlapping redirects ([#445](https://github.com/loteran/Arctis-Sound-Manager/issues/445)) |
| autune | Reported two bugs that hid behind a working-looking UI: applications stranded on the headset itself, outside every channel and absent from the mixer (fixed in v1.2.34), and the microphone EQ node missing entirely on an install that had never opened the Sonar tab (fixed in v1.3.0) |
| [hotdoghotdog5](https://github.com/hotdoghotdog5) | Reverse-engineered the Arctis Nova Pro Omni's real protocol on hardware (a Windows GG capture, SteelSeries' own device specification, and Linux writes confirmed by reading values back off the base station) — sidetone, the volume limiter, ANC and its level, transparency, mic volume and LED, the OLED screen, the auto-off timer, and accurate battery/charging/Bluetooth status all came from this ([#70](https://github.com/loteran/Arctis-Sound-Manager/issues/70), [#147](https://github.com/loteran/Arctis-Sound-Manager/issues/147)) |
| [rhavinx](https://github.com/rhavinx) | USB captures of the Arctis Nova 3P / 3X Wireless that pinned down ChatMix, mic-mute, battery, connection and charging events, leading to the family's own dedicated device profile ([#149](https://github.com/loteran/Arctis-Sound-Manager/issues/149)) |
| [Svenum](https://github.com/Svenum) | Fixed a Nix flake evaluation error and a `LADSPA_PATH` override needed for `filter-chain` (PR [#83](https://github.com/loteran/Arctis-Sound-Manager/pull/83), #79) |
| [jgopel](https://github.com/jgopel) | Kept the Nix package building on newer nixpkgs, whose Python packages switched to structured attributes ([#344](https://github.com/loteran/Arctis-Sound-Manager/pull/344)) |
| [zaxen](https://github.com/zaxen) | Kept the Output channel on its saved device across a temporary fallback, so a monitor waking from sleep gets its audio back ([#356](https://github.com/loteran/Arctis-Sound-Manager/pull/356)) |
| [nobodys-tools](https://github.com/nobodys-tools) | Contributed the missing default HRIR seeding for module-only installs (#79) and the fix for the virtual-microphone hijack bug ([#185](https://github.com/loteran/Arctis-Sound-Manager/issues/185)); found and diagnosed precisely the Home page's endless background refresh ([#182](https://github.com/loteran/Arctis-Sound-Manager/issues/182)) |
| [jsuvanto](https://github.com/jsuvanto) | Diagnosed the USB-permissions boot-time race on Nobara down to its root cause, alongside DefactoCasual (discussion [#140](https://github.com/loteran/Arctis-Sound-Manager/discussions/140)) |
| [DefactoCasual](https://github.com/DefactoCasual) | Diagnosed the USB-permissions boot-time race on Nobara down to its root cause, alongside jsuvanto (discussion [#140](https://github.com/loteran/Arctis-Sound-Manager/discussions/140)) |
| [n6dlh](https://github.com/n6dlh) | Traced the exact missing PySide6 Qt submodules that stopped ASM from starting on Ubuntu 26.04 ([#163](https://github.com/loteran/Arctis-Sound-Manager/issues/163)) |
| [relxek](https://github.com/relxek) | Fixed per-channel output devices not sticking ([#177](https://github.com/loteran/Arctis-Sound-Manager/pull/177)); diagnosed a `pw-dump` JSON-doubling bug causing periodic audio dropouts ([#164](https://github.com/loteran/Arctis-Sound-Manager/pull/164)); fixed silent audio loss from a headset's ALSA card profile being changed by a system sound-settings UI ([#234](https://github.com/loteran/Arctis-Sound-Manager/pull/234)) |
| [kevinpbaker](https://github.com/kevinpbaker) | Traced the Arctis Nova Pro Omni's dead ChatMix knob to a firmware race — the base station abandons its Game/Chat mode switch if the next command lands within a few milliseconds — and fixed it with a settle pause in `device_init` ([#245](https://github.com/loteran/Arctis-Sound-Manager/pull/245)); diagnosed and fixed the wake-from-suspend deadlock that regressed in 1.4.25, from a `py-spy` dump of the hung daemon ([#251](https://github.com/loteran/Arctis-Sound-Manager/pull/251)) |
| [AnimeKittyFang](https://github.com/AnimeKittyFang) | Found that the station volume dial (Nova Pro's DAC master wheel) was read from HID status but never applied to any PipeWire sink, and that the shared `percentage()` scaling helper flipped direction on inverted ranges, cancelling out its own fix — both confirmed against real Nova Pro Wireless hardware ([#255](https://github.com/loteran/Arctis-Sound-Manager/pull/255)) |
| [Kolaigg](https://github.com/Kolaigg) | Fixed the NixOS build, which was missing the script that generates the Plasma widget translations ([#310](https://github.com/loteran/Arctis-Sound-Manager/pull/310)) |
| [rasmus91](https://github.com/rasmus91) | Logs that exposed the SteamOS link-permission errors, including the Game Mode case the repair did not cover ([#181](https://github.com/loteran/Arctis-Sound-Manager/issues/181)); the resume logs that showed ASM losing the dongle until a restart ([#325](https://github.com/loteran/Arctis-Sound-Manager/issues/325)) |
| [TheV-git](https://github.com/TheV-git) | Narrowed the Nova Pro Wired volume-knob failures down to the custom display and ASM's commands ([#321](https://github.com/loteran/Arctis-Sound-Manager/issues/321)) |
| [justfaked](https://github.com/justfaked) | Tracked a desktop session that kept dying on Bazzite down to ASM: the DAC wheel watcher leaked a D-Bus connection on every failed retry until the session bus ran out of file descriptors, and fixed it ([#336](https://github.com/loteran/Arctis-Sound-Manager/pull/336)) |
| [FrDrebin](https://github.com/FrDrebin) | Tested the Nova Pro Omni's settings and screen on hardware, traced its screen glitch to the charging battery, and posted the probe ASM now reads the Omni's base station settings from ([#330](https://github.com/loteran/Arctis-Sound-Manager/issues/330), [#331](https://github.com/loteran/Arctis-Sound-Manager/issues/331)) |
| [DingusMcRinkyDinky](https://github.com/DingusMcRinkyDinky) | Separate left/right output volume ([#403](https://github.com/loteran/Arctis-Sound-Manager/issues/403)); the Headset page's Events card, noise-cancelling card and button grid; per-earbud GameBuds battery; "Follow the system" theme and themed window frame; a window that opens ten times faster; the silent Sonar Media channel fix; the Swedish user manual and translation ([#405](https://github.com/loteran/Arctis-Sound-Manager/pull/405)–[#423](https://github.com/loteran/Arctis-Sound-Manager/pull/423)) |
| [Azykle](https://github.com/Azykle) | Auto Spatial Audio no longer tripped by short surround streams ([#397](https://github.com/loteran/Arctis-Sound-Manager/pull/397)); native Steam games detected again after a one-off /proc read failure ([#424](https://github.com/loteran/Arctis-Sound-Manager/pull/424)) |
| [IgnisAstra](https://github.com/IgnisAstra) | Found why dropdowns closed on their own with no headset connected (the Events tiles shown then hidden every second) and fixed it ([#453](https://github.com/loteran/Arctis-Sound-Manager/pull/453)) |
| [lordrasmus](https://github.com/lordrasmus) | Spare battery and ANC mode on the base station's OLED ([#438](https://github.com/loteran/Arctis-Sound-Manager/pull/438)); channel cards naming the headset ASM actually drives when two are plugged in ([#437](https://github.com/loteran/Arctis-Sound-Manager/pull/437)) |
| [PointyKite](https://github.com/PointyKite) | Tested the Nova Elite's on-device EQ against GG on Windows, and posted the probe that settled the Elite's settings layout and its microphone / Bluetooth EQ frames ([#327](https://github.com/loteran/Arctis-Sound-Manager/issues/327), [#331](https://github.com/loteran/Arctis-Sound-Manager/issues/331)); diagnosed the unquoted Bluetooth target that killed the Game/Chat/Media loopbacks and the routing override it left behind ([#385](https://github.com/loteran/Arctis-Sound-Manager/issues/385), [#386](https://github.com/loteran/Arctis-Sound-Manager/issues/386)) |
| [globeFrEak](https://github.com/globeFrEak) | The Arctis 9 probe that showed ASM never read its status and sent its auto-off delay in seconds ([#331](https://github.com/loteran/Arctis-Sound-Manager/issues/331)) |
| [ziggityzack](https://github.com/ziggityzack) | Reproduced and timed a tray crash on quit while PipeWire stopped answering, and traced it in the code to an uncaught pactl timeout, a "kill" fallback that only sent SIGTERM, and the router re-sending the same move to an idle pinned stream every 5 seconds ([#349](https://github.com/loteran/Arctis-Sound-Manager/issues/349)); found the router saving its own replug adoption as a user override ([#353](https://github.com/loteran/Arctis-Sound-Manager/issues/353)); diagnosed the Nova Elite tray showing 0 % for a headset in standby ([#372](https://github.com/loteran/Arctis-Sound-Manager/issues/372)); recorded GG driving an Arctis Pro GameDAC, which showed its command interface and sidetone offset ([#337](https://github.com/loteran/Arctis-Sound-Manager/issues/337)) |
| [Fabi0699](https://github.com/Fabi0699) | Traced the Nova 5 crackling to ASM's status poll with usbmon and timing statistics, decoded the dongle's power/charging/battery push reports and proposed the fix ([#348](https://github.com/loteran/Arctis-Sound-Manager/issues/348)); an hour of push logs that let the Nova 5 drop the status poll entirely ([#364](https://github.com/loteran/Arctis-Sound-Manager/issues/364)) |
| [Anotherdoomguy](https://github.com/Anotherdoomguy) | Logged the Arctis Pro Wireless base's raw replies and ran the screen probe that confirmed GG's OLED layout, fixing the base screen and the spare-battery reading ([#363](https://github.com/loteran/Arctis-Sound-Manager/issues/363), [#305](https://github.com/loteran/Arctis-Sound-Manager/issues/305)); a SteelSeries GG capture of the Nova Pro Wireless that added the base's battery push ([#337](https://github.com/loteran/Arctis-Sound-Manager/issues/337)) |
| [phifogg](https://github.com/phifogg) | Traced a daemon abort on a Nova Pro Wireless to a USB reset racing the release of the same handle, from an Apport trace, and found the other program holding the headset that triggered it ([#374](https://github.com/loteran/Arctis-Sound-Manager/issues/374)) |
| [Canni22](https://github.com/Canni22) | Reviewed the Steam Deck plugin before any Deck tester: had it log why an action failed, and predicted the parallel start of a stopped distrobox container that left the panel empty after a reboot ([#467](https://github.com/loteran/Arctis-Sound-Manager/issues/467)) |
| [BrBrRoman](https://github.com/BrBrRoman) | Mapped the Arctis Nova 5's firmware, wireless-mode, microphone-source and Bluetooth-EQ replies on real hardware, and fixed the probe's EQ gain decoding for that headset ([#463](https://github.com/loteran/Arctis-Sound-Manager/pull/463), [#464](https://github.com/loteran/Arctis-Sound-Manager/pull/464)), and added the Nova 5 audio source setting, measured with BlueZ and HFP ([#472](https://github.com/loteran/Arctis-Sound-Manager/pull/472)) |
| [gouwschristo](https://github.com/gouwschristo) | Worked out how the Arctis Nova 5 reports its stored EQ curve (the `0x20` audio settings reply, band offset and gain encoding) and posted the real reply ASM now decodes ([#347](https://github.com/loteran/Arctis-Sound-Manager/issues/347)) |
| [Sev501](https://github.com/Sev501) | Arctis GameBuds: probe and SteelSeries GG captures that gave the touch-gesture table and its action codes, and the hardware test that showed which gestures the firmware lets go of ([#337](https://github.com/loteran/Arctis-Sound-Manager/issues/337), [#331](https://github.com/loteran/Arctis-Sound-Manager/issues/331)); the Nova Pro Wireless GG capture that confirmed its mic gain layout |
| [DarNCelsius](https://github.com/DarNCelsius) | Arctis Nova 3 Wireless probes, before and after setting known values, that confirmed where the headset reports its mic volume, sidetone and volume limiter ([#331](https://github.com/loteran/Arctis-Sound-Manager/issues/331)) |
| [AsDinFlames](https://github.com/AsDinFlames) | Found why each channel's chosen output was ignored without Sonar, and proposed the patches the fix is based on ([#483](https://github.com/loteran/Arctis-Sound-Manager/issues/483)) |
| [Denkiyaa](https://github.com/Denkiyaa) | Found that games playing through PipeWire's ALSA plugin name their program on the client only, so the router missed them ([#485](https://github.com/loteran/Arctis-Sound-Manager/pull/485)) |
| [Boosh1](https://github.com/Boosh1) | Found that ASM's output pickers opened and closed a PulseAudio connection every 5 seconds, flooding Discord with client events ([#469](https://github.com/loteran/Arctis-Sound-Manager/issues/469)); found why the Silverblue/Kinoite installer failed (Fedora 41 container the COPR no longer builds for) and proposed the host-matched fix ([#476](https://github.com/loteran/Arctis-Sound-Manager/issues/476)) |
| [GaryBaker54](https://github.com/GaryBaker54) | Traced the hidraw reset loop to fwupd re-binding the HID driver every 20 seconds and designed the in-place reopen of the replaced node ([#383](https://github.com/loteran/Arctis-Sound-Manager/issues/383)) |
| [DonutWrecker](https://github.com/DonutWrecker) | Windows GG capture and USB/HID descriptors of the Arctis 5 (2017), from which its device profile was built ([#331](https://github.com/loteran/Arctis-Sound-Manager/issues/331)) |
| [N0SY1](https://github.com/N0SY1) | Reported the Arctis Pro Wireless sound card vanishing with the `lsusb -t` that showed its audio interface left without a driver ([#365](https://github.com/loteran/Arctis-Sound-Manager/issues/365)) |
| [Azykle](https://github.com/Azykle) | Traced Auto Spatial Audio flipping to virtual surround on a Cloudflare challenge page's short 8-channel audio probe, measured it, and fixed it with a 10 s source dwell (PR [#397](https://github.com/loteran/Arctis-Sound-Manager/pull/397)) |
| [DMLatrofa](https://github.com/DMLatrofa) | Added the device shortcuts: one key or `asm-cli cycle` switches the mic or a channel to the next device, with Hyprland support ([#488](https://github.com/loteran/Arctis-Sound-Manager/pull/488)) |
| [TwinCypher](https://github.com/TwinCypher) | Diagnosed the ~15 s logout/shutdown hang: the tray waiting on a daemon stop that systemd held until the tray itself was gone ([#478](https://github.com/loteran/Arctis-Sound-Manager/issues/478)) |

---

## License

This project is licensed under the [GNU General Public License v3.0](LICENSE).

The majority of the source code is original work — Copyright (C) 2026 loteran.

25 files are partially derived from [Linux Arctis Manager](https://github.com/elegos/Linux-Arctis-Manager/) by Giacomo Furlan (elegos), used under GPL-3.0 — Copyright (C) 2022 Giacomo Furlan (elegos).

The HRIR profiles used by Spatial Audio (`src/arctis_sound_manager/hrir_assets/`) come from [HeSuVi](https://sourceforge.net/projects/hesuvi/) by Matt Gore, used under the MIT License — Copyright 2021 Matt Gore; see [`LICENSE-HeSuVi.txt`](src/arctis_sound_manager/hrir_assets/LICENSE-HeSuVi.txt). Most are recordings of commercial surround virtualizers made by the HeSuVi community; the product names (Dolby, DTS, Windows Sonic, Razer, Sennheiser…) are trademarks of their owners, and ASM is not affiliated with or endorsed by them.
