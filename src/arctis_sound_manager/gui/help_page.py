# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""
Help page — user manual, language follows the app I18n setting.
"""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from arctis_sound_manager.gui.components import DividerLine, SectionTitle
from arctis_sound_manager.gui.report_dialog import ReportBugDialog
from arctis_sound_manager.i18n import I18n
import arctis_sound_manager.gui.theme as _theme
from arctis_sound_manager.gui.theme import (
    ACCENT,
    BG_BUTTON,
    BG_BUTTON_HOVER,
    BG_CARD,
    BG_MAIN,
    BORDER,
    TEXT_PRIMARY,
    TEXT_SECONDARY,
)

# ── Help content (all languages) ──────────────────────────────────────────────

HELP_CONTENT: dict[str, dict] = {
    "en": {
        "title": "Help",
        "subtitle": "Arctis Sound Manager — User Manual",
        "sections": [
            {
                "heading": "Overview",
                "body": (
                    "Arctis Sound Manager is a Linux application for configuring SteelSeries Arctis "
                    "headsets. It communicates with your device via USB HID and exposes settings "
                    "through a graphical interface and a system tray icon.\n\n"
                    "The app runs as a background service (asm-daemon) managed by systemd, and a "
                    "GUI front-end (asm-gui) that connects to it over D-Bus."
                ),
            },
            {
                "heading": "Getting started",
                "body": (
                    "1. Connect your SteelSeries headset or DAC via USB.\n"
                    "2. Launch the app from your application menu or run asm-gui in a terminal.\n"
                    "3. The system tray icon appears automatically. Click it to open the menu.\n"
                    "4. The main window opens immediately on first launch. Closing it does not "
                    "quit the tray — the app keeps running in the background.\n"
                    "5. To open the window again, click the tray icon → Open App, or re-run "
                    "asm-gui from the launcher."
                ),
            },
            {
                "heading": "Home",
                "body": (
                    "The Home page shows the headset status (Online / Offline / Charging, battery "
                    "level for the headset and the base station's spare battery) and the channel "
                    "mixer.\n\n"
                    "── Health strip ──\n"
                    "Right under the status, a row of dots tells you at a glance what is working: PipeWire, Audio effects (the filter-chain), USB (libusb or hidraw) and Headset. Hover a dot for details.\n\n"
                    "If the sound stops answering, a banner \"Sound is not responding\" appears with a \"Repair\" button: it restarts the audio effects service, then WirePlumber if needed — never PipeWire itself. ASM also does this on its own after a few failed checks (see Troubleshooting). A line may also mention settings ASM found inconsistent at startup and cleared (for example a fallback output set to the headset itself).\n\n"
                    "── Profiles bar ──\n"
                    "Click a profile chip to instantly restore all saved settings. "
                    "Use \"＋ Save current settings\" to create a new profile. "
                    "(See the Profiles section below for details.)\n\n"
                    "── Channel cards ──\n"
                    "• Mic — the volume of what your apps record, which microphone feeds it, "
                    "and which apps are recording\n"
                    "• Master — the headset's own output. On a base station or GameDAC, a "
                    "\"DAC wheel\" gauge shows where its volume wheel sits\n"
                    "• Game — games and general audio (Arctis_Game)\n"
                    "• Chat — voice apps: Discord, TeamSpeak… (Arctis_Chat)\n"
                    "• Media — browsers and video players, moved there automatically (Arctis_Media)\n"
                    "• Aux — a spare channel, off unless you turn it on\n"
                    "• Output — an external device: HDMI, speakers, another sound card. 5.1 / 7.1 "
                    "is passed through as is. Turn on \"Passthrough (no EQ)\" on the Output tab and "
                    "every app on this channel reaches the device unchanged — multichannel stays "
                    "multichannel and Dolby / DTS streams go out as bitstream. ASM also switches "
                    "an HDMI card to its widest profile (7.1) so nothing is folded to stereo; "
                    "untick \"Use the most channels the output device offers\" in Settings to keep "
                    "your own profile\n"
                    "• DualSense — only while a DualSense or DualSense Edge is plugged in as a "
                    "sound output. One slider and one mute for its speaker (or its headphone jack "
                    "when something is plugged in), one for its vibrations. Some games play sounds "
                    "straight on the controller, outside the channels: this is where you turn them "
                    "down. ASM leaves those sounds on the controller, and applications cannot be "
                    "dropped there. Your levels come back when the controller is plugged in again\n\n"
                    "Each card shows the name of the device it plays on; click it to pick "
                    "another one. Under the slider, an EQ preset picker lists the favourites "
                    "saved for that channel on the Equalizer page and applies one right away.\n\n"
                    "── Showing and hiding cards ──\n"
                    "The \"Channels ▾\" menu lists every card. Untick the ones you do not use: "
                    "hiding a card only removes it from the page, the channel keeps working. "
                    "Turning Aux on or off there creates or removes the channel itself.\n\n"
                    "── ChatMix bar ──\n"
                    "Balances Chat against the other channels, like the headset's ChatMix dial, "
                    "which it follows in real time. The checkboxes under it choose which of Game, "
                    "Media and Aux take part. The mix fades the quieter side the way SteelSeries "
                    "Sonar does.\n\n"
                    "── Lower the others when Chat speaks ──\n"
                    "Automatic ducking, off by default: tick it under the ChatMix bar. While "
                    "someone speaks on Chat, Game, Media and Aux go down — Light, Medium or "
                    "Strong — and come back smoothly a moment after they stop. It works on top "
                    "of ChatMix, so the bar and the dial keep your own balance. It listens to "
                    "Chat only while an app is playing into it, and runs in the background "
                    "service, so it also works with the window closed or in Steam's Game Mode.\n\n"
                    "── Applications ──\n"
                    "Each card shows the applications playing through it as icons. Hover an icon "
                    "for the app's name. Drag it onto another card to move it, or click it and "
                    "pick a channel. Apps that are on none of the channels are listed under "
                    "\"Other applications\". Your choices are remembered and restored on the next "
                    "launch."
                ),
            },
            {
                "heading": "Bring audio to headset",
                "body": (
                    "If an app suddenly has no sound, it is usually because it is playing to the "
                    "wrong output device — a TV over HDMI, an S/PDIF port, or another sound card — "
                    "instead of your headset. This happens when the system (WirePlumber) remembers "
                    "an old output for that app.\n\n"
                    "The system tray menu → \"Bring audio to headset\" fixes this in one click. It "
                    "finds every application currently playing on a non-Arctis device and moves it "
                    "back to your default Arctis sink; a notification tells you how many apps were "
                    "moved. Applications already on a channel are left untouched.\n\n"
                    "It does not change a channel's own output: if you sent Media to another "
                    "device, that choice is kept. To bring a channel back, pick the headset on "
                    "that channel's card.\n\n"
                    "It is safe to click at any time: if nothing is misrouted, it does nothing."
                ),
            },
            {
                "heading": "Controlling channels from a key",
                "body": (
                    "A channel's volume can be bound to a key — including the unused function "
                    "keys a macropad dial sends.\n\n"
                    "ASM cannot claim a key combination for itself on Wayland: the compositor "
                    "owns that, and the mechanism that hands them out is not available on every "
                    "desktop, nor can it grant a *specific* key. So the action is a command "
                    "instead, and your desktop binds the key — which works the same everywhere.\n\n"
                    "Bind these in your desktop's keyboard settings:\n"
                    "• asm-cli volume game +5 — five points up\n"
                    "• asm-cli volume chat -5 — five points down\n"
                    "• asm-cli volume media 40 — set an exact level\n"
                    "• asm-cli volume game mute — also unmute, or toggle\n"
                    "• asm-cli volume game +5 chat -5 — several channels from one key\n"
                    "• asm-cli volume --list — what each channel is at right now\n"
                    "• asm-cli preset game \"Counter-Strike 2\" — apply a Sonar preset\n"
                    "• asm-cli route Firefox media — send an app to a channel, saved\n"
                    "• asm-cli repair — restart the audio effects and WirePlumber\n\n"
                    "The change goes straight to PipeWire, so a bound key works whether or not "
                    "this window is open, and the new level is remembered exactly as the sliders' "
                    "are.\n\n"
                    "A muted channel shows it on its card: the percentage is struck through and "
                    "the speaker button beside it is lit. Click it to hear the channel again — "
                    "a mute set from the keyboard's mute key or the taskbar's volume icon shows "
                    "there too."
                ),
            },
            {
                "heading": "Switching devices from a key",
                "body": (
                    "A key can also move one channel to the next device of a list: the mic from "
                    "the headset to a desk microphone, or Game to the speakers while Chat stays "
                    "on the headset.\n\n"
                    "Open Settings → General → Device shortcuts, or Device shortcuts in the tray "
                    "menu. For each channel, tick at least two devices and put them in order. "
                    "Each press goes to the next connected one; those that are unplugged are "
                    "skipped and keep their place.\n\n"
                    "You can ask for a key there, and your desktop decides which one it grants. "
                    "Or leave the key blank and bind the command in your desktop's keyboard "
                    "settings:\n"
                    "• asm-cli cycle micro — next microphone\n"
                    "• asm-cli cycle game — also chat, media, aux and output\n\n"
                    "A key requested in ASM works while the tray icon is running. The command "
                    "only needs the ASM daemon. Both need the Equalizer in Sonar mode."
                ),
            },
            {
                "heading": "Steam Deck: Game Mode (Decky plugin)",
                "body": (
                    "In Game Mode there is no tray and no ASM window. With Decky Loader "
                    "installed, the Arctis Sound Manager plugin puts the channel volumes and "
                    "mutes, the Sonar preset of each channel, the channel of each playing app "
                    "and a Repair audio button in the Quick Access menu.\n\n"
                    "Install it from Decky → Settings → Developer → Install plugin from URL:\n"
                    "https://github.com/loteran/Arctis-Sound-Manager/releases/latest/download/"
                    "arctis-sound-manager-decky.zip\n\n"
                    "It drives the asm-cli of this installation, so it always matches the ASM "
                    "version you have."
                ),
            },
            {
                "heading": "Streamer mode",
                "body": (
                    "Streamer mode adds a second, independent mix of Game, Chat, Media, Aux and "
                    "your processed Mic, with its own volume and mute for each channel. It is "
                    "delivered as a virtual stereo source named \"<device> Stream Mix\" that OBS "
                    "or any recorder can capture — like the Stream mode of SteelSeries Sonar in "
                    "GG.\n\n"
                    "── Turning it on ──\n"
                    "On the Channels page, switch on the \"Streamer mode\" toggle next to the Channels menu. "
                    "Each of the Game, Chat, Media, Aux and Mic cards then shows a compact "
                    "\"Stream\" slider (0-100) with a mute button under its fader. Moves are "
                    "applied live, with no dropout. Turning the mode on or off restarts the audio "
                    "chain once, so expect one short dropout, like switching a preset.\n\n"
                    "── Using it in OBS ──\n"
                    "Sources → + → Audio Input Capture → choose \"<device> Stream Mix\". Remove "
                    "any separate desktop-audio and microphone captures, otherwise viewers hear "
                    "everything twice.\n\n"
                    "── What viewers hear ──\n"
                    "The stream mix is taken before your personal volumes and before the "
                    "per-channel EQ and spatial audio, so viewers hear the clean game, not your "
                    "headphone EQ or HRTF. 7.1 game audio is folded to stereo with a proper "
                    "downmix that keeps the centre channel (dialogue). Your headset volumes and "
                    "the ChatMix dial do not affect the stream mix, and it does not affect them."
                ),
            },
            {
                "heading": "Profiles",
                "body": (
                    "Profiles let you save and restore your complete audio configuration in one click.\n\n"
                    "── What a profile contains ──\n"
                    "• EQ mode (Sonar or Custom)\n"
                    "• Active EQ preset for each channel (Game / Chat / Micro)\n"
                    "• Macro slider values (Basses / Voix / Aigus) per channel\n"
                    "• Spatial Audio state (enabled, immersion, distance, speaker levels)\n"
                    "• Channel volumes (Game / Chat / Media)\n"
                    "• Which channel cards are shown on the Home page\n\n"
                    "── Creating a profile ──\n"
                    "1. Configure your audio settings as desired.\n"
                    "2. Click \"＋ Save current settings\" in the Home page profile bar.\n"
                    "3. Give the profile a name and choose what to include.\n"
                    "4. Click Save — the profile chip appears immediately.\n\n"
                    "── Applying a profile ──\n"
                    "Click any profile chip in the Home page bar, or select it from the "
                    "system tray menu. Settings are applied instantly: volumes are set "
                    "immediately, EQ and PipeWire configs are regenerated and filter-chain "
                    "is restarted in the background.\n\n"
                    "── Deleting a profile ──\n"
                    "Right-click a profile chip → Delete.\n\n"
                    "── A profile per output ──\n"
                    "Right-click a chip → \"Use automatically on <output>\" ties the profile to "
                    "the output playing now (the headset, the TV, your speakers…); \"Use on outputs "
                    "with no profile\" makes it the fallback. Turn the feature on in the same "
                    "menu (\"Switch profile when the output changes\", off by default). When the "
                    "output changes and stays changed for three seconds, its profile is applied "
                    "and a notification says so — with the headset turned off and the sound gone "
                    "to the TV, for instance. An automatic switch leaves the channels' output "
                    "devices, the DAC screen and the visible cards alone, and restores the volumes "
                    "unless you untick that in the menu. A profile you pick by hand stays until "
                    "the output changes again, and a running game keeps its own Game preset. It "
                    "runs in the background service, window closed or not. From a terminal: "
                    "asm-cli profile lists them and the active output; asm-cli profile <name> "
                    "applies one.\n\n"
                    "── Typical use ──\n"
                    "Create a \"Gaming\" profile (Sonar EQ, Spatial Audio on, high Game volume) "
                    "and a \"Work\" profile (Custom EQ, Spatial off, balanced volumes). "
                    "Switch between them in one click from the tray or the Home page."
                ),
            },
            {
                "heading": "Equalizer",
                "body": (
                    "The Equalizer page lets you adjust the frequency response of your headset. "
                    "Two modes are available: Custom and Sonar.\n\n"
                    "── Custom mode ──\n"
                    "A 10-band equalizer (31 Hz → 16 kHz). Drag a slider up to boost, down to cut. "
                    "Changes are sent to the device immediately. You can save and load presets.\n\n"
                    "── Sonar mode ──\n"
                    "Switches to the full Sonar EQ system powered by PipeWire filter-chain "
                    "(see the Sonar EQ section below)."
                ),
            },
            {
                "heading": "Sonar EQ",
                "body": (
                    "The Sonar EQ page provides a full SteelSeries Sonar-style parametric EQ "
                    "system with a tab per channel: Game, Chat, Media, Aux (when turned on), "
                    "Output and Micro.\n\n"
                    "── EQ curve ──\n"
                    "Each channel has an interactive parametric EQ with up to 10 bands. "
                    "Click the curve to add a band, drag to adjust frequency and gain, "
                    "scroll to change Q (bandwidth).\n\n"
                    "── Presets ──\n"
                    "353 Game presets, 9 Chat and 14 Mic presets imported from SteelSeries Sonar. "
                    "Use the search bar to filter, and mark up to 9 favorites for quick access. "
                    "A Mic preset also sets the mic processing (ClearCast, noise reduction, "
                    "noise gate, compressor), not just its EQ.\n\n"
                    "── Automatic preset per game ──\n"
                    "When \"Automatic preset per game\" is on, ASM applies the Game preset "
                    "matching a game as soon as it starts — found through Steam, Lutris, Heroic "
                    "or the program's name — like GG's QuickSet. A preset you pick by hand while "
                    "the game runs is remembered for that game, and a notification says so. The tray "
                    "menu → \"Preset for <game>\" lets you go back to \"Automatic\", force a "
                    "preset or choose \"Do not change\". It runs in the background service, "
                    "not in the window, so it also works with no tray — in the Steam Deck's Game "
                    "Mode, for instance. Off by "
                    "default; switching preset restarts the filter-chain, which cuts the sound "
                    "for a moment, as in GG.\n\n"
                    "── Output device ──\n"
                    "Each channel has a device picker next to its EQ: the headset, or another "
                    "output (HDMI, speakers…). It is the same choice as on the Home page card.\n\n"
                    "── Macro sliders ──\n"
                    "Three quick-adjust sliders below the curve: Basses, Voix (Mids) and Aigus "
                    "(Treble), each ±12 dB.\n\n"
                    "── Spatial Audio (Game / Media / Aux) ──\n"
                    "Routes the channel through HeSuVi virtual 7.1 surround. A game set to 5.1 "
                    "or 7.1 sends its real centre and rear channels, which are placed around "
                    "you. Immersion (0–12 dB gain) and Distance (plate reverb) sliders let you "
                    "fine-tune the effect. Each channel keeps its own settings.\n"
                    "As in Sonar, the virtual speakers are drawn around your head: click one to "
                    "raise or lower it (−12 to +6 dB) — the centre for dialogue, the rear "
                    "speakers for footsteps. \"Reset speaker levels\" puts them all back to 0 dB.\n"
                    "The ⋮ menu saves Immersion, Distance and the speaker levels for the active "
                    "preset or for all presets; a preset without its own uses the common ones. "
                    "The on/off switch stays the same for every preset.\n"
                    "Headphones / Speakers: Headphones places the speakers around your head (HRTF). "
                    "Speakers is for stereo speakers: no headphone render, the 7.1 is folded to stereo "
                    "with your speaker levels; Immersion and Distance only apply to Headphones.\n"
                    "\"Only for surround sources (5.1 / 7.1)\" keeps stereo audio — music, video, "
                    "games in their own headphone mode — plain stereo, and turns the virtual "
                    "surround on by itself while something plays 5.1 or 7.1.\n\n"
                    "── Idle CPU and memory ──\n"
                    "To keep the audio engine light, ASM does not load what you are not using. "
                    "Switching Aux off removes its EQ and virtual surround. Spatial Audio set "
                    "to Off on a channel unloads its HeSuVi convolver (the stereo downmix and "
                    "speaker levels stay). A Sonar EQ that changes nothing (every band at 0 dB, "
                    "macros and boost at 0, Smart Volume off) loads a plain pass-through "
                    "instead of idle filters; Smart Volume stays active with a flat EQ.\n"
                    "Switching Spatial Audio between Off and On, or moving a flat EQ away from "
                    "flat, restarts the audio engine once (a gap of a couple of seconds). Auto "
                    "never restarts. The first start after an update may do this once.\n"
                    "ASM's periodic checks (output pickers, game detection, the daemon's "
                    "watchdog) reuse one long-lived PulseAudio connection per process, so "
                    "other audio apps (Discord) no longer see ASM connect and disconnect "
                    "every few seconds. The media router likewise keeps one D-Bus connection "
                    "to the daemon instead of reconnecting every few seconds. The daemon and the "
                    "media router also follow the PipeWire graph through one long-lived "
                    "monitor instead of re-reading it every few seconds, and only ask "
                    "systemd/dinit about the filter-chain when that graph shows a problem.\n\n"
                    "── Volume Boost ──\n"
                    "Adds up to +12 dB gain at the end of the filter chain.\n\n"
                    "── Smart Volume ──\n"
                    "Evens out volume differences between sources, using Sonar's loudness "
                    "targets, with three profiles: Quiet / Balanced / Loud.\n\n"
                    "All changes are applied live via PipeWire filter-chain (biquad nodes)."
                ),
            },
            {
                "heading": "EQ Preset Import / Export",
                "body": (
                    "ASM lets you export and import EQ presets to share them with others or "
                    "back them up.\n\n"
                    "── Exporting a preset ──\n"
                    "In the Sonar EQ page, select a preset and click the export button (↑ or "
                    "\"Export\" in the preset menu). The Export dialog opens with three options:\n"
                    "• Share Link — a compact arctis-asm://import?data=… URL. Copy it and send "
                    "it to anyone running ASM; they can paste it in the Import dialog to load "
                    "your exact EQ settings instantly.\n"
                    "• Copy JSON — copies the raw preset data to clipboard.\n"
                    "• Save to File — saves the preset as a .json file on your computer.\n"
                    "• Share to Community — publishes the preset to the ASM Presets community "
                    "site (GitHub login required). A confirmation popup appears before publishing.\n\n"
                    "── Importing a preset ──\n"
                    "Click the import button (↓ or \"Import\" in the preset menu). "
                    "The Import dialog accepts:\n"
                    "• An arctis-asm:// deep link (paste from a share link)\n"
                    "• A SteelSeries GG deep link (https://www.steelseries.com/deeplink/…)\n"
                    "• A .json file — click \"Browse file\" to pick one from your disk\n"
                    "• Click \"Browse ASM Presets ↗\" to open the community site and import "
                    "presets shared by other users.\n\n"
                    "Imported presets are saved in ~/.config/arctis_manager/sonar_presets/ "
                    "and appear immediately in the preset list."
                ),
            },
            {
                "heading": "ASM Presets Community",
                "body": (
                    "The ASM Presets community site lets you browse, share and vote for EQ "
                    "presets created by other ASM users.\n\n"
                    "Site: https://loteran.github.io/asm-presets/\n\n"
                    "── What you can do ──\n"
                    "• Browse all published presets — filter by game, channel or device\n"
                    "• Vote for presets you like (GitHub login required)\n"
                    "• Publish your own presets from the ASM Export dialog\n"
                    "• Delete your own presets (visible only to the author)\n"
                    "• Copy the share link for any preset\n"
                    "• Import a preset directly by clicking \"Import in ASM\" — it opens "
                    "the deep link in ASM automatically\n\n"
                    "── Publishing ──\n"
                    "Click \"Share to Community\" in the ASM Export dialog. "
                    "If you are not logged in, you will be redirected to GitHub for "
                    "authentication and then returned to the submit page automatically.\n\n"
                    "No moderation — presets are published immediately. The community relies "
                    "on votes to surface the best ones."
                ),
            },
            {
                "heading": "Micro Processing",
                "body": (
                    "The Micro tab in Sonar EQ includes audio processing features for your "
                    "microphone, applied in real time via PipeWire filter-chain.\n\n"
                    "── ClearCast AI Noise Cancellation ──\n"
                    "Uses rnnoise (neural network) to isolate your voice and remove "
                    "background noise in real time. The slider adjusts the VAD (Voice Activity "
                    "Detection) threshold sensitivity.\n"
                    "Requires the noise-suppression-for-voice LADSPA plugin "
                    "(Arch: pacman, Debian/Ubuntu: apt, Fedora/Nobara: COPR — "
                    "see the tooltip on the toggle for install commands).\n\n"
                    "── Noise Reduction ──\n"
                    "• Background — high-pass filter that cuts low-frequency rumble "
                    "(fans, air conditioning). Slider adjusts the cutoff frequency.\n"
                    "• Impact — high-shelf filter that softens transient noises "
                    "(keyboard clicks, impacts). Slider adjusts attenuation intensity.\n\n"
                    "── Noise Gate ──\n"
                    "Cuts audio below a dB threshold — silences the mic when you are not "
                    "speaking. Adjustable threshold from -60 to -10 dB. "
                    "Auto mode lets the system calculate the optimal threshold.\n"
                    "Requires: swh-plugins package.\n\n"
                    "── Compressor ──\n"
                    "Volume stabilizer that evens out loud and quiet passages. "
                    "The slider controls compression intensity (threshold, ratio and makeup gain). "
                    "Useful for keeping a consistent mic level in voice chat.\n"
                    "Requires: swh-plugins package.\n\n"
                    "── DeepFilterNet ──\n"
                    "A second noise-cancellation engine, offered alongside ClearCast. It is "
                    "heavier on the CPU and better on steady background noise; ClearCast "
                    "reacts faster. Only one runs at a time — pick whichever sounds better "
                    "on your voice and your room.\n\n"
                    "── Which microphone ──\n"
                    "By default the chain follows your headset's microphone. You can point "
                    "it at a desk microphone instead, and have ASM switch between the two on "
                    "its own — when the headset is disconnected, when its mic is muted, or "
                    "both.\n\n"
                    "Processing chain order: EQ → Boost → Noise Reduction → Noise Gate → "
                    "ClearCast → Compressor."
                ),
            },
            {
                "heading": "ANC / Transparent mode",
                "body": (
                    "The ANC widget on the Headset page lets you control Active Noise Cancelling "
                    "directly from the GUI.\n\n"
                    "Three modes are available:\n"
                    "• Off — noise cancelling disabled\n"
                    "• Transparent — lets outside sound through (adjustable level 10–100%)\n"
                    "• ANC — full active noise cancelling (Low / Medium / High strength on the Nova Pro Omni)\n\n"
                    "Changes made from the headset buttons are reflected in real time in the GUI, "
                    "and vice-versa."
                ),
            },
            {
                "heading": "Left / right volume",
                "body": (
                    "For hearing that differs between the ears: at the bottom of the General card on the Headset page, "
                    "turn on \"Separate volume for left and right\" and set each side as a percentage of the main volume. "
                    "Off by default; the main volume slider keeps the balance. It applies to what this computer plays "
                    "through the headset, not to Bluetooth audio from another device."
                ),
            },
            {
                "heading": "Events",
                "body": (
                    "The Events card on the Settings page gathers what happens automatically: when the headset "
                    "connects or disconnects, when its mic is muted, when it hasn't been used for a while, when "
                    "you take it off, and when you log in.\n\n"
                    "Each event is a tile. The dot is filled when something happens, and the tile says what in a "
                    "few words (\"Sound → Media\", \"Turns off\"…), or \"Nothing happens\". Click a tile to "
                    "open it under the grid: what counts as the event, every outcome in full, and the settings "
                    "that change it — moving the sound and to where, switching the microphone, the sleep timer, "
                    "wear detection, starting ASM and downloading new Sonar presets at login. Click it again to "
                    "close it. Events your headset can't report (mute, wear detection) are not shown. "
                    "With \"move the sound\" on for a disconnect, the sound always goes to a real output: if the "
                    "chosen device can't be found (a TV whose HDMI output is named \"HDMI 0\" while the TV is off "
                    "and after the TV once it is on), ASM uses the output it last matched for that device, then the "
                    "Output channel's device, then the best other output — never a previous default. The choice is "
                    "kept, and the health strip says it matches nothing. The same applies when ASM starts, or "
                    "PipeWire restarts, with the headset already off. "
                    "The \"not used\" tile also has an experimental option, \"Let the headset sleep when nothing plays\": after the number of minutes you choose without any sound, ASM releases the audio so the headset's own automatic power-off can engage. Off by default."
                ),
            },
            {
                "heading": "Headset / DAC Infos",
                "body": (
                    "This page displays technical information about the connected device:\n\n"
                    "• Device name and model\n"
                    "• USB Vendor ID and Product ID\n"
                    "• Battery level and charging status\n"
                    "• ANC / Transparent mode state and controls\n"
                    "• The headset's own settings, one card per group, depending on\n"
                    "  the model: sidetone, mic volume, volume limiter, sleep timer,\n"
                    "  LED brightness, wireless transmitter power… Each one is applied\n"
                    "  to the headset as soon as you change it.\n"
                    "• Nova Elite and Nova Pro Omni: the base station's microphone and\n"
                    "  Bluetooth EQ presets. At start (Nova Pro Wireless too), ASM takes\n"
                    "  the settings the base reports, so a change made on the base or\n"
                    "  in GG is kept.\n"
                    "• Arctis Pro GameDAC: DAC gain, line out and its stream mix,\n"
                    "  screen brightness (in testing).\n"
                    "• Nova Pro Wired: line out and its stream mix, screen dimming\n"
                    "  (in testing).\n"
                    "• Arctis 7 and Arctis 1 Wireless families: microphone volume\n"
                    "  (in testing).\n"
                    "• Headset access (Settings): hidraw, the default, lets the kernel\n"
                    "  keep the headset's interfaces; libusb is ASM's former way. ASM\n"
                    "  falls back to libusb on its own if hidraw cannot open. udev rules\n"
                    "  written before 1.7.0 have no hidraw line: the setup dialog now\n"
                    "  offers to rewrite them.\n"
                    "• Arctis 1 Xbox, Arctis 7 (2018/2019) and Arctis 9 on Linux 7.3+:\n"
                    "  the kernel driver hid-steelseries-arctis already asks for the\n"
                    "  battery every 3 seconds. With hidraw, ASM reads those replies\n"
                    "  instead of asking again (half the USB traffic), and asks itself\n"
                    "  if none arrives for 10 seconds. If that driver is blacklisted,\n"
                    "  hidraw cannot open and ASM uses libusb.\n"
                    "• Arctis Nova 5: status read from the dongle's own reports, polled\n"
                    "  every 5 minutes instead of every 2 seconds (no more crackles).\n"
                    "• Arctis Nova 5X: the ChatMix dial balances Game and Chat (the\n"
                    "  plain Nova 5 has no dial).\n"
                    "• Arctis Nova 5: audio source, 2.4 GHz dongle or Bluetooth, and\n"
                    "  the one the QuickSwitch button picked (in testing).\n"
                    "• Arctis GameBuds: audio source, 2.4 GHz dongle or Bluetooth\n"
                    "  (in testing).\n"
                    "• Arctis GameBuds: the touch gestures can be remapped (Headset\n"
                    "  page, Buttons card): 1 and 2 taps on each earbud, the same\n"
                    "  4 gestures as SteelSeries GG.\n"
                    "• Arctis Pro Wireless: volume limiter, muted-mic LED, screensaver\n"
                    "  and its delay, Bluetooth options (in testing).\n"
                    "• Arctis GameBuds: while the charging case is plugged into this\n"
                    "  computer over USB, its battery, charging state, lid and which\n"
                    "  earbuds are seated in it\n\n"
                    "This information is useful for troubleshooting or reporting issues."
                ),
            },
            {
                "heading": "DAC — OLED Display",
                "body": (
                    "The DAC page is available on devices with an OLED screen: Arctis Nova Pro "
                    "Wireless / X, Nova Elite, Nova Pro Omni, Arctis Pro GameDAC and the Arctis "
                    "Pro Wireless base station. It only appears in the sidebar when the device "
                    "is detected.\n\n"
                    "── Custom Display ──\n"
                    "The toggle at the top switches between the original DAC display and the "
                    "custom mode. When custom mode is active, all elements below become "
                    "configurable.\n\n"
                    "── DAC Settings ──\n"
                    "• Brightness — controls the OLED screen brightness\n"
                    "• Screen timeout — turns off the screen after inactivity\n"
                    "• Scroll speed — controls how fast text scrolls on the display\n\n"
                    "── Display Elements ──\n"
                    "Choose which information is shown on the OLED screen and in what order:\n"
                    "• Time — always shown; adjust font size (7–30 pt)\n"
                    "• Battery — always shown; adjust font size\n"
                    "• Profile — shows the active audio profile name\n"
                    "• EQ Preset — shows the EQ preset of the channel you are listening to "
                    "(\"Media: Bass Boost\"). It follows the channel actually playing; a "
                    "Discord call does not take it over from a running game\n"
                    "• Now playing — \"Artist - Title\" of the music or video player, scrolling\n"
                    "• Spare battery — the battery charging in the base station's slot "
                    "(Nova Pro Wireless, Nova Pro Omni, Nova Elite). \"--\" means the slot is "
                    "empty or the battery is flat: the base reports both the same way\n"
                    "• ANC mode — On / Off / Transparency, hidden while the headset is off\n"
                    "• Weather — shows the current temperature. With the city hidden, the "
                    "spare battery and ANC mode move beside it when they fit\n\n"
                    "The elements can be reordered using the ▲/▼ buttons. "
                    "Each element has a checkbox to enable/disable it and a font size control.\n\n"
                    "── Screen off while you are away ──\n"
                    "With \"Turn screen off while the session is locked or idle\" ticked, the "
                    "screen goes dark while you are away, and lights back "
                    "up when you return or turn the volume or ChatMix wheel. This protects the "
                    "OLED panel from burn-in.\n\n"
                    "── Weather ──\n"
                    "Enter a city name and click Search to link your location. "
                    "Choose °C or °F. The temperature is fetched automatically and displayed "
                    "on the OLED screen."
                ),
            },
            {
                "heading": "Clips",
                "body": (
                    "Clips keeps the last thirty seconds of your screen in memory and writes them "
                    "to a file when you ask for them — nothing is recorded to disk until you press "
                    "Save, so the moment worth keeping is already captured by the time you decide "
                    "it was.\n\n"
                    "Clips ships switched off. Turn it on from the Clips page; the packages it "
                    "needs are installed from that same switch.\n\n"
                    "── Saving a clip ──\n"
                    "• Start arms the rolling buffer. Save writes what it holds.\n"
                    "• A global shortcut saves without switching windows. Your desktop owns that "
                    "binding, so the combination shown is the one it actually gave out — change it "
                    "with the Change… button, which opens your system's own shortcut settings.\n"
                    "• Capture automatically while a game is running arms the buffer when a game "
                    "starts playing audio and releases it when the game is gone. A buffer that has "
                    "to be armed by hand is armed after the moment worth keeping.\n\n"
                    "── What is in the file ──\n"
                    "Each Sonar channel is written as its own audio track: game, chat, media and "
                    "the microphone stay separate, so a clip can be re-mixed afterwards instead of "
                    "being stuck with what you happened to be hearing.\n\n"
                    "── The editor ──\n"
                    "Double-click a clip to open it. The preview is a mixer: every track plays at "
                    "once with its own level and mute, and what you set is what gets exported. "
                    "Drag on the timeline to scrub, drag the lit block to move the selection, its "
                    "edges to resize it. Trim and levels are saved per clip, so closing the editor "
                    "no longer throws that work away.\n\n"
                    "── Where clips are saved ──\n"
                    "In your video folder, under \"ASM Clips\". Change it from the gear on the "
                    "Clips page — Folder: Change…. Clips already recorded stay where they are; "
                    "only new ones follow the new folder. Default returns to the video folder."
                ),
            },
            {
                "heading": "Stream Guard",
                "body": (
                    "When you share your screen, the sound that goes with it is normally everything "
                    "your machine is playing. Stream Guard keeps the channels you have not allowed "
                    "out of that stream, so a private call or a video in another window does not "
                    "reach your audience.\n\n"
                    "It runs as its own background service and only acts while something is "
                    "actually capturing your screen."
                ),
            },
            {
                "heading": "Settings",
                "body": (
                    "The Settings page holds ASM's own options, in cards. The headset's own "
                    "settings (sidetone, sleep timer, LEDs…) are on the Headset page.\n\n"
                    "Moving the sound when the headset connects or disconnects is set in the "
                    "Events card of the Settings page.\n\n"
                    "── General settings ──\n"
                    "• Launch at startup — enables/disables the system tray autostart via systemd. "
                    "When enabled, the tray icon appears automatically after login.\n"
                    "• Language — switch the interface language (EN / FR / ES).\n"
                    "• Chat/Mix Overlay — turning the ChatMix dial (or the Home page's bar) shows "
                    "the ChatMix bar at the bottom of the screen for a moment, above the taskbar "
                    "and over fullscreen games.\n"
                    "• DAC Wheel Overlay — the same for the volume wheel of a base station or "
                    "GameDAC.\n"
                    "• Download new Sonar presets at startup — ASM fetches the presets SteelSeries "
                    "adds to GG from its own GitHub repository. Off: no request is made, the "
                    "presets you already have stay.\n\n"
                    "── Several headsets ──\n"
                    "When more than one Arctis is plugged in, choose the one ASM drives with "
                    "\"Preferred Arctis Device\" on the Headset page.\n\n"
                    "── Check for updates ──\n"
                    "The \"Check for updates\" button at the bottom of the page forces an immediate "
                    "check against the latest GitHub release, bypassing the normal 24-hour cache. "
                    "If a newer version is available, click the result label to open the update "
                    "dialog: for package manager installs (pacman, dnf, apt) it shows the command "
                    "and can open a terminal automatically; for pipx/pip installs it downloads and "
                    "installs the wheel in-app.\n"
                    "On an Ubuntu series that Ubuntu no longer supports, the PPA stops receiving new "
                    "versions, so \"apt upgrade\" does nothing: the dialog then says so and offers to "
                    "upgrade Ubuntu or to install the .deb from the latest release."
                ),
            },
            {
                "heading": "Using ASM without a SteelSeries headset",
                "body": (
                    "The channels, per-channel volume, the Sonar equaliser, spatial audio, the "
                    "application router and Clips never talk to USB — they work on PipeWire "
                    "devices. Only the conversation with the headset needs an Arctis: battery, "
                    "ANC, sidetone, ChatMix, the OLED screen.\n\n"
                    "So ASM can run on any output. In Settings, turn on \"Use ASM without a "
                    "SteelSeries headset\" and pick the device your headphones are plugged into. "
                    "An input device is optional — leave it empty if you only want playback, and "
                    "no microphone chain is set up.\n\n"
                    "The Headset and DAC pages come up empty in this mode rather than showing "
                    "controls that would do nothing.\n\n"
                    "Nothing changes for a SteelSeries headset: the mode is off by default, it is "
                    "never turned on for you, and a connected Arctis always takes precedence."
                ),
            },
            {
                "heading": "System tray",
                "body": (
                    "The tray icon provides quick access without opening the full window.\n\n"
                    "• Left-click or right-click the icon to open the context menu.\n"
                    "• The menu shows the current headset status (battery, connection state).\n"
                    "• Hovering the icon shows the battery and the ChatMix balance "
                    "(e.g. ChatMix: Game 100% · Chat 60%), without opening anything.\n"
                    "• Open App — brings the main window to the foreground.\n"
                    "• Profiles and EQ presets — apply one without opening the window.\n"
                    "• Output Routing — the output device of each channel.\n"
                    "• Preset for <game> — while a game runs, with Automatic preset per game on.\n"
                    "• Bring audio to headset — see the section above.\n"
                    "• Exit — fully quits the application (tray and daemon).\n\n"
                    "── Plasma widget and status bars ──\n"
                    "On KDE Plasma 6, a widget shows the headset's power state and battery, the "
                    "spare battery, noise cancelling, the microphone and the ChatMix balance, "
                    "and opens ASM.\n"
                    "Elsewhere, asm-cli status --json gives the same information to Waybar, "
                    "Polybar or any script.\n\n"
                    "If you close the main window, the tray stays active. The app only stops "
                    "when you choose Exit from the tray menu."
                ),
            },
            {
                "heading": "Surround sound",
                "body": (
                    "Arctis Sound Manager supports virtual 7.1 surround sound through PipeWire "
                    "and HeSuVi-compatible HRTF convolution filters.\n\n"
                    "── How it works ──\n"
                    "A virtual 7.1 sink is created in PipeWire. Audio routed to it is processed "
                    "by HRTF convolution (HeSuVi) and folded down to stereo for your headset.\n\n"
                    "── Setup ──\n"
                    "Surround is configured automatically during the initial setup (asm-setup). "
                    "A 'Virtual Surround Sink' will appear in your audio settings once setup "
                    "is complete.\n\n"
                    "── Spatial Audio (Sonar) ──\n"
                    "When using Sonar EQ mode, the Game, Media and Aux channels can route through "
                    "HeSuVi via the Spatial Audio toggle. These channels accept 5.1 / 7.1, so a "
                    "game set to surround sends its real centre and rear channels. Immersion and "
                    "Distance controls are included — no manual setup needed.\n\n"
                    "── Speakers and receivers ──\n"
                    "A channel sent to a 5.1 / 7.1 receiver or TV gets its channels as they are, "
                    "with no headphone rendering. With Spatial Audio off on a stereo device, "
                    "surround is folded into stereo (centre and surrounds at -3 dB) so a 7.1 "
                    "game's dialogue is not lost.\n\n"
                    "── HRIR Profile ──\n"
                    "The HRIR Profile drop-down is located in the Settings page. "
                    "It lets you choose from 57 built-in profiles grouped by brand: "
                    "Dolby Atmos, CMSS-3D, SBX Pro Studio, Sennheiser GSX, DTS Headphone:X, "
                    "Windows Sonic, Razer Surround, Out Of Your Head, Waves NX, Flux HEar, "
                    "OpenAL / DirectSound3D, Nahimic, Spatial Sound Card, and more.\n"
                    "Selecting a profile copies the WAV and restarts filter-chain automatically — "
                    "no manual steps needed. Your choice is saved across sessions.\n\n"
                    "Advanced: you can still manually replace "
                    "~/.local/share/pipewire/hrir_hesuvi/hrir.wav with any 14-channel "
                    "HeSuVi-compatible WAV, then restart filter-chain."
                ),
            },
            {
                "heading": "Autostart at login",
                "body": (
                    "To start Arctis Sound Manager automatically when you log in, use the "
                    "\"Launch at startup\" toggle in the Settings page.\n\n"
                    "When enabled, the system tray icon (asm-gui --systray) will start "
                    "automatically at login via systemd (arctis-gui.service). The daemon "
                    "(arctis-manager.service) is always started regardless of this toggle.\n\n"
                    "To disable autostart, switch the toggle off."
                ),
            },
            {
                "heading": "Troubleshooting",
                "body": (
                    "Device not detected:\n"
                    "• Make sure udev rules are installed: run asm-cli udev write-rules --reload\n"
                    "• Reconnect the USB cable.\n"
                    "• Check that the daemon is running:\n"
                    "  systemd: systemctl --user status arctis-manager.service\n"
                    "  dinit:   dinitctl status arctis-manager\n\n"
                    "Settings not applied:\n"
                    "• Restart the daemon:\n"
                    "  systemd: systemctl --user restart arctis-manager.service\n"
                    "  dinit:   dinitctl restart arctis-manager\n\n"
                    "GUI does not open:\n"
                    "• Run asm-gui -vvvv in a terminal to see detailed logs.\n"
                    "• \"libxcb-cursor0 is needed to load the Qt xcb platform plugin\":\n"
                    "  sudo apt install libxcb-cursor0 (Fedora/Arch: xcb-util-cursor).\n"
                    "• Check that the daemon is running (see above).\n\n"
                    "System tray not appearing at login:\n"
                    "• Enable \"Launch at startup\" in Settings, or check:\n"
                    "  systemd: systemctl --user status arctis-gui.service\n"
                    "  dinit:   check ~/.config/autostart/arctis-gui-autostart.desktop\n\n"
                    "No sound / flat audio and a \"Safe mode is on\" banner on the Sonar page:\n"
                    "• Safe mode is a safety net: if the PipeWire audio filter-chain crashes\n"
                    "  in a loop, ASM disables the EQ so you keep stable (flat) audio instead\n"
                    "  of constant cuts. The 7.1 surround and Sonar EQ are turned off while it\n"
                    "  is active.\n"
                    "• Once the cause is gone (usually an ASM or PipeWire update), click\n"
                    "  \"Re-enable EQ\" on the banner: ASM restores the EQ configs and restarts\n"
                    "  the filter-chain. If it still crashes, safe mode re-arms automatically.\n"
                    "• ASM also clears safe mode on its own after an ASM/PipeWire version\n"
                    "  change, so most users never need the button.\n\n"
                    "Sound stops / \"Sound is not responding\" on the Home page:\n"
                    "• When PipeWire stops answering, ASM restarts the audio effects service (filter-chain) after a\n"
                    "  few failed checks, then WirePlumber if needed — never PipeWire itself. It acts at most twice an\n"
                    "  hour, with a 10-minute pause between attempts. Turn this off with auto_repair_audio in the\n"
                    "  settings file (on by default).\n"
                    "• To do it yourself, click \"Repair\" on the Home page banner, or restart filter-chain / WirePlumber:\n"
                    "  systemctl --user restart filter-chain.service wireplumber.service\n"
                    "• Connecting, disconnecting, battery swaps and output changes are handled one at a time, so they\n"
                    "  can no longer hang the sound server.\n"
                    "• At startup ASM clears inconsistent settings (e.g. a fallback output set to the headset itself);\n"
                    "  it notes them on the Home page, in the log and in bug reports.\n\n"
                    "Behaviour watch (Settings → Advanced, off by default):\n"
                    "• Each ASM process checks its own background activity once a minute: anything started or\n"
                    "  connected while nothing was going on, memory / file-handle / thread growth, repeated log lines.\n"
                    "  Findings stay in a local file (~/.local/state/arctis_manager/watch/); nothing is sent.\n"
                    "• \"Show findings\" lists those of the last 24 hours; from a terminal: asm-cli watch on | off | status | live.\n"
                    "• Bug reports always carry a short \"Behaviour check\" section, even with the watch off.\n\n"
                    "Report a problem now (tray → Maintenance):\n"
                    "• Use it WHILE the problem is happening: it captures what is playing right now and the recent\n"
                    "  routing log, so the report shows the actual state.\n\n"
                    "Help map your headset (tray → Maintenance → \"Help map your headset…\"):\n"
                    "• A guided probe for headsets ASM does not fully know yet. Turn the headset on, close any other\n"
                    "  program holding it (HeadsetControl, OpenRGB…), run the probe, then copy the result into GitHub\n"
                    "  issue #331."
                ),
            },
        ],
    },
    "fr": {
        "title": "Aide",
        "subtitle": "Arctis Sound Manager — Manuel d'utilisation",
        "sections": [
            {
                "heading": "Présentation",
                "body": (
                    "Arctis Sound Manager est une application Linux permettant de configurer les casques "
                    "SteelSeries Arctis. Elle communique avec l'appareil via USB HID et expose les "
                    "réglages dans une interface graphique et une icône dans la barre système.\n\n"
                    "L'application fonctionne comme un service en arrière-plan (asm-daemon) géré "
                    "par systemd, et une interface graphique (asm-gui) qui s'y connecte via D-Bus."
                ),
            },
            {
                "heading": "Démarrage rapide",
                "body": (
                    "1. Branchez votre casque ou DAC SteelSeries en USB.\n"
                    "2. Lancez l'application depuis le menu ou exécutez asm-gui dans un terminal.\n"
                    "3. L'icône de la barre système apparaît automatiquement. Cliquez dessus pour "
                    "ouvrir le menu.\n"
                    "4. La fenêtre principale s'ouvre au premier lancement. La fermer ne quitte "
                    "pas l'application — elle reste active en arrière-plan.\n"
                    "5. Pour rouvrir la fenêtre, cliquez sur l'icône de tray → Ouvrir, ou "
                    "relancez asm-gui depuis le lanceur."
                ),
            },
            {
                "heading": "Accueil",
                "body": (
                    "La page Accueil affiche le statut du casque (En ligne / Hors ligne / En "
                    "charge, niveau de batterie du casque et de la batterie de rechange de la "
                    "base) ainsi que le mixeur des canaux.\n\n"
                    "── Bandeau de santé ──\n"
                    "Juste sous le statut, une rangée de points indique d'un coup d'œil ce qui fonctionne : PipeWire, Effets audio (la filter-chain), USB (libusb ou hidraw) et Casque. Survolez un point pour le détail.\n\n"
                    "Si le son ne répond plus, une bannière « Le son ne répond pas » apparaît avec un bouton « Réparer » : il redémarre le service d'effets audio, puis WirePlumber si nécessaire — jamais PipeWire lui-même. ASM le fait aussi tout seul après quelques vérifications échouées (voir Dépannage). Une ligne peut aussi signaler des réglages jugés incohérents au démarrage et effacés (par exemple une sortie de repli réglée sur le casque lui-même).\n\n"
                    "── Barre de profils ──\n"
                    "Cliquez sur un chip de profil pour restaurer instantanément tous vos réglages. "
                    "Utilisez \"＋ Save current settings\" pour créer un nouveau profil. "
                    "(Voir la section Profils ci-dessous pour les détails.)\n\n"
                    "── Cartes des canaux ──\n"
                    "• Mic — le volume de ce que vos applications enregistrent, le micro qui "
                    "l'alimente, et les applications qui enregistrent\n"
                    "• Master — la sortie du casque lui-même. Sur une base ou un GameDAC, une "
                    "jauge « DAC wheel » montre la position de sa molette de volume\n"
                    "• Game — les jeux et l'audio général (Arctis_Game)\n"
                    "• Chat — les applications vocales : Discord, TeamSpeak… (Arctis_Chat)\n"
                    "• Media — navigateurs et lecteurs vidéo, déplacés automatiquement (Arctis_Media)\n"
                    "• Aux — un canal en plus, désactivé sauf si vous l'activez\n"
                    "• Output — un appareil externe : HDMI, enceintes, autre carte son. Le 5.1 / 7.1 "
                    "passe tel quel\n"
                    "• DualSense — seulement quand une DualSense ou une DualSense Edge est branchée "
                    "comme sortie audio. Un curseur et un bouton muet pour son haut-parleur (ou sa "
                    "prise casque si quelque chose y est branché), un autre pour ses vibrations. "
                    "Certains jeux envoient des sons directement sur la manette, en dehors des "
                    "canaux : c'est ici qu'on les baisse. ASM laisse ces sons sur la manette, et on "
                    "ne peut pas y déposer d'application. Vos niveaux reviennent quand la manette "
                    "est rebranchée\n\n"
                    "Chaque carte affiche le nom de l'appareil sur lequel elle joue ; cliquez "
                    "dessus pour en choisir un autre. Sous le curseur, un sélecteur de preset EQ "
                    "liste les favoris enregistrés pour ce canal dans la page Égaliseur et en "
                    "applique un immédiatement.\n\n"
                    "── Afficher et masquer des cartes ──\n"
                    "Le menu « Canaux ▾ » liste toutes les cartes. Décochez celles dont vous ne "
                    "vous servez pas : masquer une carte la retire seulement de la page, le canal "
                    "continue de fonctionner. Activer ou désactiver Aux dans ce menu crée ou "
                    "supprime le canal lui-même.\n\n"
                    "── Barre ChatMix ──\n"
                    "Équilibre Chat face aux autres canaux, comme la molette ChatMix du casque, "
                    "qu'elle suit en temps réel. Les cases en dessous choisissent lesquels de Game, "
                    "Media et Aux y participent. Le côté le plus faible s'atténue comme dans "
                    "SteelSeries Sonar.\n\n"
                    "── Applications ──\n"
                    "Chaque carte affiche sous forme d'icônes les applications qui jouent à "
                    "travers elle. Survolez une icône pour voir le nom de l'application. "
                    "Glissez-la sur une autre carte pour la déplacer, ou cliquez dessus et "
                    "choisissez un canal. Les applications qui ne sont sur aucun canal sont "
                    "listées sous « Other applications ». Vos choix sont mémorisés et restaurés "
                    "au prochain lancement."
                ),
            },
            {
                "heading": "Ramener l'audio vers le casque",
                "body": (
                    "Si une application n'a soudainement plus de son, c'est généralement parce "
                    "qu'elle joue sur le mauvais périphérique de sortie — un téléviseur en HDMI, un "
                    "port S/PDIF ou une autre carte son — au lieu de votre casque. Cela arrive "
                    "quand le système (WirePlumber) a mémorisé une ancienne sortie pour cette "
                    "application.\n\n"
                    "Le menu du systray → « Bring audio to headset » corrige ça en un "
                    "clic. Il repère toutes les applications qui jouent sur un périphérique "
                    "non-Arctis et les redirige vers votre sink Arctis par défaut ; une "
                    "notification indique combien d'applications ont été déplacées. Les "
                    "applications déjà sur un canal ne sont pas touchées.\n\n"
                    "Il ne change pas la sortie d'un canal : si vous avez envoyé Media vers un "
                    "autre appareil, ce choix est conservé. Pour ramener un canal, choisissez le "
                    "casque sur la carte de ce canal.\n\n"
                    "Vous pouvez cliquer à tout moment sans risque : s'il n'y a rien de mal routé, "
                    "il ne se passe rien."
                ),
            },
            {
                "heading": "Piloter les canaux au clavier",
                "body": (
                    "Le volume d'un canal peut être associé à une touche — y compris les touches "
                    "de fonction inutilisées qu'envoie la molette d'un macropad.\n\n"
                    "Sous Wayland, ASM ne peut pas s'attribuer une combinaison de touches : c'est "
                    "le compositeur qui en décide, le mécanisme qui les distribue n'existe pas sur "
                    "tous les bureaux, et il ne permet pas de réclamer une touche *précise*. "
                    "L'action est donc une commande, et c'est votre bureau qui associe la touche — "
                    "ce qui fonctionne partout de la même façon.\n\n"
                    "À associer dans les réglages de clavier de votre bureau :\n"
                    "• asm-cli volume game +5 — cinq points de plus\n"
                    "• asm-cli volume chat -5 — cinq points de moins\n"
                    "• asm-cli volume media 40 — régler une valeur exacte\n"
                    "• asm-cli volume game mute — également unmute, ou toggle\n"
                    "• asm-cli volume game +5 chat -5 — plusieurs canaux d'une seule touche\n"
                    "• asm-cli volume --list — le niveau actuel de chaque canal\n\n"
                    "Le changement va directement à PipeWire : une touche associée fonctionne que "
                    "cette fenêtre soit ouverte ou non, et le nouveau niveau est mémorisé "
                    "exactement comme celui des curseurs."
                ),
            },
            {
                "heading": "Changer de périphérique avec une touche",
                "body": (
                    "Une touche peut aussi envoyer un canal vers le périphérique suivant d'une "
                    "liste : le micro du casque vers un micro de bureau, ou Game vers les "
                    "enceintes pendant que Chat reste sur le casque.\n\n"
                    "Ouvrez Réglages → Général → « Device shortcuts », ou « Device shortcuts » "
                    "dans le menu de l'icône. Pour chaque canal, cochez au moins deux "
                    "périphériques et mettez-les dans l'ordre. Chaque appui passe au suivant qui "
                    "est branché ; ceux qui sont débranchés sont sautés et gardent leur place.\n\n"
                    "Vous pouvez y demander une touche, et c'est votre bureau qui décide laquelle "
                    "il accorde. Vous pouvez aussi laisser la touche vide et associer la commande "
                    "dans les réglages de clavier de votre bureau :\n"
                    "• asm-cli cycle micro — micro suivant\n"
                    "• asm-cli cycle game — également chat, media, aux et output\n\n"
                    "Une touche demandée dans ASM fonctionne tant que l'icône est présente. La "
                    "commande n'a besoin que du service ASM. Les deux demandent l'égaliseur en "
                    "mode Sonar."
                ),
            },
            {
                "heading": "Mode streamer",
                "body": (
                    "Le mode streamer ajoute un second mix indépendant de Game, Chat, Media, Aux "
                    "et de votre micro traité, avec un volume et un muet propres à chaque canal. "
                    "Il est fourni sous la forme d'une source stéréo virtuelle nommée "
                    "\"<appareil> Stream Mix\" que OBS ou n'importe quel enregistreur peut "
                    "capturer — comme le mode Stream de SteelSeries Sonar dans GG.\n\n"
                    "── Activation ──\n"
                    "Sur la page Canaux, activez l'interrupteur \"Mode streamer\" à côté du menu Canaux. "
                    "Les cartes Game, Chat, Media, Aux et Mic affichent alors un petit curseur "
                    "\"Stream\" (0-100) avec un bouton muet sous leur fader. Les changements "
                    "sont appliqués en direct, sans coupure. Activer ou désactiver le mode "
                    "redémarre une fois la chaîne audio : attendez-vous à une courte coupure, "
                    "comme lors d'un changement de preset.\n\n"
                    "── Utilisation dans OBS ──\n"
                    "Sources → + → Capture d'entrée audio → choisissez \"<appareil> Stream "
                    "Mix\". Supprimez les captures séparées de l'audio du bureau et du micro, "
                    "sinon les spectateurs entendent tout en double.\n\n"
                    "── Ce qu'entendent les spectateurs ──\n"
                    "Le mix stream est pris avant vos volumes personnels et avant l'EQ et "
                    "l'audio spatial de chaque canal : les spectateurs entendent le jeu propre, "
                    "pas l'EQ ni le HRTF de votre casque. L'audio de jeu 7.1 est ramené en "
                    "stéréo par un vrai downmix qui conserve le canal central (dialogues). Les "
                    "volumes de votre casque et le cadran ChatMix n'affectent pas le mix stream, "
                    "et inversement."
                ),
            },
            {
                "heading": "Profils",
                "body": (
                    "Les profils permettent de sauvegarder et restaurer toute votre configuration "
                    "audio en un seul clic.\n\n"
                    "── Contenu d'un profil ──\n"
                    "• Mode EQ (Sonar ou Personnalisé)\n"
                    "• Preset EQ actif par canal (Game / Chat / Micro)\n"
                    "• Valeurs des macro sliders (Basses / Voix / Aigus) par canal\n"
                    "• État du Spatial Audio (activé, immersion, distance, niveaux des haut-parleurs)\n"
                    "• Volumes des canaux (Game / Chat / Media)\n"
                    "• Les cartes de canaux affichées sur la page Accueil\n\n"
                    "── Créer un profil ──\n"
                    "1. Configurez vos réglages audio comme souhaité.\n"
                    "2. Cliquez sur \"＋ Save current settings\" dans la barre de profils (page Accueil).\n"
                    "3. Donnez un nom au profil et choisissez ce à inclure.\n"
                    "4. Cliquez Enregistrer — le chip de profil apparaît immédiatement.\n\n"
                    "── Appliquer un profil ──\n"
                    "Cliquez sur un chip dans la barre de profils ou sélectionnez-le depuis le "
                    "menu du tray. Les réglages sont appliqués instantanément : les volumes sont "
                    "mis à jour immédiatement, l'EQ et les configs PipeWire sont régénérés et "
                    "le filter-chain est redémarré en arrière-plan.\n\n"
                    "── Supprimer un profil ──\n"
                    "Clic droit sur un chip → Supprimer.\n\n"
                    "── Exemple d'utilisation ──\n"
                    "Créez un profil \"Gaming\" (Sonar EQ, Spatial Audio activé, volume Game élevé) "
                    "et un profil \"Travail\" (EQ Personnalisé, Spatial off, volumes équilibrés). "
                    "Passez de l'un à l'autre en un clic depuis le tray ou la page Accueil."
                ),
            },
            {
                "heading": "Égaliseur",
                "body": (
                    "La page Égaliseur permet d'ajuster la réponse en fréquence du casque. "
                    "Deux modes sont disponibles : Personnalisé et Sonar.\n\n"
                    "── Mode Personnalisé ──\n"
                    "Égaliseur 10 bandes (31 Hz → 16 kHz). Montez un slider pour amplifier, "
                    "descendez pour atténuer. Sauvegarde et chargement de presets disponibles.\n\n"
                    "── Mode Sonar ──\n"
                    "Bascule vers le système Sonar EQ complet via PipeWire filter-chain "
                    "(voir la section Sonar EQ ci-dessous)."
                ),
            },
            {
                "heading": "Sonar EQ",
                "body": (
                    "La page Sonar EQ offre un système d'égalisation paramétrique complet de type "
                    "SteelSeries Sonar avec un onglet par canal : Game, Chat, Media, Aux (s'il est "
                    "activé), Output et Micro.\n\n"
                    "── Courbe EQ ──\n"
                    "Chaque canal dispose d'un EQ paramétrique interactif avec jusqu'à 10 bandes. "
                    "Cliquez sur la courbe pour ajouter une bande, glissez pour ajuster fréquence "
                    "et gain, scrollez pour modifier le Q (largeur de bande).\n\n"
                    "── Presets ──\n"
                    "353 presets Game, 9 Chat et 14 Micro importés de SteelSeries Sonar. "
                    "Barre de recherche et jusqu'à 9 favoris en accès rapide. Un preset Micro "
                    "règle aussi le traitement du micro (ClearCast, réduction de bruit, noise "
                    "gate, compresseur), pas seulement son EQ.\n\n"
                    "── Preset automatique par jeu ──\n"
                    "Quand « Automatic preset per game » est activé, ASM applique le preset Game "
                    "correspondant à un jeu dès son lancement — reconnu via Steam, Lutris, Heroic "
                    "ou le nom du programme — comme le QuickSet de GG. Un preset choisi à la main "
                    "pendant la partie est retenu pour ce jeu, et une notification le signale. Le "
                    "menu du tray → « Preset for <jeu> » permet de revenir à « Automatic », "
                    "d'imposer un preset ou de choisir « Do not change ». "
                    "Désactivé par défaut ; changer de preset redémarre le filter-chain, ce qui "
                    "coupe le son un instant, comme dans GG.\n\n"
                    "── Périphérique de sortie ──\n"
                    "Chaque canal a un sélecteur d'appareil à côté de son EQ : le casque, ou une "
                    "autre sortie (HDMI, enceintes…). C'est le même choix que sur la carte de la "
                    "page Accueil.\n\n"
                    "── Macro sliders ──\n"
                    "Trois curseurs rapides sous la courbe : Basses, Voix et Aigus, "
                    "chacun ±12 dB.\n\n"
                    "── Spatial Audio (Game / Media / Aux) ──\n"
                    "Route le canal via le surround virtuel 7.1 HeSuVi. Un jeu réglé en 5.1 ou "
                    "7.1 envoie ses vraies voies centrale et arrière, placées autour de vous. "
                    "Les curseurs Immersion (0–12 dB) et Distance (réverbération) permettent "
                    "d'affiner l'effet spatial. Chaque canal garde ses propres réglages.\n"
                    "Comme dans Sonar, les haut-parleurs virtuels sont dessinés autour de votre "
                    "tête : cliquez sur l'un d'eux pour le monter ou le baisser (−12 à +6 dB) — "
                    "le centre pour les dialogues, l'arrière pour les pas. « Reset speaker "
                    "levels » les remet tous à 0 dB.\n"
                    "Le menu ⋮ enregistre Immersion, Distance et les niveaux pour le preset "
                    "actif ou pour tous les presets ; un preset sans réglage propre utilise le "
                    "réglage commun. L'interrupteur reste le même pour tous les presets.\n"
                    "Casque / Enceintes : Casque place les haut-parleurs autour de votre tête (HRTF). "
                    "Enceintes sert aux enceintes stéréo : pas de rendu casque, le 7.1 est replié en "
                    "stéréo avec vos niveaux ; Immersion et Distance ne servent qu'en mode Casque.\n"
                    "« Only for surround sources (5.1 / 7.1) » laisse l'audio stéréo — musique, "
                    "vidéo, jeux dans leur propre mode casque — en stéréo simple, et active le "
                    "surround virtuel tout seul quand quelque chose joue en 5.1 ou 7.1.\n\n"
                    "── CPU et mémoire au repos ──\n"
                    "Pour garder le moteur audio léger, ASM ne charge pas ce que vous "
                    "n'utilisez pas. Désactiver Aux retire son EQ et son surround virtuel. "
                    "Spatial Audio sur Off pour un canal décharge son convolueur HeSuVi (le "
                    "repli stéréo et les niveaux des haut-parleurs restent). Un EQ Sonar qui ne "
                    "change rien (toutes les bandes à 0 dB, macros et boost à 0, Smart Volume "
                    "désactivé) charge un simple passage direct au lieu de filtres inactifs ; "
                    "Smart Volume reste actif avec un EQ plat.\n"
                    "Passer Spatial Audio de Off à On, ou sortir un EQ plat de sa position "
                    "neutre, redémarre le moteur audio une fois (une coupure de quelques "
                    "secondes). Auto ne redémarre jamais. Le premier démarrage après une mise à "
                    "jour peut le faire une fois.\n"
                    "Les vérifications périodiques d'ASM (sélecteurs de sortie, détection des "
                    "jeux, surveillance du daemon) réutilisent une seule connexion PulseAudio "
                    "durable par processus : les autres applis audio (Discord) ne voient plus "
                    "ASM se connecter et se déconnecter toutes les quelques secondes.\n\n"
                    "── Boost de Volume ──\n"
                    "Ajoute jusqu'à +12 dB de gain en fin de chaîne.\n\n"
                    "── Smart Volume ──\n"
                    "Uniformise les différences de volume entre les sources, avec les cibles de "
                    "loudness de Sonar et trois profils : Calme / Équilibré / Fort.\n\n"
                    "Toutes les modifications sont appliquées en direct via PipeWire."
                ),
            },
            {
                "heading": "Import / Export de presets EQ",
                "body": (
                    "ASM vous permet d'exporter et d'importer des presets EQ pour les partager "
                    "ou les sauvegarder.\n\n"
                    "── Exporter un preset ──\n"
                    "Dans la page Sonar EQ, sélectionnez un preset et cliquez sur le bouton "
                    "d'export (↑ ou \"Exporter\" dans le menu du preset). La fenêtre d'export "
                    "propose trois options :\n"
                    "• Lien de partage — une URL compacte arctis-asm://import?data=… à copier "
                    "et envoyer à n'importe qui utilisant ASM ; ils peuvent la coller dans la "
                    "fenêtre d'import pour charger vos réglages EQ instantanément.\n"
                    "• Copier JSON — copie les données brutes du preset dans le presse-papier.\n"
                    "• Enregistrer en fichier — sauvegarde le preset en .json sur votre disque.\n"
                    "• Partager sur la communauté — publie le preset sur le site ASM Presets "
                    "(connexion GitHub requise). Une popup de confirmation apparaît avant la "
                    "publication.\n\n"
                    "── Importer un preset ──\n"
                    "Cliquez sur le bouton d'import (↓ ou \"Importer\"). "
                    "La fenêtre d'import accepte :\n"
                    "• Un lien deep link arctis-asm:// (collez un lien de partage)\n"
                    "• Un lien SteelSeries GG (https://www.steelseries.com/deeplink/…)\n"
                    "• Un fichier .json — cliquez sur \"Rechercher un fichier\" pour en "
                    "sélectionner un depuis votre disque\n"
                    "• Cliquez sur \"Parcourir ASM Presets ↗\" pour ouvrir le site communautaire "
                    "et importer des presets partagés par d'autres utilisateurs.\n\n"
                    "Les presets importés sont enregistrés dans "
                    "~/.config/arctis_manager/sonar_presets/ et apparaissent immédiatement "
                    "dans la liste."
                ),
            },
            {
                "heading": "Communauté ASM Presets",
                "body": (
                    "Le site communautaire ASM Presets vous permet de parcourir, partager et "
                    "voter pour des presets EQ créés par d'autres utilisateurs.\n\n"
                    "Site : https://loteran.github.io/asm-presets/\n\n"
                    "── Ce que vous pouvez faire ──\n"
                    "• Parcourir tous les presets publiés — filtrez par jeu, canal ou appareil\n"
                    "• Voter pour les presets que vous aimez (connexion GitHub requise)\n"
                    "• Publier vos propres presets depuis la fenêtre d'export d'ASM\n"
                    "• Supprimer vos presets (bouton visible uniquement pour l'auteur)\n"
                    "• Copier le lien de partage de n'importe quel preset\n"
                    "• Importer un preset directement en cliquant sur \"Importer dans ASM\" — "
                    "le lien deep link s'ouvre automatiquement dans ASM\n\n"
                    "── Publication ──\n"
                    "Cliquez sur \"Partager sur la communauté\" dans la fenêtre d'export. "
                    "Si vous n'êtes pas connecté, vous serez redirigé vers GitHub pour "
                    "l'authentification, puis ramené automatiquement à la page de soumission.\n\n"
                    "Aucune modération — les presets sont publiés immédiatement. "
                    "La communauté s'appuie sur les votes pour mettre en avant les meilleurs."
                ),
            },
            {
                "heading": "Traitement Micro",
                "body": (
                    "L'onglet Micro dans Sonar EQ inclut des fonctionnalités de traitement "
                    "audio pour votre microphone, appliquées en temps réel via PipeWire.\n\n"
                    "── ClearCast AI Noise Cancellation ──\n"
                    "Utilise rnnoise (réseau neuronal) pour isoler votre voix et supprimer "
                    "le bruit de fond en temps réel. Le curseur ajuste la sensibilité du "
                    "seuil de détection vocale (VAD).\n"
                    "Nécessite le plugin LADSPA noise-suppression-for-voice "
                    "(Arch : pacman, Debian/Ubuntu : apt, Fedora/Nobara : COPR — "
                    "voir le tooltip sur le bouton pour les commandes).\n\n"
                    "── Noise Reduction ──\n"
                    "• Background — filtre passe-haut qui coupe les bruits basse fréquence "
                    "(ventilateurs, climatisation). Le curseur ajuste la fréquence de coupure.\n"
                    "• Impact — filtre high-shelf qui atténue les bruits transitoires "
                    "(clics de clavier, impacts). Le curseur ajuste l'intensité.\n\n"
                    "── Noise Gate ──\n"
                    "Coupe l'audio sous un seuil en dB — rend le micro silencieux quand vous ne "
                    "parlez pas. Seuil réglable de -60 à -10 dB. "
                    "Le mode Auto calcule le seuil optimal.\n"
                    "Nécessite : paquet swh-plugins.\n\n"
                    "── Compresseur ──\n"
                    "Stabilisateur de volume qui uniformise les passages forts et faibles. "
                    "Le curseur contrôle l'intensité de la compression. "
                    "Utile pour garder un niveau micro constant en chat vocal.\n"
                    "Nécessite : paquet swh-plugins.\n\n"
                    "── DeepFilterNet ──\n"
                    "Un second moteur de réduction de bruit, proposé à côté de ClearCast. Il "
                    "coûte plus de CPU et se débrouille mieux sur un bruit de fond constant ; "
                    "ClearCast réagit plus vite. Un seul fonctionne à la fois : choisissez "
                    "celui qui rend le mieux sur votre voix et dans votre pièce.\n\n"
                    "── Quel microphone ──\n"
                    "Par défaut, la chaîne suit le micro de votre casque. Vous pouvez la "
                    "diriger vers un micro de bureau, et laisser ASM basculer tout seul "
                    "entre les deux : quand le casque est déconnecté, quand son micro est "
                    "coupé, ou les deux.\n\n"
                    "Ordre de la chaîne : EQ → Boost → Noise Reduction → Noise Gate → "
                    "ClearCast → Compresseur."
                ),
            },
            {
                "heading": "ANC / Mode Transparent",
                "body": (
                    "Le widget ANC sur la page Casque permet de contrôler la réduction de bruit "
                    "active directement depuis l'interface.\n\n"
                    "Trois modes sont disponibles :\n"
                    "• Off — réduction de bruit désactivée\n"
                    "• Transparent — laisse passer le son extérieur (niveau réglable 10–100%)\n"
                    "• ANC — réduction de bruit active complète (niveau Low / Medium / High sur le Nova Pro Omni)\n\n"
                    "Les changements faits depuis les boutons du casque sont reflétés en temps "
                    "réel dans l'interface, et vice-versa."
                ),
            },
            {
                "heading": "Volume gauche / droite",
                "body": (
                    "Pour une audition différente d'une oreille à l'autre : en bas de la carte Général de la page Casque, "
                    "activez « Volume séparé gauche et droite » et réglez chaque côté en pourcentage du volume principal. "
                    "Désactivé par défaut ; le curseur de volume principal garde l'équilibre. Cela s'applique au son que cet "
                    "ordinateur envoie au casque, pas à l'audio Bluetooth d'un autre appareil."
                ),
            },
            {
                "heading": "Événements",
                "body": (
                    "La carte Événements de la page Paramètres regroupe ce qui se passe tout seul : quand le casque "
                    "se connecte ou se déconnecte, quand son micro est coupé, quand il n'a pas servi depuis un "
                    "moment, quand vous l'enlevez, et quand vous ouvrez votre session.\n\n"
                    "Chaque événement est une tuile. Le point est plein quand quelque chose se passe, et la tuile "
                    "le dit en quelques mots (« Son → Media », « S'éteint »…), ou « Rien ne se passe ». Cliquez sur "
                    "une tuile pour l'ouvrir sous la grille : ce qui déclenche l'événement, chaque effet en entier, "
                    "et les réglages qui le changent — déplacer le son et vers où, changer de micro, la mise en "
                    "veille, la détection du port, le lancement d'ASM et le téléchargement des nouveaux presets "
                    "Sonar à l'ouverture de session. Un second clic la referme. Les événements que votre casque ne "
                    "signale pas (micro coupé, détection du port) ne sont pas affichés. "
                    "La tuile « pas utilisé » propose aussi une option expérimentale, « Laisser le casque s'endormir quand rien ne joue » : après le nombre de minutes choisi sans aucun son, ASM libère l'audio pour que l'extinction automatique du casque puisse se déclencher. Désactivée par défaut."
                ),
            },
            {
                "heading": "Casque / DAC — Infos",
                "body": (
                    "Cette page affiche des informations techniques sur l'appareil connecté :\n\n"
                    "• Nom et modèle de l'appareil\n"
                    "• Identifiant USB (Vendor ID et Product ID)\n"
                    "• Niveau de batterie et état de charge\n"
                    "• Contrôles ANC / Mode Transparent\n"
                    "• Les réglages du casque, une carte par groupe, selon le modèle :\n"
                    "  sidetone, volume micro, limiteur de volume, mise en veille,\n"
                    "  luminosité des LED, puissance du transmetteur… Chacun est appliqué\n"
                    "  au casque dès que vous le modifiez.\n"
                    "• Nova Elite et Nova Pro Omni : les presets EQ micro et Bluetooth\n"
                    "  de la base. Au démarrage (Nova Pro Wireless aussi), ASM reprend\n"
                    "  les réglages que la base indique : un changement fait sur la base\n"
                    "  ou dans GG est conservé.\n"
                    "• Arctis Pro GameDAC : gain du DAC, line out et son mix stream,\n"
                    "  luminosité de l'écran (en test).\n"
                    "• Nova Pro Wired : line out et son mix stream, mise en veille de\n"
                    "  l'écran (en test).\n"
                    "• Familles Arctis 7 et Arctis 1 Wireless : volume du micro\n"
                    "  (en test).\n"
                    "• Accès au casque (Paramètres) : hidraw, par défaut, laisse le noyau\n"
                    "  garder les interfaces du casque ; libusb est l'ancienne méthode.\n"
                    "  ASM revient seul à libusb si hidraw ne s'ouvre pas. Les règles\n"
                    "  udev écrites avant la 1.7.0 n'ont pas de ligne hidraw : la fenêtre\n"
                    "  d'installation propose maintenant de les réécrire.\n"
                    "• Arctis 1 Xbox, Arctis 7 (2018/2019) et Arctis 9 sous Linux 7.3+ :\n"
                    "  le pilote noyau hid-steelseries-arctis demande déjà la batterie\n"
                    "  toutes les 3 secondes. Avec hidraw, ASM lit ses réponses au lieu\n"
                    "  de redemander (deux fois moins de trafic USB), et redemande\n"
                    "  lui-même si rien n'arrive pendant 10 secondes. Si ce pilote est\n"
                    "  bloqué (blacklist), hidraw ne s'ouvre pas et ASM utilise libusb.\n"
                    "• Arctis Nova 5 : état lu dans les rapports envoyés par le dongle,\n"
                    "  interrogé toutes les 5 minutes au lieu de 2 secondes (plus de\n"
                    "  craquements).\n"
                    "• Arctis Nova 5X : la molette ChatMix équilibre Game et Chat (la\n"
                    "  Nova 5 simple n'a pas de molette).\n"
                    "• Arctis Nova 5 : source audio, dongle 2,4 GHz ou Bluetooth, et\n"
                    "  celle choisie par le bouton QuickSwitch (en test).\n"
                    "• Arctis GameBuds : source audio, dongle 2,4 GHz ou Bluetooth\n"
                    "  (en test).\n"
                    "• Arctis GameBuds : les gestes tactiles se réattribuent (page\n"
                    "  Casque, carte Boutons) : 1 et 2 tapes sur chaque écouteur, les\n"
                    "  4 mêmes gestes que SteelSeries GG.\n"
                    "• Arctis Pro Wireless : limiteur de volume, LED du micro coupé,\n"
                    "  économiseur d'écran et son délai, options Bluetooth (en test).\n"
                    "• Arctis GameBuds : quand le boîtier de charge est branché en USB\n"
                    "  à cet ordinateur, sa batterie, son état de charge, le couvercle\n"
                    "  et les écouteurs posés dedans\n\n"
                    "Ces informations sont utiles pour le dépannage ou pour signaler un problème."
                ),
            },
            {
                "heading": "DAC — Écran OLED",
                "body": (
                    "La page DAC est disponible sur les appareils équipés d'un écran OLED : "
                    "Arctis Nova Pro Wireless / X, Nova Elite, Nova Pro Omni, Arctis Pro GameDAC "
                    "et la base de l'Arctis Pro Wireless. Elle n'apparaît dans la barre latérale "
                    "que lorsque l'appareil est détecté.\n\n"
                    "── Affichage personnalisé ──\n"
                    "Le bouton en haut bascule entre l'affichage d'origine du DAC et le mode "
                    "personnalisé. En mode personnalisé, tous les éléments ci-dessous deviennent "
                    "configurables.\n\n"
                    "── Réglages DAC ──\n"
                    "• Luminosité — contrôle la luminosité de l'écran OLED\n"
                    "• Délai d'extinction — éteint l'écran après une période d'inactivité\n"
                    "• Vitesse de défilement — contrôle la vitesse du texte défilant\n\n"
                    "── Éléments affichés ──\n"
                    "Choisissez quelles informations apparaissent sur l'écran OLED et dans quel ordre :\n"
                    "• Heure — toujours affichée ; ajustez la taille de police (7–30 pt)\n"
                    "• Batterie — toujours affichée ; ajustez la taille de police\n"
                    "• Profil — affiche le nom du profil audio actif\n"
                    "• Preset EQ — affiche le preset EQ du canal que vous écoutez "
                    "(« Media: Bass Boost »). Il suit le canal qui joue réellement ; un appel "
                    "Discord ne le prend pas à un jeu en cours\n"
                    "• Lecture en cours — « Artiste - Titre » du lecteur de musique ou de vidéo, "
                    "en défilement\n"
                    "• Météo — affiche la température actuelle\n\n"
                    "Les éléments peuvent être réordonnés avec les boutons ▲/▼. "
                    "Chaque élément dispose d'une case à cocher pour l'activer/désactiver "
                    "et d'un contrôle de taille de police.\n\n"
                    "── Écran éteint en votre absence ──\n"
                    "Avec « Turn screen off while the session is locked or idle » coché, l'écran "
                    "s'éteint quand la session est verrouillée ou inactive, et se rallume à votre "
                    "retour ou quand vous tournez la molette de volume ou de ChatMix. Cela protège "
                    "la dalle OLED du marquage.\n\n"
                    "── Météo ──\n"
                    "Saisissez un nom de ville et cliquez sur Rechercher pour lier votre "
                    "localisation. Choisissez °C ou °F. La température est récupérée "
                    "automatiquement et affichée sur l'écran OLED."
                ),
            },
            {
                "heading": "Clips",
                "body": (
                    "Clips garde les trente dernières secondes de votre écran en mémoire et ne les "
                    "écrit dans un fichier que lorsque vous le demandez — rien n'est enregistré sur "
                    "le disque avant que vous n'appuyiez sur Enregistrer, si bien que le moment qui "
                    "méritait d'être gardé l'est déjà quand vous vous en apercevez.\n\n"
                    "Clips est désactivé par défaut. Activez-le depuis la page Clips ; les paquets "
                    "nécessaires s'installent depuis ce même interrupteur.\n\n"
                    "── Enregistrer un clip ──\n"
                    "• Démarrer arme le tampon glissant. Enregistrer écrit ce qu'il contient.\n"
                    "• Un raccourci global enregistre sans changer de fenêtre. C'est votre bureau "
                    "qui décide de ce raccourci : la combinaison affichée est celle qu'il a "
                    "réellement attribuée. Le bouton Changer… ouvre les réglages de raccourcis de "
                    "votre système.\n"
                    "• Capturer automatiquement pendant qu'un jeu tourne arme le tampon dès qu'un "
                    "jeu émet du son et le relâche quand il disparaît. Un tampon qu'il faut armer "
                    "à la main est armé après le moment qu'on voulait garder.\n\n"
                    "── Ce que contient le fichier ──\n"
                    "Chaque canal Sonar occupe sa propre piste audio : jeu, chat, média et micro "
                    "restent séparés. Un clip peut donc être remixé après coup au lieu de rester "
                    "figé sur ce que vous entendiez à cet instant.\n\n"
                    "── L'éditeur ──\n"
                    "Double-cliquez sur un clip pour l'ouvrir. L'aperçu est une table de mixage : "
                    "toutes les pistes jouent ensemble, chacune avec son niveau et sa coupure, et "
                    "ce que vous réglez est ce qui sera exporté. Faites glisser sur la frise pour "
                    "vous déplacer, le bloc éclairé pour déplacer la sélection, ses bords pour la "
                    "redimensionner. Découpe et niveaux sont enregistrés par clip : fermer "
                    "l'éditeur ne jette plus ce travail.\n\n"
                    "── Où sont enregistrés les clips ──\n"
                    "Dans votre dossier vidéo, sous « ASM Clips ». Changez-le depuis l'engrenage de "
                    "la page Clips — Dossier : Changer…. Les clips déjà enregistrés restent où ils "
                    "sont ; seuls les nouveaux suivent le nouveau dossier. Défaut revient au "
                    "dossier vidéo."
                ),
            },
            {
                "heading": "Stream Guard",
                "body": (
                    "Quand vous partagez votre écran, le son qui l'accompagne est normalement tout "
                    "ce que votre machine joue. Stream Guard tient les canaux que vous n'avez pas "
                    "autorisés à l'écart de ce flux : un appel privé ou une vidéo dans une autre "
                    "fenêtre n'atteint pas votre audience.\n\n"
                    "Il tourne comme son propre service en arrière-plan et n'agit que pendant "
                    "qu'une capture d'écran est réellement en cours."
                ),
            },
            {
                "heading": "Paramètres",
                "body": (
                    "La page Paramètres regroupe les options d'ASM, en cartes. Les réglages du "
                    "casque lui-même (sidetone, mise en veille, LED…) sont sur la page Casque.\n\n"
                    "Le déplacement du son à la connexion et à la déconnexion du casque se règle "
                    "dans la carte Événements de la page Paramètres.\n\n"
                    "── Paramètres généraux ──\n"
                    "• Lancer au démarrage — active/désactive le démarrage automatique du tray "
                    "via systemd. Quand activé, l'icône apparaît automatiquement après connexion.\n"
                    "• Langue — change la langue de l'interface (EN / FR / ES).\n"
                    "• Chat/Mix Overlay — tourner la molette ChatMix (ou la barre de la page "
                    "Accueil) affiche un instant la barre ChatMix en bas de l'écran, au-dessus de "
                    "la barre des tâches et des jeux en plein écran.\n"
                    "• DAC Wheel Overlay — la même chose pour la molette de volume d'une base ou "
                    "d'un GameDAC.\n"
                    "• Télécharger les nouveaux presets Sonar au démarrage — ASM récupère sur son "
                    "dépôt GitHub les presets que SteelSeries ajoute à GG. Désactivé : aucune "
                    "requête n'est faite, les presets déjà présents restent.\n\n"
                    "── Plusieurs casques ──\n"
                    "Quand plusieurs Arctis sont branchés, choisissez celui que pilote ASM avec "
                    "« Preferred Arctis Device » sur la page Casque.\n\n"
                    "── Rechercher une mise à jour ──\n"
                    "Le bouton en bas de page force une vérification immédiate auprès de GitHub, "
                    "en ignorant le cache habituel de 24h. Si une nouvelle version est disponible, "
                    "cliquez sur le label pour ouvrir le dialog de mise à jour : pour les installs "
                    "via gestionnaire de paquets (pacman, dnf, apt) il affiche la commande et peut "
                    "ouvrir un terminal automatiquement ; pour pipx/pip il télécharge et installe "
                    "le wheel directement dans l'application.\n"
                    "Sur une version d'Ubuntu qui n'est plus prise en charge, le PPA ne reçoit plus de "
                    "nouvelles versions et « apt upgrade » ne fait rien : le dialog l'indique alors et "
                    "propose de mettre Ubuntu à niveau ou d'installer le .deb de la dernière version."
                ),
            },
            {
                "heading": "Utiliser ASM sans casque SteelSeries",
                "body": (
                    "Les canaux, le volume par canal, l'égaliseur Sonar, le son spatial, le "
                    "routeur d'applications et Clips ne parlent jamais à l'USB : ils travaillent "
                    "sur des périphériques PipeWire. Seul le dialogue avec le casque exige un "
                    "Arctis : batterie, ANC, retour micro, ChatMix, écran OLED.\n\n"
                    "ASM peut donc fonctionner sur n'importe quelle sortie. Dans les Paramètres, "
                    "activez « Utiliser ASM sans casque SteelSeries » et choisissez le "
                    "périphérique sur lequel votre casque est branché. Le périphérique d'entrée "
                    "est facultatif : laissez-le vide si vous ne voulez que la lecture, aucune "
                    "chaîne micro ne sera alors créée.\n\n"
                    "Dans ce mode, les pages Casque et DAC s'affichent vides plutôt que de "
                    "proposer des réglages sans effet.\n\n"
                    "Rien ne change pour un casque SteelSeries : le mode est désactivé par "
                    "défaut, il ne s'active jamais tout seul, et un Arctis connecté a toujours "
                    "la priorité."
                ),
            },
            {
                "heading": "Barre système (tray)",
                "body": (
                    "L'icône de la barre système permet un accès rapide sans ouvrir la fenêtre.\n\n"
                    "• Clic gauche ou droit sur l'icône pour ouvrir le menu contextuel.\n"
                    "• Le menu affiche le statut actuel du casque (batterie, connexion).\n"
                    "• Ouvrir — amène la fenêtre principale au premier plan.\n"
                    "• Profils et presets EQ — en appliquer un sans ouvrir la fenêtre.\n"
                    "• Output Routing — l'appareil de sortie de chaque canal.\n"
                    "• Preset for <jeu> — pendant une partie, si le preset automatique par jeu "
                    "est activé.\n"
                    "• Bring audio to headset — voir la section plus haut.\n"
                    "• Quitter — ferme complètement l'application.\n\n"
                    "── Widget Plasma et barres d'état ──\n"
                    "Sous KDE Plasma 6, un widget affiche l'état et la batterie du casque, la "
                    "batterie de rechange, la réduction de bruit et le micro, et ouvre ASM.\n"
                    "Ailleurs, asm-cli status --json donne les mêmes informations à Waybar, "
                    "Polybar ou n'importe quel script.\n\n"
                    "Fermer la fenêtre principale laisse le tray actif. L'application ne s'arrête "
                    "que si vous choisissez Quitter depuis le menu du tray."
                ),
            },
            {
                "heading": "Son surround",
                "body": (
                    "Arctis Sound Manager prend en charge le son surround virtuel 7.1 via PipeWire "
                    "et des filtres de convolution HRTF compatibles HeSuVi.\n\n"
                    "── Fonctionnement ──\n"
                    "Un sink 7.1 virtuel est créé dans PipeWire. Le son est traité par convolution "
                    "HRTF (HeSuVi) puis réduit en stéréo pour le casque.\n\n"
                    "── Mise en place ──\n"
                    "Le surround est configuré automatiquement lors de l'installation initiale "
                    "(asm-setup). Un sink 'Virtual Surround Sink' apparaît dans vos paramètres "
                    "audio une fois le setup terminé.\n\n"
                    "── Spatial Audio (Sonar) ──\n"
                    "En mode Sonar EQ, les canaux Game, Media et Aux peuvent passer par HeSuVi "
                    "grâce au toggle Spatial Audio. Ces canaux acceptent le 5.1 / 7.1 : un jeu "
                    "réglé en surround envoie ses vraies voies centrale et arrière. Les contrôles "
                    "Immersion et Distance sont inclus — sans configuration manuelle.\n\n"
                    "── Enceintes et amplis ──\n"
                    "Un canal envoyé vers un ampli ou une TV 5.1 / 7.1 reçoit ses voies telles "
                    "quelles, sans rendu casque. Avec Spatial Audio désactivé sur un appareil "
                    "stéréo, le surround est replié en stéréo (centre et surrounds à -3 dB) pour "
                    "ne pas perdre les dialogues d'un jeu en 7.1.\n\n"
                    "── Profil HRIR ──\n"
                    "Le menu déroulant Profil HRIR se trouve dans la page Paramètres. "
                    "Il permet de choisir parmi 57 profils intégrés, groupés par marque : "
                    "Dolby Atmos, CMSS-3D, SBX Pro Studio, Sennheiser GSX, DTS Headphone:X, "
                    "Windows Sonic, Razer Surround, Out Of Your Head, Waves NX, Flux HEar, "
                    "OpenAL / DirectSound3D, Nahimic, Spatial Sound Card, et autres.\n"
                    "La sélection copie le WAV et redémarre filter-chain automatiquement — "
                    "aucune manipulation manuelle nécessaire. Le choix est sauvegardé.\n\n"
                    "Avancé : vous pouvez toujours remplacer manuellement "
                    "~/.local/share/pipewire/hrir_hesuvi/hrir.wav par tout WAV HeSuVi "
                    "14 canaux, puis redémarrer filter-chain."
                ),
            },
            {
                "heading": "Démarrage automatique",
                "body": (
                    "Pour démarrer Arctis Sound Manager automatiquement à la connexion, "
                    "activez le toggle \"Lancer au démarrage\" dans la page Paramètres.\n\n"
                    "Une fois activé, l'icône du tray (asm-gui --systray) démarre "
                    "automatiquement via systemd (arctis-gui.service). Le daemon "
                    "(arctis-manager.service) démarre toujours indépendamment de ce réglage.\n\n"
                    "Pour désactiver le démarrage automatique, désactivez le toggle."
                ),
            },
            {
                "heading": "Dépannage",
                "body": (
                    "Appareil non détecté :\n"
                    "• Vérifiez que les règles udev sont installées : "
                    "asm-cli udev write-rules --reload\n"
                    "• Rebranchez le câble USB.\n"
                    "• Vérifiez que le daemon fonctionne :\n"
                    "  systemd : systemctl --user status arctis-manager.service\n"
                    "  dinit   : dinitctl status arctis-manager\n\n"
                    "Paramètres non appliqués :\n"
                    "• Redémarrez le daemon :\n"
                    "  systemd : systemctl --user restart arctis-manager.service\n"
                    "  dinit   : dinitctl restart arctis-manager\n\n"
                    "Interface qui ne s'ouvre pas :\n"
                    "• Lancez asm-gui -vvvv dans un terminal pour voir les logs détaillés.\n"
                    "• « libxcb-cursor0 is needed to load the Qt xcb platform plugin » :\n"
                    "  sudo apt install libxcb-cursor0 (Fedora/Arch : xcb-util-cursor).\n"
                    "• Vérifiez que le daemon fonctionne (voir ci-dessus).\n\n"
                    "Tray absent au démarrage :\n"
                    "• Activez \"Lancer au démarrage\" dans Paramètres, ou vérifiez :\n"
                    "  systemd : systemctl --user status arctis-gui.service\n"
                    "  dinit   : vérifiez ~/.config/autostart/arctis-gui-autostart.desktop\n\n"
                    "Pas de son / son plat et une bannière « Mode sans échec actif » sur la page Sonar :\n"
                    "• Le mode sans échec est un filet de sécurité : si la chaîne de filtres\n"
                    "  audio PipeWire crashe en boucle, ASM désactive l'EQ pour garder un son\n"
                    "  stable (plat) au lieu de coupures constantes. Le surround 7.1 et l'EQ\n"
                    "  Sonar sont désactivés tant qu'il est actif.\n"
                    "• Une fois la cause disparue (en général une mise à jour d'ASM ou de\n"
                    "  PipeWire), cliquez sur « Réactiver l'EQ » dans la bannière : ASM restaure\n"
                    "  les configs EQ et redémarre la chaîne de filtres. Si ça crashe encore,\n"
                    "  le mode sans échec se réarme automatiquement.\n"
                    "• ASM désarme aussi le mode sans échec tout seul après un changement de\n"
                    "  version ASM/PipeWire, donc la plupart des utilisateurs n'ont jamais\n"
                    "  besoin du bouton.\n\n"
                    "Le son s'arrête / « Le son ne répond pas » sur la page Accueil :\n"
                    "• Quand PipeWire ne répond plus, ASM redémarre le service d'effets audio (filter-chain) après\n"
                    "  quelques vérifications échouées, puis WirePlumber si besoin — jamais PipeWire lui-même. Il agit\n"
                    "  au plus deux fois par heure, avec 10 minutes de pause entre deux essais. Désactivable avec\n"
                    "  auto_repair_audio dans le fichier de réglages (activé par défaut).\n"
                    "• Pour le faire vous-même, cliquez sur « Réparer » dans la bannière de l'Accueil, ou redémarrez\n"
                    "  filter-chain / WirePlumber :\n"
                    "  systemctl --user restart filter-chain.service wireplumber.service\n"
                    "• Connexion, déconnexion, changement de batterie et de sortie sont traités un par un : ils ne\n"
                    "  peuvent plus bloquer le serveur de son.\n"
                    "• Au démarrage, ASM efface les réglages incohérents (ex. sortie de repli = le casque lui-même) et\n"
                    "  les signale sur l'Accueil, dans le journal et dans les rapports de bug.\n\n"
                    "Surveillance du comportement (Réglages → Avancé, désactivée par défaut) :\n"
                    "• Chaque processus ASM vérifie son activité de fond une fois par minute : ce qui est lancé ou connecté\n"
                    "  alors qu'il ne se passe rien, la croissance de la mémoire / des descripteurs / des threads, les lignes\n"
                    "  de journal répétées. Les constats restent dans un fichier local (~/.local/state/arctis_manager/watch/) ;\n"
                    "  rien n'est envoyé.\n"
                    "• « Show findings » affiche ceux des dernières 24 heures ; en terminal : asm-cli watch on | off | status | live.\n"
                    "• Les rapports de bug contiennent toujours une courte section « Behaviour check », même watch éteinte.\n\n"
                    "Signaler un problème maintenant (tray → Maintenance) :\n"
                    "• À utiliser PENDANT que le problème se produit : il capture ce qui joue à cet instant et le\n"
                    "  journal de routage récent, pour que le rapport montre l'état réel.\n\n"
                    "Aider à cartographier votre casque (tray → Maintenance → « Help map your headset… ») :\n"
                    "• Une sonde guidée pour les casques qu'ASM ne connaît pas encore bien. Allumez le casque, fermez\n"
                    "  tout autre programme qui l'occupe (HeadsetControl, OpenRGB…), lancez la sonde, puis copiez le\n"
                    "  résultat dans l'issue GitHub #331."
                ),
            },
        ],
    },
    "es": {
        "title": "Ayuda",
        "subtitle": "Arctis Sound Manager — Manual de usuario",
        "sections": [
            {
                "heading": "Descripción general",
                "body": (
                    "Arctis Sound Manager es una aplicación de Linux para configurar auriculares "
                    "SteelSeries Arctis. Se comunica con el dispositivo a través de USB HID y "
                    "expone los ajustes en una interfaz gráfica y un icono en la bandeja del "
                    "sistema.\n\n"
                    "La aplicación se ejecuta como un servicio en segundo plano (asm-daemon) "
                    "administrado por systemd, y una interfaz gráfica (asm-gui) que se conecta "
                    "a él a través de D-Bus."
                ),
            },
            {
                "heading": "Inicio rápido",
                "body": (
                    "1. Conecta tus auriculares o DAC SteelSeries por USB.\n"
                    "2. Lanza la aplicación desde el menú o ejecuta asm-gui en una terminal.\n"
                    "3. El icono de bandeja aparece automáticamente. Haz clic para abrir el menú.\n"
                    "4. La ventana principal se abre al primer lanzamiento. Cerrarla no cierra la "
                    "aplicación — continúa ejecutándose en segundo plano.\n"
                    "5. Para volver a abrir la ventana, haz clic en el icono de bandeja → Abrir, "
                    "o vuelve a ejecutar asm-gui desde el lanzador."
                ),
            },
            {
                "heading": "Inicio",
                "body": (
                    "La página de Inicio muestra el estado del auricular (En línea / Sin conexión "
                    "/ Cargando, nivel de batería del auricular y de la batería de repuesto de la "
                    "base) y el mezclador de canales.\n\n"
                    "── Barra de estado ──\n"
                    "Justo bajo el estado, una fila de puntos muestra de un vistazo qué funciona: PipeWire, Efectos de audio (la filter-chain), USB (libusb o hidraw) y Auriculares. Pasa el ratón por un punto para ver el detalle.\n\n"
                    "Si el sonido deja de responder, aparece un aviso «El sonido no responde» con un botón «Reparar»: reinicia el servicio de efectos de audio y, si hace falta, WirePlumber — nunca PipeWire. ASM también lo hace solo tras unas comprobaciones fallidas (ver Solución de problemas). Una línea también puede indicar ajustes que ASM consideró incoherentes al arrancar y borró (por ejemplo, una salida de reserva configurada como los propios auriculares).\n\n"
                    "── Barra de perfiles ──\n"
                    "Haz clic en un chip de perfil para restaurar al instante toda tu configuración. "
                    "Usa \"＋ Save current settings\" para crear un nuevo perfil. "
                    "(Ver la sección Perfiles para más detalles.)\n\n"
                    "── Tarjetas de canal ──\n"
                    "• Mic — el volumen de lo que graban tus aplicaciones, el micrófono que lo "
                    "alimenta y las aplicaciones que están grabando\n"
                    "• Master — la salida del propio auricular. En una base o un GameDAC, un "
                    "indicador «DAC wheel» muestra la posición de su rueda de volumen\n"
                    "• Game — juegos y audio general (Arctis_Game)\n"
                    "• Chat — aplicaciones de voz: Discord, TeamSpeak… (Arctis_Chat)\n"
                    "• Media — navegadores y reproductores de vídeo, movidos automáticamente "
                    "(Arctis_Media)\n"
                    "• Aux — un canal extra, desactivado salvo que lo actives\n"
                    "• Output — un dispositivo externo: HDMI, altavoces, otra tarjeta de sonido. "
                    "El 5.1 / 7.1 pasa tal cual\n"
                    "• DualSense — solo mientras un DualSense o DualSense Edge está conectado como "
                    "salida de sonido. Un control y un botón de silencio para su altavoz (o su toma "
                    "de auriculares si hay algo conectado) y otro para sus vibraciones. Algunos "
                    "juegos envían sonidos directamente al mando, fuera de los canales: aquí se "
                    "bajan. ASM deja esos sonidos en el mando y no se pueden soltar aplicaciones "
                    "ahí. Tus niveles vuelven al conectar de nuevo el mando\n\n"
                    "Cada tarjeta muestra el nombre del dispositivo en el que suena; haz clic en "
                    "él para elegir otro. Bajo el deslizador, un selector de preset EQ lista los "
                    "favoritos guardados para ese canal en la página Ecualizador y aplica uno al "
                    "instante.\n\n"
                    "── Mostrar y ocultar tarjetas ──\n"
                    "El menú «Canales ▾» lista todas las tarjetas. Desmarca las que no uses: "
                    "ocultar una tarjeta solo la quita de la página, el canal sigue funcionando. "
                    "Activar o desactivar Aux en ese menú crea o elimina el propio canal.\n\n"
                    "── Barra ChatMix ──\n"
                    "Equilibra Chat frente a los demás canales, como la rueda ChatMix del "
                    "auricular, a la que sigue en tiempo real. Las casillas de debajo eligen "
                    "cuáles de Game, Media y Aux participan. El lado más bajo se atenúa como en "
                    "SteelSeries Sonar.\n\n"
                    "── Aplicaciones ──\n"
                    "Cada tarjeta muestra como iconos las aplicaciones que suenan a través de "
                    "ella. Pasa el ratón por un icono para ver el nombre de la aplicación. "
                    "Arrástralo a otra tarjeta para moverla, o haz clic y elige un canal. Las "
                    "aplicaciones que no están en ningún canal aparecen en «Other applications». "
                    "Tus elecciones se recuerdan y se restauran en el siguiente inicio."
                ),
            },
            {
                "heading": "Devolver el audio a los auriculares",
                "body": (
                    "Si una aplicación se queda de repente sin sonido, normalmente se debe a que "
                    "está reproduciendo en el dispositivo de salida equivocado —un televisor por "
                    "HDMI, un puerto S/PDIF u otra tarjeta de sonido— en lugar de tus auriculares. "
                    "Esto ocurre cuando el sistema (WirePlumber) recuerda una salida antigua para "
                    "esa aplicación.\n\n"
                    "El menú de la bandeja del sistema → «Bring audio to headset» lo soluciona con "
                    "un clic. Detecta todas las aplicaciones que están reproduciendo en un "
                    "dispositivo que no es Arctis y las devuelve a tu sink Arctis predeterminado; "
                    "una notificación indica cuántas aplicaciones se han movido. Las aplicaciones "
                    "que ya están en un canal no se modifican.\n\n"
                    "No cambia la salida de un canal: si enviaste Media a otro dispositivo, esa "
                    "elección se mantiene. Para devolver un canal, elige los auriculares en la "
                    "tarjeta de ese canal.\n\n"
                    "Puedes pulsarlo en cualquier momento sin riesgo: si no hay nada mal enrutado, "
                    "no hace nada."
                ),
            },
            {
                "heading": "Controlar los canales con una tecla",
                "body": (
                    "El volumen de un canal puede asignarse a una tecla, incluidas las teclas de "
                    "función sin usar que envía la rueda de un macropad.\n\n"
                    "En Wayland, ASM no puede reservarse una combinación de teclas: eso lo decide "
                    "el compositor, el mecanismo que las reparte no existe en todos los "
                    "escritorios y tampoco permite pedir una tecla *concreta*. Por eso la acción "
                    "es una orden y es su escritorio quien asigna la tecla, lo que funciona igual "
                    "en todas partes.\n\n"
                    "Asígnelas en los ajustes de teclado de su escritorio:\n"
                    "• asm-cli volume game +5 — cinco puntos más\n"
                    "• asm-cli volume chat -5 — cinco puntos menos\n"
                    "• asm-cli volume media 40 — fijar un nivel exacto\n"
                    "• asm-cli volume game mute — también unmute o toggle\n"
                    "• asm-cli volume game +5 chat -5 — varios canales con una sola tecla\n"
                    "• asm-cli volume --list — el nivel actual de cada canal\n\n"
                    "El cambio va directamente a PipeWire: una tecla asignada funciona esté o no "
                    "abierta esta ventana, y el nuevo nivel se recuerda igual que el de los "
                    "deslizadores."
                ),
            },
            {
                "heading": "Cambiar de dispositivo con una tecla",
                "body": (
                    "Una tecla también puede enviar un canal al siguiente dispositivo de una "
                    "lista: el micrófono de los auriculares a uno de escritorio, o Game a los "
                    "altavoces mientras Chat sigue en los auriculares.\n\n"
                    "Abra Ajustes → General → «Device shortcuts», o «Device shortcuts» en el menú "
                    "del icono. Para cada canal, marque al menos dos dispositivos y ordénelos. "
                    "Cada pulsación pasa al siguiente que esté conectado; los desconectados se "
                    "omiten y conservan su lugar.\n\n"
                    "Puede pedir una tecla ahí, y es su escritorio quien decide cuál concede. "
                    "También puede dejar la tecla vacía y asignar la orden en los ajustes de "
                    "teclado de su escritorio:\n"
                    "• asm-cli cycle micro — micrófono siguiente\n"
                    "• asm-cli cycle game — también chat, media, aux y output\n\n"
                    "Una tecla pedida en ASM funciona mientras el icono esté activo. La orden "
                    "solo necesita el servicio de ASM. Ambas requieren el ecualizador en modo "
                    "Sonar."
                ),
            },
            {
                "heading": "Modo streamer",
                "body": (
                    "El modo streamer añade una segunda mezcla independiente de Game, Chat, "
                    "Media, Aux y tu micrófono procesado, con volumen y silencio propios para "
                    "cada canal. Se entrega como una fuente estéreo virtual llamada "
                    "\"<dispositivo> Stream Mix\" que OBS o cualquier grabador puede capturar, "
                    "como el modo Stream de SteelSeries Sonar en GG.\n\n"
                    "── Activación ──\n"
                    "En la página Canales, activa el interruptor \"Modo streamer\" junto al menú Canales. "
                    "Las tarjetas Game, Chat, Media, Aux y Mic muestran entonces un pequeño "
                    "control \"Stream\" (0-100) con un botón de silencio bajo su fader. Los "
                    "cambios se aplican en directo, sin cortes. Activar o desactivar el modo "
                    "reinicia una vez la cadena de audio, así que habrá un breve corte, como al "
                    "cambiar de preset.\n\n"
                    "── Uso en OBS ──\n"
                    "Fuentes → + → Captura de entrada de audio → elige \"<dispositivo> Stream "
                    "Mix\". Elimina las capturas separadas del audio del escritorio y del "
                    "micrófono; de lo contrario los espectadores oyen todo por duplicado.\n\n"
                    "── Lo que oyen los espectadores ──\n"
                    "La mezcla de stream se toma antes de tus volúmenes personales y antes del "
                    "EQ y del audio espacial de cada canal, así que los espectadores oyen el "
                    "juego limpio, no el EQ ni el HRTF de tus auriculares. El audio de juego 7.1 "
                    "se pasa a estéreo con un downmix correcto que conserva el canal central "
                    "(diálogos). Los volúmenes de tu casco y el dial ChatMix no afectan a la "
                    "mezcla de stream, ni al revés."
                ),
            },
            {
                "heading": "Perfiles",
                "body": (
                    "Los perfiles permiten guardar y restaurar toda tu configuración de audio "
                    "con un solo clic.\n\n"
                    "── Contenido de un perfil ──\n"
                    "• Modo EQ (Sonar o Personalizado)\n"
                    "• Preset EQ activo por canal (Game / Chat / Micro)\n"
                    "• Valores de macro sliders (Graves / Voces / Agudos) por canal\n"
                    "• Estado del Spatial Audio (activado, inmersión, distancia)\n"
                    "• Volúmenes de canales (Game / Chat / Media)\n"
                    "• Las tarjetas de canal visibles en la página Inicio\n\n"
                    "── Crear un perfil ──\n"
                    "1. Configura tus ajustes de audio como desees.\n"
                    "2. Haz clic en \"＋ Save current settings\" en la barra de perfiles (página Inicio).\n"
                    "3. Asigna un nombre al perfil y elige qué incluir.\n"
                    "4. Haz clic en Guardar — el chip de perfil aparece de inmediato.\n\n"
                    "── Aplicar un perfil ──\n"
                    "Haz clic en un chip en la barra de perfiles o selecciónalo desde el menú "
                    "de la bandeja. Los ajustes se aplican al instante: los volúmenes se actualizan "
                    "inmediatamente, el EQ y las configuraciones de PipeWire se regeneran y el "
                    "filter-chain se reinicia en segundo plano.\n\n"
                    "── Eliminar un perfil ──\n"
                    "Clic derecho en un chip → Eliminar.\n\n"
                    "── Ejemplo de uso ──\n"
                    "Crea un perfil \"Gaming\" (Sonar EQ, Spatial Audio activado, volumen Game alto) "
                    "y un perfil \"Trabajo\" (EQ Personalizado, Spatial off, volúmenes equilibrados). "
                    "Cambia entre ellos con un clic desde la bandeja o la página de Inicio."
                ),
            },
            {
                "heading": "Ecualizador",
                "body": (
                    "La página del Ecualizador permite ajustar la respuesta en frecuencia de los "
                    "auriculares. Dos modos disponibles: Personalizado y Sonar.\n\n"
                    "── Modo Personalizado ──\n"
                    "Ecualizador de 10 bandas (31 Hz → 16 kHz). Sube para realzar, baja para "
                    "atenuar. Permite guardar y cargar presets.\n\n"
                    "── Modo Sonar ──\n"
                    "Cambia al sistema completo Sonar EQ mediante PipeWire filter-chain "
                    "(ver la sección Sonar EQ a continuación)."
                ),
            },
            {
                "heading": "Sonar EQ",
                "body": (
                    "La página Sonar EQ ofrece un sistema de ecualización paramétrica completo "
                    "de tipo SteelSeries Sonar con una pestaña por canal: Game, Chat, Media, Aux "
                    "(si está activado), Output y Micro.\n\n"
                    "── Curva EQ ──\n"
                    "Cada canal dispone de un EQ paramétrico interactivo con hasta 10 bandas. "
                    "Haz clic en la curva para añadir una banda, arrastra para ajustar frecuencia "
                    "y ganancia, desplaza para cambiar el Q (ancho de banda).\n\n"
                    "── Presets ──\n"
                    "353 presets Game, 9 Chat y 14 Micro importados de SteelSeries Sonar. "
                    "Barra de búsqueda y hasta 9 favoritos de acceso rápido. Un preset Micro "
                    "también ajusta el procesamiento del micrófono (ClearCast, reducción de "
                    "ruido, noise gate, compresor), no solo su EQ.\n\n"
                    "── Preset automático por juego ──\n"
                    "Con «Automatic preset per game» activado, ASM aplica el preset Game que "
                    "corresponde a un juego en cuanto se inicia —reconocido a través de Steam, "
                    "Lutris, Heroic o el nombre del programa—, como el QuickSet de GG. Un preset "
                    "elegido a mano durante la partida se recuerda para ese juego, y una "
                    "notificación lo indica. El menú de la bandeja → «Preset for <juego>» "
                    "permite volver a «Automatic», forzar un preset o elegir «Do not "
                    "change». Desactivado por defecto; cambiar de preset reinicia el "
                    "filter-chain, lo que corta el sonido un instante, como en GG.\n\n"
                    "── Dispositivo de salida ──\n"
                    "Cada canal tiene un selector de dispositivo junto a su EQ: los auriculares u "
                    "otra salida (HDMI, altavoces…). Es la misma elección que en la tarjeta de la "
                    "página Inicio.\n\n"
                    "── Macro sliders ──\n"
                    "Tres deslizadores rápidos bajo la curva: Graves, Voces y Agudos, "
                    "cada uno ±12 dB.\n\n"
                    "── Spatial Audio (Game / Media / Aux) ──\n"
                    "Enruta el canal a través del surround virtual 7.1 HeSuVi. Un juego en 5.1 o "
                    "7.1 envía sus canales central y traseros reales, que se colocan a tu "
                    "alrededor. Los deslizadores Inmersión (0–12 dB) y Distancia (reverberación) "
                    "permiten ajustar el efecto espacial. Cada canal conserva sus propios ajustes.\n"
                    "«Only for surround sources (5.1 / 7.1)» deja el audio estéreo —música, "
                    "vídeo, juegos en su propio modo auriculares— en estéreo normal, y activa el "
                    "surround virtual por sí solo cuando algo suena en 5.1 o 7.1.\n\n"
                    "── CPU y memoria en reposo ──\n"
                    "Para mantener ligero el motor de audio, ASM no carga lo que no usas. "
                    "Desactivar Aux elimina su EQ y su surround virtual. Spatial Audio en Off "
                    "en un canal descarga su convolucionador HeSuVi (la mezcla a estéreo y los "
                    "niveles de los altavoces se conservan). Un EQ Sonar que no cambia nada "
                    "(todas las bandas a 0 dB, macros y boost a 0, Smart Volume desactivado) "
                    "carga un simple paso directo en lugar de filtros inactivos; Smart Volume "
                    "sigue activo con un EQ plano.\n"
                    "Cambiar Spatial Audio entre Off y On, o sacar un EQ plano de su posición "
                    "neutra, reinicia el motor de audio una vez (un corte de un par de "
                    "segundos). Auto nunca reinicia. El primer arranque tras una actualización "
                    "puede hacerlo una vez.\n"
                    "Las comprobaciones periódicas de ASM (selectores de salida, detección de "
                    "juegos, vigilancia del daemon) reutilizan una única conexión PulseAudio "
                    "duradera por proceso: las demás apps de audio (Discord) ya no ven a ASM "
                    "conectarse y desconectarse cada pocos segundos.\n\n"
                    "── Boost de Volumen ──\n"
                    "Añade hasta +12 dB de ganancia al final de la cadena.\n\n"
                    "── Smart Volume ──\n"
                    "Iguala las diferencias de volumen entre fuentes, con los objetivos de "
                    "sonoridad de Sonar y tres perfiles: Silencioso / Equilibrado / Alto.\n\n"
                    "Todos los cambios se aplican en directo mediante PipeWire."
                ),
            },
            {
                "heading": "Importar / Exportar presets EQ",
                "body": (
                    "ASM te permite exportar e importar presets EQ para compartirlos con "
                    "otros usuarios o guardarlos como copia de seguridad.\n\n"
                    "── Exportar un preset ──\n"
                    "En la página Sonar EQ, selecciona un preset y haz clic en el botón "
                    "de exportar (↑ o \"Exportar\" en el menú del preset). El diálogo de "
                    "exportación ofrece tres opciones:\n"
                    "• Enlace de compartición — una URL compacta arctis-asm://import?data=… "
                    "para copiar y enviar a cualquier usuario de ASM; puede pegarla en el "
                    "diálogo de importación para cargar tu EQ al instante.\n"
                    "• Copiar JSON — copia los datos brutos del preset al portapapeles.\n"
                    "• Guardar archivo — guarda el preset como .json en tu disco.\n"
                    "• Compartir en la comunidad — publica el preset en el sitio ASM Presets "
                    "(requiere cuenta GitHub). Aparece un popup de confirmación antes de publicar.\n\n"
                    "── Importar un preset ──\n"
                    "Haz clic en el botón de importar (↓ o \"Importar\"). "
                    "El diálogo de importación acepta:\n"
                    "• Un enlace deep link arctis-asm:// (pega un enlace de compartición)\n"
                    "• Un enlace SteelSeries GG (https://www.steelseries.com/deeplink/…)\n"
                    "• Un archivo .json — haz clic en \"Buscar archivo\" para seleccionarlo\n"
                    "• Haz clic en \"Explorar ASM Presets ↗\" para abrir el sitio comunitario "
                    "e importar presets compartidos por otros usuarios.\n\n"
                    "Los presets importados se guardan en "
                    "~/.config/arctis_manager/sonar_presets/ y aparecen inmediatamente "
                    "en la lista."
                ),
            },
            {
                "heading": "Comunidad ASM Presets",
                "body": (
                    "El sitio comunitario ASM Presets permite explorar, compartir y votar "
                    "presets EQ creados por otros usuarios de ASM.\n\n"
                    "Sitio: https://loteran.github.io/asm-presets/\n\n"
                    "── Qué puedes hacer ──\n"
                    "• Explorar todos los presets publicados — filtra por juego, canal o dispositivo\n"
                    "• Votar por los presets que te gusten (requiere cuenta GitHub)\n"
                    "• Publicar tus propios presets desde el diálogo de exportación de ASM\n"
                    "• Eliminar tus presets (botón visible solo para el autor)\n"
                    "• Copiar el enlace de compartición de cualquier preset\n"
                    "• Importar un preset directamente haciendo clic en \"Importar en ASM\" — "
                    "el deep link se abre automáticamente en ASM\n\n"
                    "── Publicación ──\n"
                    "Haz clic en \"Compartir en la comunidad\" en el diálogo de exportación. "
                    "Si no has iniciado sesión, serás redirigido a GitHub para autenticarte "
                    "y volver automáticamente a la página de envío.\n\n"
                    "Sin moderación — los presets se publican inmediatamente. "
                    "La comunidad usa los votos para destacar los mejores."
                ),
            },
            {
                "heading": "Procesamiento de Micrófono",
                "body": (
                    "La pestaña Micro en Sonar EQ incluye funciones de procesamiento de audio "
                    "para tu micrófono, aplicadas en tiempo real mediante PipeWire.\n\n"
                    "── ClearCast AI Noise Cancellation ──\n"
                    "Usa rnnoise (red neuronal) para aislar tu voz y eliminar el ruido de "
                    "fondo en tiempo real. El deslizador ajusta la sensibilidad del umbral "
                    "de detección vocal (VAD).\n"
                    "Requiere el plugin LADSPA noise-suppression-for-voice "
                    "(Arch: pacman, Debian/Ubuntu: apt, Fedora/Nobara: COPR — "
                    "ver el tooltip del botón para los comandos de instalación).\n\n"
                    "── Noise Reduction ──\n"
                    "• Background — filtro pasa-altos que corta ruidos de baja frecuencia "
                    "(ventiladores, aire acondicionado). El deslizador ajusta la frecuencia.\n"
                    "• Impact — filtro high-shelf que atenúa ruidos transitorios "
                    "(clics de teclado, impactos). El deslizador ajusta la intensidad.\n\n"
                    "── Noise Gate ──\n"
                    "Corta el audio por debajo de un umbral en dB — silencia el micro cuando "
                    "no hablas. Umbral ajustable de -60 a -10 dB. "
                    "El modo Auto calcula el umbral óptimo.\n"
                    "Requiere: paquete swh-plugins.\n\n"
                    "── Compresor ──\n"
                    "Estabilizador de volumen que uniformiza pasajes fuertes y suaves. "
                    "El deslizador controla la intensidad de la compresión. "
                    "Útil para mantener un nivel de micro constante en chat de voz.\n"
                    "Requiere: paquete swh-plugins.\n\n"
                    "── DeepFilterNet ──\n"
                    "Un segundo motor de cancelación de ruido, ofrecido junto a ClearCast. "
                    "Consume más CPU y se defiende mejor con un ruido de fondo constante; "
                    "ClearCast reacciona más rápido. Solo funciona uno a la vez: elija el "
                    "que suene mejor con su voz y en su sala.\n\n"
                    "── Qué micrófono ──\n"
                    "De forma predeterminada, la cadena sigue el micrófono de sus "
                    "auriculares. Puede apuntarla a un micrófono de escritorio y dejar que "
                    "ASM cambie solo entre ambos: cuando los auriculares se desconectan, "
                    "cuando su micrófono está silenciado, o ambas cosas.\n\n"
                    "Orden de la cadena: EQ → Boost → Noise Reduction → Noise Gate → "
                    "ClearCast → Compresor."
                ),
            },
            {
                "heading": "ANC / Modo Transparente",
                "body": (
                    "El widget ANC en la página de Auriculares permite controlar la cancelación "
                    "activa de ruido directamente desde la interfaz.\n\n"
                    "Tres modos disponibles:\n"
                    "• Off — cancelación de ruido desactivada\n"
                    "• Transparente — deja pasar el sonido exterior (nivel ajustable 10–100%)\n"
                    "• ANC — cancelación de ruido activa completa (nivel Low / Medium / High en el Nova Pro Omni)\n\n"
                    "Los cambios realizados desde los botones del auricular se reflejan en tiempo "
                    "real en la interfaz, y viceversa."
                ),
            },
            {
                "heading": "Volumen izquierdo / derecho",
                "body": (
                    "Para una audición distinta en cada oído: al final de la tarjeta General de la página Auriculares, "
                    "activa «Volumen separado para izquierda y derecha» y ajusta cada lado como porcentaje del volumen principal. "
                    "Desactivado por defecto; el control de volumen principal mantiene el balance. Se aplica al sonido que este "
                    "ordenador envía a los auriculares, no al audio Bluetooth de otro dispositivo."
                ),
            },
            {
                "heading": "Eventos",
                "body": (
                    "La tarjeta Eventos de la página de Ajustes reúne lo que ocurre automáticamente: cuando los "
                    "auriculares se conectan o desconectan, cuando se silencia su micrófono, cuando llevan un rato "
                    "sin usarse, cuando te los quitas y cuando inicias sesión.\n\n"
                    "Cada evento es una ficha. El punto está relleno cuando ocurre algo, y la ficha lo resume en "
                    "pocas palabras («Sonido → Media», «Se apaga»…), o «No pasa nada». Haz clic en una ficha para "
                    "abrirla bajo la cuadrícula: qué cuenta como el evento, cada efecto completo y los ajustes que "
                    "lo cambian — mover el sonido y adónde, cambiar de micrófono, la suspensión, la detección de "
                    "uso, iniciar ASM y descargar nuevos presets de Sonar al iniciar sesión. Otro clic la cierra. "
                    "Los eventos que tus auriculares no informan (silencio, detección de uso) no se muestran. "
                    "La ficha «sin usar» tiene además una opción experimental, «Dejar que los auriculares se duerman cuando no suena nada»: tras los minutos que elijas sin ningún sonido, ASM libera el audio para que el apagado automático de los auriculares pueda activarse. Desactivada por defecto."
                ),
            },
            {
                "heading": "Auriculares / DAC — Información",
                "body": (
                    "Esta página muestra información técnica sobre el dispositivo conectado:\n\n"
                    "• Nombre y modelo del dispositivo\n"
                    "• Identificador USB (Vendor ID y Product ID)\n"
                    "• Nivel de batería y estado de carga\n"
                    "• Controles ANC / Modo Transparente\n"
                    "• Los ajustes de los propios auriculares, una tarjeta por grupo,\n"
                    "  según el modelo: sidetone, volumen del micrófono, limitador de\n"
                    "  volumen, suspensión, brillo de LEDs, potencia del transmisor…\n"
                    "  Cada uno se aplica a los auriculares en cuanto lo modificas.\n"
                    "• Nova Elite y Nova Pro Omni: los presets de EQ del micrófono y de\n"
                    "  Bluetooth de la base. Al arrancar, ASM lee los ajustes de la base\n"
                    "  y conserva los que nunca cambiaste en ASM.\n"
                    "• Arctis Pro GameDAC: ganancia del DAC, line out y su mezcla de\n"
                    "  stream, brillo de la pantalla (en pruebas).\n"
                    "• Nova Pro Wired: line out y su mezcla de stream, atenuación de la\n"
                    "  pantalla (en pruebas).\n"
                    "• Familias Arctis 7 y Arctis 1 Wireless: volumen del micrófono\n"
                    "  (en pruebas).\n"
                    "• Acceso a los auriculares (Ajustes): hidraw, por defecto, deja que el\n"
                    "  kernel conserve las interfaces; libusb es el método anterior. ASM\n"
                    "  vuelve solo a libusb si hidraw no se puede abrir. Las reglas udev\n"
                    "  escritas antes de la 1.7.0 no tienen línea hidraw: la ventana de\n"
                    "  instalación ahora ofrece reescribirlas.\n"
                    "• Arctis Nova 5: estado leído de los informes que envía el dongle,\n"
                    "  consultado cada 5 minutos en lugar de cada 2 segundos (sin\n"
                    "  chasquidos).\n"
                    "• Arctis Nova 5X: la rueda ChatMix equilibra Game y Chat (la\n"
                    "  Nova 5 normal no tiene rueda).\n"
                    "• Arctis Nova 5: fuente de audio, dongle de 2,4 GHz o Bluetooth,\n"
                    "  y la que eligió el botón QuickSwitch (en pruebas).\n"
                    "• Arctis GameBuds: fuente de audio, dongle de 2,4 GHz o Bluetooth\n"
                    "  (en pruebas).\n"
                    "• Arctis GameBuds: los gestos táctiles se pueden reasignar (página\n"
                    "  Auriculares, tarjeta Botones): 1 y 2 toques en cada auricular,\n"
                    "  los mismos 4 gestos que SteelSeries GG.\n"
                    "• Arctis Pro Wireless: limitador de volumen, LED del micro silenciado,\n"
                    "  salvapantallas y su retardo, opciones Bluetooth (en pruebas).\n"
                    "• Arctis GameBuds: mientras el estuche de carga esté conectado por\n"
                    "  USB a este ordenador, su batería, estado de carga, tapa y qué\n"
                    "  auriculares están dentro\n\n"
                    "Esta información es útil para solucionar problemas o reportar incidencias."
                ),
            },
            {
                "heading": "DAC — Pantalla OLED",
                "body": (
                    "La página DAC está disponible en dispositivos con pantalla OLED: Arctis Nova "
                    "Pro Wireless / X, Nova Elite, Nova Pro Omni, Arctis Pro GameDAC y la base "
                    "del Arctis Pro Wireless. Solo aparece en la barra lateral cuando el "
                    "dispositivo está detectado.\n\n"
                    "── Pantalla personalizada ──\n"
                    "El botón superior alterna entre la pantalla original del DAC y el modo "
                    "personalizado. En modo personalizado, todos los elementos siguientes "
                    "se vuelven configurables.\n\n"
                    "── Ajustes DAC ──\n"
                    "• Brillo — controla el brillo de la pantalla OLED\n"
                    "• Tiempo de espera — apaga la pantalla tras un período de inactividad\n"
                    "• Velocidad de desplazamiento — controla la velocidad del texto desplazado\n\n"
                    "── Elementos mostrados ──\n"
                    "Elige qué información aparece en la pantalla OLED y en qué orden:\n"
                    "• Hora — siempre visible; ajusta el tamaño de fuente (7–30 pt)\n"
                    "• Batería — siempre visible; ajusta el tamaño de fuente\n"
                    "• Perfil — muestra el nombre del perfil de audio activo\n"
                    "• Preset EQ — muestra el preset EQ del canal que estás escuchando "
                    "(«Media: Bass Boost»). Sigue al canal que suena de verdad; una llamada de "
                    "Discord no se lo quita a un juego en curso\n"
                    "• Reproduciendo — «Artista - Título» del reproductor de música o vídeo, con "
                    "desplazamiento\n"
                    "• Tiempo meteorológico — muestra la temperatura actual\n\n"
                    "Los elementos pueden reordenarse con los botones ▲/▼. "
                    "Cada elemento tiene una casilla para activarlo/desactivarlo y un "
                    "control de tamaño de fuente.\n\n"
                    "── Pantalla apagada en tu ausencia ──\n"
                    "Con «Turn screen off while the session is locked or idle» marcado, la "
                    "pantalla se apaga mientras la sesión está bloqueada o inactiva, y se vuelve "
                    "a encender cuando vuelves o giras la rueda de volumen o de ChatMix. Así se "
                    "protege el panel OLED del quemado.\n\n"
                    "── Tiempo meteorológico ──\n"
                    "Introduce el nombre de una ciudad y haz clic en Buscar para vincular "
                    "tu ubicación. Elige °C o °F. La temperatura se obtiene automáticamente "
                    "y se muestra en la pantalla OLED."
                ),
            },
            {
                "heading": "Clips",
                "body": (
                    "Clips mantiene en memoria los últimos treinta segundos de su pantalla y solo "
                    "los escribe en un archivo cuando usted lo pide: no se graba nada en el disco "
                    "hasta que pulsa Guardar, de modo que el momento que merecía conservarse ya "
                    "está capturado cuando se da cuenta de ello.\n\n"
                    "Clips viene desactivado. Actívelo desde la página Clips; los paquetes que "
                    "necesita se instalan desde ese mismo interruptor.\n\n"
                    "── Guardar un clip ──\n"
                    "• Iniciar arma el búfer continuo. Guardar escribe lo que contiene.\n"
                    "• Un atajo global guarda sin cambiar de ventana. Es su escritorio quien "
                    "decide ese atajo: la combinación mostrada es la que él ha asignado "
                    "realmente. El botón Cambiar… abre los ajustes de atajos de su sistema.\n"
                    "• Capturar automáticamente mientras se ejecuta un juego arma el búfer cuando "
                    "un juego empieza a emitir sonido y lo libera cuando el juego desaparece. Un "
                    "búfer que hay que armar a mano se arma después del momento que se quería.\n\n"
                    "── Qué contiene el archivo ──\n"
                    "Cada canal de Sonar ocupa su propia pista de audio: juego, chat, multimedia y "
                    "micrófono quedan separados. Así, un clip puede remezclarse después en lugar "
                    "de quedar fijado a lo que usted oía en ese instante.\n\n"
                    "── El editor ──\n"
                    "Haga doble clic en un clip para abrirlo. La vista previa es una mesa de "
                    "mezclas: todas las pistas suenan a la vez, cada una con su nivel y su "
                    "silencio, y lo que ajuste es lo que se exportará. Arrastre sobre la línea de "
                    "tiempo para desplazarse, el bloque iluminado para mover la selección y sus "
                    "bordes para redimensionarla. El recorte y los niveles se guardan por clip: "
                    "cerrar el editor ya no descarta ese trabajo.\n\n"
                    "── Dónde se guardan los clips ──\n"
                    "En su carpeta de vídeos, dentro de «ASM Clips». Cámbiela desde el engranaje "
                    "de la página Clips — Carpeta: Cambiar…. Los clips ya grabados se quedan donde "
                    "están; solo los nuevos siguen la nueva carpeta. Predeterminada vuelve a la "
                    "carpeta de vídeos."
                ),
            },
            {
                "heading": "Stream Guard",
                "body": (
                    "Cuando comparte su pantalla, el sonido que la acompaña es normalmente todo lo "
                    "que su equipo está reproduciendo. Stream Guard mantiene fuera de esa "
                    "transmisión los canales que usted no ha autorizado: una llamada privada o un "
                    "vídeo en otra ventana no llega a su audiencia.\n\n"
                    "Funciona como su propio servicio en segundo plano y solo actúa mientras algo "
                    "está capturando realmente su pantalla."
                ),
            },
            {
                "heading": "Ajustes",
                "body": (
                    "La página de Ajustes agrupa las opciones de ASM, en tarjetas. Los ajustes "
                    "de los propios auriculares (sidetone, suspensión, LEDs…) están en la "
                    "página Auriculares.\n\n"
                    "Mover el sonido al conectar o desconectar los auriculares se ajusta en la "
                    "tarjeta Eventos de la página de Ajustes.\n\n"
                    "── Ajustes generales ──\n"
                    "• Iniciar al arranque — activa/desactiva el inicio automático del tray "
                    "mediante systemd. Cuando está activado, el icono aparece tras iniciar sesión.\n"
                    "• Idioma — cambia el idioma de la interfaz (EN / FR / ES).\n"
                    "• Chat/Mix Overlay — al girar la rueda ChatMix (o la barra de la página "
                    "Inicio) se muestra un momento la barra ChatMix en la parte inferior de la "
                    "pantalla, sobre la barra de tareas y los juegos a pantalla completa.\n"
                    "• DAC Wheel Overlay — lo mismo para la rueda de volumen de una base o un "
                    "GameDAC.\n"
                    "• Descargar los nuevos presets de Sonar al iniciar — ASM descarga desde su "
                    "repositorio de GitHub los presets que SteelSeries añade a GG. Desactivado: no "
                    "se hace ninguna petición y los presets que ya tienes se quedan.\n\n"
                    "── Varios auriculares ──\n"
                    "Si hay más de un Arctis conectado, elige cuál controla ASM con «Preferred "
                    "Arctis Device» en la página Auriculares.\n\n"
                    "── Buscar actualización ──\n"
                    "El botón al final de la página fuerza una comprobación inmediata en GitHub, "
                    "ignorando la caché habitual de 24h. Si hay una versión más reciente, "
                    "haz clic en el resultado para abrir el diálogo de actualización: para installs "
                    "con gestor de paquetes (pacman, dnf, apt) muestra el comando y puede abrir un "
                    "terminal automáticamente; para pipx/pip descarga e instala el wheel directamente.\n"
                    "En una versión de Ubuntu que ya no recibe soporte, el PPA deja de recibir versiones "
                    "nuevas y \"apt upgrade\" no hace nada: el diálogo lo indica y ofrece actualizar Ubuntu "
                    "o instalar el .deb de la última versión."
                ),
            },
            {
                "heading": "Usar ASM sin auriculares SteelSeries",
                "body": (
                    "Los canales, el volumen por canal, el ecualizador Sonar, el audio espacial, "
                    "el enrutador de aplicaciones y Clips nunca hablan con el USB: trabajan sobre "
                    "dispositivos de PipeWire. Solo la conversación con los auriculares necesita "
                    "un Arctis: batería, ANC, retorno de micrófono, ChatMix, pantalla OLED.\n\n"
                    "Por eso ASM puede funcionar con cualquier salida. En Ajustes, active «Usar "
                    "ASM sin auriculares SteelSeries» y elija el dispositivo donde están "
                    "conectados sus auriculares. El dispositivo de entrada es opcional: déjelo "
                    "vacío si solo quiere reproducción y no se creará ninguna cadena de "
                    "micrófono.\n\n"
                    "En este modo, las páginas Auriculares y DAC aparecen vacías en lugar de "
                    "mostrar controles que no harían nada.\n\n"
                    "Nada cambia para unos auriculares SteelSeries: el modo viene desactivado, "
                    "nunca se activa solo y unos Arctis conectados siempre tienen prioridad."
                ),
            },
            {
                "heading": "Bandeja del sistema",
                "body": (
                    "El icono de bandeja proporciona acceso rápido sin abrir la ventana "
                    "completa.\n\n"
                    "• Clic izquierdo o derecho en el icono para abrir el menú contextual.\n"
                    "• El menú muestra el estado actual del auricular (batería, conexión).\n"
                    "• Abrir — lleva la ventana principal al primer plano.\n"
                    "• Perfiles y presets EQ — aplica uno sin abrir la ventana.\n"
                    "• Ruta de salida — el dispositivo de salida de cada canal.\n"
                    "• Preset for <juego> — durante una partida, con el preset automático por "
                    "juego activado.\n"
                    "• Bring audio to headset — ver la sección de arriba.\n"
                    "• Salir — cierra completamente la aplicación.\n\n"
                    "── Widget de Plasma y barras de estado ──\n"
                    "En KDE Plasma 6, un widget muestra el estado y la batería del auricular, la "
                    "batería de repuesto, la cancelación de ruido y el micrófono, y abre ASM.\n"
                    "En otros entornos, asm-cli status --json da la misma información a Waybar, "
                    "Polybar o cualquier script.\n\n"
                    "Cerrar la ventana principal deja activa la bandeja. La aplicación solo se "
                    "detiene si eliges Salir desde el menú de la bandeja."
                ),
            },
            {
                "heading": "Sonido envolvente",
                "body": (
                    "Arctis Sound Manager admite sonido envolvente virtual 7.1 mediante PipeWire "
                    "y filtros de convolución HRTF compatibles con HeSuVi.\n\n"
                    "── Cómo funciona ──\n"
                    "Se crea un sink 7.1 virtual en PipeWire. El audio es procesado por "
                    "convolución HRTF (HeSuVi) y reducido a estéreo para los auriculares.\n\n"
                    "── Configuración ──\n"
                    "El sonido envolvente se configura automáticamente durante la instalación "
                    "inicial (asm-setup). Un sink 'Virtual Surround Sink' aparecerá en tus "
                    "ajustes de audio una vez completado el setup.\n\n"
                    "── Spatial Audio (Sonar) ──\n"
                    "En modo Sonar EQ, los canales Game, Media y Aux pueden pasar por HeSuVi "
                    "mediante el toggle Spatial Audio. Estos canales aceptan 5.1 / 7.1: un juego "
                    "en surround envía sus canales central y traseros reales. Incluye controles "
                    "de Inmersión y Distancia — sin configuración manual.\n\n"
                    "── Altavoces y receptores ──\n"
                    "Un canal enviado a un receptor o TV 5.1 / 7.1 recibe sus canales tal cual, "
                    "sin procesamiento para auriculares. Con Spatial Audio desactivado en un "
                    "dispositivo estéreo, el surround se mezcla en estéreo (centro y surrounds a "
                    "-3 dB) para no perder los diálogos de un juego en 7.1.\n\n"
                    "── Perfil HRIR ──\n"
                    "El menú desplegable Perfil HRIR se encuentra en la página de Ajustes. "
                    "Permite elegir entre 57 perfiles integrados, agrupados por marca: "
                    "Dolby Atmos, CMSS-3D, SBX Pro Studio, Sennheiser GSX, DTS Headphone:X, "
                    "Windows Sonic, Razer Surround, Out Of Your Head, Waves NX, Flux HEar, "
                    "OpenAL / DirectSound3D, Nahimic, Spatial Sound Card, y más.\n"
                    "Al seleccionar un perfil se copia el WAV y se reinicia filter-chain "
                    "automáticamente — sin pasos manuales. Tu elección se guarda entre sesiones.\n\n"
                    "Avanzado: aún puedes reemplazar manualmente "
                    "~/.local/share/pipewire/hrir_hesuvi/hrir.wav con cualquier WAV "
                    "HeSuVi de 14 canales, luego reinicia filter-chain."
                ),
            },
            {
                "heading": "Inicio automático",
                "body": (
                    "Para iniciar Arctis Sound Manager automáticamente al iniciar sesión, "
                    "activa el interruptor \"Iniciar al arranque\" en la página de Ajustes.\n\n"
                    "Una vez activado, el icono de bandeja (asm-gui --systray) se inicia "
                    "automáticamente mediante systemd (arctis-gui.service). El daemon "
                    "(arctis-manager.service) siempre se inicia independientemente de este ajuste.\n\n"
                    "Para desactivar el inicio automático, desactiva el interruptor."
                ),
            },
            {
                "heading": "Solución de problemas",
                "body": (
                    "Dispositivo no detectado:\n"
                    "• Verifica que las reglas udev estén instaladas: "
                    "asm-cli udev write-rules --reload\n"
                    "• Reconecta el cable USB.\n"
                    "• Comprueba que el daemon esté activo:\n"
                    "  systemd: systemctl --user status arctis-manager.service\n"
                    "  dinit:   dinitctl status arctis-manager\n\n"
                    "Ajustes no aplicados:\n"
                    "• Reinicia el daemon:\n"
                    "  systemd: systemctl --user restart arctis-manager.service\n"
                    "  dinit:   dinitctl restart arctis-manager\n\n"
                    "La interfaz no se abre:\n"
                    "• Ejecuta asm-gui -vvvv en una terminal para ver los registros detallados.\n"
                    "• \"libxcb-cursor0 is needed to load the Qt xcb platform plugin\":\n"
                    "  sudo apt install libxcb-cursor0 (Fedora/Arch: xcb-util-cursor).\n"
                    "• Comprueba que el daemon esté activo (ver arriba).\n\n"
                    "El icono de bandeja no aparece al inicio:\n"
                    "• Activa \"Iniciar al arranque\" en Ajustes, o comprueba:\n"
                    "  systemd: systemctl --user status arctis-gui.service\n"
                    "  dinit:   comprueba ~/.config/autostart/arctis-gui-autostart.desktop\n\n"
                    "El sonido se detiene / «El sonido no responde» en Inicio:\n"
                    "• Cuando PipeWire deja de responder, ASM reinicia el servicio de efectos de audio (filter-chain)\n"
                    "  tras unas comprobaciones fallidas y, si hace falta, WirePlumber — nunca PipeWire. Actúa como\n"
                    "  máximo dos veces por hora, con 10 minutos de pausa entre intentos. Se desactiva con\n"
                    "  auto_repair_audio en el archivo de ajustes (activado por defecto).\n"
                    "• Para hacerlo tú, pulsa «Reparar» en el aviso de Inicio, o reinicia filter-chain / WirePlumber:\n"
                    "  systemctl --user restart filter-chain.service wireplumber.service\n"
                    "• Conectar, desconectar, cambiar la batería o la salida se procesa de uno en uno, así que ya no\n"
                    "  pueden bloquear el servidor de sonido.\n"
                    "• Al arrancar, ASM borra los ajustes incoherentes (p. ej. salida de reserva = los propios auriculares)\n"
                    "  y lo anota en Inicio, en el registro y en los informes de error.\n\n"
                    "Vigilancia del comportamiento (Ajustes → Avanzado, desactivada por defecto):\n"
                    "• Cada proceso de ASM revisa su actividad de fondo una vez por minuto: lo que se lanza o conecta cuando\n"
                    "  no pasa nada, el crecimiento de memoria / descriptores / hilos y las líneas de registro repetidas.\n"
                    "  Los hallazgos quedan en un archivo local (~/.local/state/arctis_manager/watch/); no se envía nada.\n"
                    "• «Show findings» muestra los de las últimas 24 horas; en terminal: asm-cli watch on | off | status | live.\n"
                    "• Los informes de error siempre incluyen una breve sección «Behaviour check», aun con la vigilancia apagada.\n\n"
                    "Informar de un problema ahora (bandeja → Mantenimiento):\n"
                    "• Úsalo MIENTRAS ocurre el problema: captura lo que suena en ese momento y el registro de\n"
                    "  enrutado reciente, para que el informe muestre el estado real.\n\n"
                    "Ayuda a mapear tus auriculares (bandeja → Mantenimiento → «Help map your headset…»):\n"
                    "• Una sonda guiada para auriculares que ASM aún no conoce bien. Enciéndelos, cierra cualquier otro\n"
                    "  programa que los use (HeadsetControl, OpenRGB…), ejecuta la sonda y copia el resultado en la\n"
                    "  issue #331 de GitHub."
                ),
            },
        ],
    },
    "sv": {
            "title": "Hjälp",
            "subtitle": "Arctis Sound Manager — Användarhandbok",
            "sections": [
                {
                    "heading": "Översikt",
                    "body": (
                        "Arctis Sound Manager är ett Linuxprogram för att ställa in SteelSeries "
                        "Arctis-headset. Det kommunicerar med enheten via USB HID och visar "
                        "inställningarna i ett grafiskt gränssnitt och en ikon i systemfältet.\n\n"
                        "Programmet körs som en bakgrundstjänst (asm-daemon) som hanteras av "
                        "systemd, och ett grafiskt gränssnitt (asm-gui) som ansluter till den "
                        "via D-Bus."
                    ),
                },
                {
                    "heading": "Kom igång",
                    "body": (
                        "1. Anslut ditt SteelSeries-headset eller din DAC via USB.\n"
                        "2. Starta programmet från programmenyn eller kör asm-gui i en terminal.\n"
                        "3. Ikonen i systemfältet visas automatiskt. Klicka på den för att öppna "
                        "menyn.\n"
                        "4. Huvudfönstret öppnas direkt första gången. Att stänga det avslutar inte "
                        "programmet — det fortsätter att köra i bakgrunden.\n"
                        "5. Klicka på ikonen i systemfältet → Öppna Arctis Sound Manager för att "
                        "öppna fönstret igen, eller starta asm-gui på nytt från programstartaren."
                    ),
                },
                {
                    "heading": "Hem",
                    "body": (
                        "Sidan Hem visar headsetets status (Online / Offline / Laddar, "
                        "batterinivå för headsetet och basstationens reservbatteri) och "
                        "kanalmixern.\n\n"
                        "── Hälsofält ──\n"
                        "Strax under statusen visar en rad prickar direkt vad som fungerar: PipeWire, Ljudeffekter (filter-chain), USB (libusb eller hidraw) och Headset. Håll muspekaren över en prick för detaljer.\n\n"
                        "Om ljudet slutar svara visas en banderoll ”Ljudet svarar inte” med knappen ”Reparera”: den startar om ljudeffekttjänsten och därefter WirePlumber vid behov — aldrig PipeWire självt. ASM gör det också på egen hand efter några misslyckade kontroller (se Felsökning). En rad kan också nämna inställningar som ASM fann motstridiga vid start och rensade (till exempel en reservutgång inställd på själva headsetet).\n\n"
                        "── Profilfältet ──\n"
                        "Klicka på en profil för att direkt återställa alla sparade inställningar. "
                        "Använd ”＋ Spara aktuella inställningar” för att skapa en ny profil. "
                        "(Se avsnittet Profiler nedan för detaljer.)\n\n"
                        "── Kanalkort ──\n"
                        "• Mikrofon — volymen på det dina program spelar in, vilken mikrofon som "
                        "används och vilka program som spelar in\n"
                        "• Huvudvolym — headsetets egen utgång. På en basstation eller GameDAC "
                        "visar mätaren ”DAC-hjul” var volymhjulet står\n"
                        "• Spel — spel och allmänt ljud (Arctis_Game)\n"
                        "• Chatt — röstprogram: Discord, TeamSpeak… (Arctis_Chat)\n"
                        "• Media — webbläsare och videospelare, som flyttas dit automatiskt "
                        "(Arctis_Media)\n"
                        "• Aux — en extra kanal, avstängd tills du slår på den\n"
                        "• Utgång — en extern enhet: HDMI, högtalare, ett annat ljudkort. 5.1 / 7.1 "
                        "skickas vidare som det är\n"
                        "• DualSense — bara när en DualSense eller DualSense Edge är ansluten som "
                        "ljudutgång. Ett reglage och en ljud av-knapp för högtalaren (eller "
                        "hörlursuttaget om något är anslutet), ett för vibrationerna. Vissa spel spelar "
                        "ljud direkt på handkontrollen, utanför kanalerna: här sänker du dem. ASM låter "
                        "de ljuden vara kvar på handkontrollen, och program kan inte släppas där. Dina "
                        "nivåer kommer tillbaka när handkontrollen ansluts igen\n\n"
                        "Varje kort visar namnet på enheten det spelar på; klicka på det för att "
                        "välja en annan. Under reglaget finns en väljare som listar de "
                        "EQ-förinställningar som sparats som favoriter för kanalen på sidan "
                        "Equalizer och verkställer en direkt.\n\n"
                        "── Visa och dölja kort ──\n"
                        "Menyn ”Kanaler ▾” listar alla kort. Avmarkera dem du inte använder: "
                        "att dölja ett kort tar bara bort det från sidan, kanalen fortsätter att "
                        "fungera. Att slå på eller av Aux där skapar eller tar bort själva "
                        "kanalen.\n\n"
                        "── ChatMix-fältet ──\n"
                        "Balanserar Chatt mot de andra kanalerna, precis som headsetets "
                        "ChatMix-ratt, som det följer i realtid. Kryssrutorna under det väljer "
                        "vilka av Spel, Media och Aux som är med. Mixen sänker den tystare sidan "
                        "på samma sätt som SteelSeries Sonar.\n\n"
                        "── Program ──\n"
                        "Varje kort visar programmen som spelar genom det som ikoner. Håll "
                        "muspekaren över en ikon för att se programmets namn. Dra den till ett "
                        "annat kort för att flytta den, eller klicka på den och välj en kanal. "
                        "Program som inte ligger på någon kanal listas under ”Andra program”. "
                        "Dina val sparas och återställs nästa gång du startar."
                    ),
                },
                {
                    "heading": "Flytta ljudet till headsetet",
                    "body": (
                        "Om ett program plötsligt saknar ljud beror det oftast på att det spelar "
                        "på fel utgångsenhet — en tv via HDMI, en S/PDIF-port eller ett annat "
                        "ljudkort — i stället för på ditt headset. Det händer när systemet "
                        "(WirePlumber) minns en gammal utgång för programmet.\n\n"
                        "Menyn i systemfältet → ”Flytta ljudet till headsetet” löser det med ett "
                        "klick. Funktionen hittar alla program som just nu spelar på en enhet som "
                        "inte är en Arctis och flyttar tillbaka dem till din Arctis-standardsink; "
                        "en avisering talar om hur många program som flyttades. Program som redan "
                        "ligger på en kanal lämnas orörda.\n\n"
                        "Den ändrar inte en kanals egen utgång: om du har skickat Media till en "
                        "annan enhet behålls det valet. För att få tillbaka en kanal väljer du "
                        "headsetet på kanalens kort.\n\n"
                        "Du kan klicka när som helst: om inget ljud går fel gör den ingenting."
                    ),
                },
                {
                    "heading": "Styra kanaler med en tangent",
                    "body": (
                        "En kanals volym kan kopplas till en tangent — även de oanvända "
                        "funktionstangenter som ratten på ett makrotangentbord skickar.\n\n"
                        "ASM kan inte själv ta en tangentkombination i Wayland: det är "
                        "kompositorn som äger dem, och mekanismen som delar ut dem finns inte på "
                        "alla skrivbord och kan inte heller ge en *viss* tangent. Därför är "
                        "åtgärden i stället ett kommando, och ditt skrivbord kopplar tangenten — "
                        "vilket fungerar likadant överallt.\n\n"
                        "Koppla de här i skrivbordets tangentbordsinställningar:\n"
                        "• asm-cli volume game +5 — fem steg upp\n"
                        "• asm-cli volume chat -5 — fem steg ned\n"
                        "• asm-cli volume media 40 — ställ in en exakt nivå\n"
                        "• asm-cli volume game mute — även unmute eller toggle\n"
                        "• asm-cli volume game +5 chat -5 — flera kanaler med en tangent\n"
                        "• asm-cli volume --list — var varje kanal ligger just nu\n\n"
                        "Ändringen går direkt till PipeWire, så en kopplad tangent fungerar "
                        "oavsett om det här fönstret är öppet eller inte, och den nya nivån sparas "
                        "precis som reglagens."
                    ),
                },
                {
                    "heading": "Byta enhet med en tangent",
                    "body": (
                        "En tangent kan också flytta en kanal till nästa enhet i en lista: mikrofonen "
                        "från headsetet till en bordsmikrofon, eller Game till högtalarna medan Chat "
                        "stannar i headsetet.\n\n"
                        "Öppna Inställningar → Allmänt → ”Device shortcuts”, eller ”Device shortcuts” "
                        "i ikonens meny. Kryssa för minst två enheter per kanal och lägg dem i "
                        "ordning. Varje tryck går till nästa anslutna enhet; de som är urkopplade "
                        "hoppas över och behåller sin plats.\n\n"
                        "Du kan be om en tangent där, och ditt skrivbord avgör vilken det ger. Du kan "
                        "också lämna tangenten tom och koppla kommandot i skrivbordets "
                        "tangentbordsinställningar:\n"
                        "• asm-cli cycle micro — nästa mikrofon\n"
                        "• asm-cli cycle game — även chat, media, aux och output\n\n"
                        "En tangent som begärts i ASM fungerar så länge ikonen är igång. Kommandot "
                        "behöver bara ASM-tjänsten. Båda kräver equalizern i Sonar-läge."
                    ),
                },
                {
                    "heading": "Streamerläge",
                    "body": (
                        "Streamerläget lägger till en andra, fristående mix av Spel, Chatt, "
                        "Media, Aux och din bearbetade mikrofon, med egen volym och ljud av för "
                        "varje kanal. Den levereras som en virtuell stereokälla med namnet "
                        "”<device> Stream Mix” som OBS eller valfritt inspelningsprogram kan "
                        "fånga — som Stream-läget i SteelSeries Sonar i GG.\n\n"
                        "── Slå på det ──\n"
                        "På sidan Kanaler slår du på reglaget ”Streamerläge” bredvid menyn "
                        "Kanaler. Korten Spel, Chatt, Media, Aux och Mikrofon visar då var sitt "
                        "kompakt ”Stream”-reglage (0-100) med en knapp för ljud av under "
                        "volymreglaget. Ändringar verkställs direkt, utan avbrott. När du slår på "
                        "eller av läget startas ljudkedjan om en gång, så räkna med ett kort "
                        "avbrott, som när du byter förinställning.\n\n"
                        "── Använda det i OBS ──\n"
                        "Källor → + → Audio Input Capture → välj ”<device> Stream Mix”. Ta bort "
                        "eventuella separata källor för skrivbordsljud och mikrofon, annars hör "
                        "tittarna allt två gånger.\n\n"
                        "── Vad tittarna hör ──\n"
                        "Streammixen tas före dina personliga volymer och före kanalernas EQ och "
                        "rumsliga ljud, så tittarna hör det rena spelljudet, inte din hörlurs-EQ "
                        "eller HRTF. Spelljud i 7.1 viks ned till stereo med en riktig nedmixning "
                        "som behåller mittkanalen (dialogen). Dina headsetvolymer och "
                        "ChatMix-ratten påverkar inte streammixen, och den påverkar inte dem."
                    ),
                },
                {
                    "heading": "Profiler",
                    "body": (
                        "Med profiler kan du spara och återställa hela din ljudkonfiguration med "
                        "ett klick.\n\n"
                        "── Vad en profil innehåller ──\n"
                        "• EQ-läge (Sonar eller Anpassad)\n"
                        "• Aktiv EQ-förinställning för varje kanal (Spel / Chatt / Mikrofon)\n"
                        "• Värden för makroreglagen (Bas / Röst / Diskant) per kanal\n"
                        "• Rumsligt ljud (på/av, inlevelse, avstånd, högtalarnivåer)\n"
                        "• Kanalvolymer (Spel / Chatt / Media)\n"
                        "• Vilka kanalkort som visas på sidan Hem\n\n"
                        "── Skapa en profil ──\n"
                        "1. Ställ in ljudet som du vill ha det.\n"
                        "2. Klicka på ”＋ Spara aktuella inställningar” i profilfältet på sidan "
                        "Hem.\n"
                        "3. Ge profilen ett namn och välj vad den ska innehålla.\n"
                        "4. Klicka på Spara — profilen visas direkt.\n\n"
                        "── Använda en profil ──\n"
                        "Klicka på en profil i fältet på sidan Hem, eller välj den i menyn i "
                        "systemfältet. Inställningarna verkställs direkt: volymerna ställs in "
                        "omedelbart, EQ- och PipeWire-konfigurationerna skapas på nytt och "
                        "filter-chain startas om i bakgrunden.\n\n"
                        "── Ta bort en profil ──\n"
                        "Högerklicka på en profil → Ta bort.\n\n"
                        "── Typisk användning ──\n"
                        "Skapa en profil ”Spel” (Sonar-EQ, rumsligt ljud på, hög spelvolym) och "
                        "en profil ”Jobb” (anpassad EQ, rumsligt ljud av, balanserade volymer). "
                        "Växla mellan dem med ett klick från systemfältet eller sidan Hem."
                    ),
                },
                {
                    "heading": "Equalizer",
                    "body": (
                        "På sidan Equalizer kan du justera headsetets frekvensgång. Det finns två "
                        "lägen: Anpassad och Sonar.\n\n"
                        "── Läget Anpassad ──\n"
                        "En equalizer med 10 band (31 Hz → 16 kHz). Dra ett reglage uppåt för att "
                        "förstärka och nedåt för att dämpa. Ändringarna skickas direkt till "
                        "enheten. Du kan spara och läsa in förinställningar.\n\n"
                        "── Läget Sonar ──\n"
                        "Växlar till det fullständiga Sonar-EQ-systemet som drivs av PipeWires "
                        "filter-chain (se avsnittet Sonar-EQ nedan)."
                    ),
                },
                {
                    "heading": "Sonar-EQ",
                    "body": (
                        "Sidan Sonar-EQ ger ett fullständigt parametriskt EQ-system i stil med "
                        "SteelSeries Sonar, med en flik per kanal: Spel, Chatt, Media, Aux (när "
                        "den är påslagen), Utgång och Mikrofon.\n\n"
                        "── EQ-kurva ──\n"
                        "Varje kanal har en interaktiv parametrisk EQ med upp till 10 band. "
                        "Klicka på kurvan för att lägga till ett band, dra för att justera "
                        "frekvens och förstärkning och scrolla för att ändra Q (bandbredd).\n\n"
                        "── Förinställningar ──\n"
                        "353 förinställningar för Spel, 9 för Chatt och 14 för Mikrofon, "
                        "importerade från SteelSeries Sonar. Använd sökfältet för att filtrera "
                        "och markera upp till 9 favoriter för snabb åtkomst. En förinställning för "
                        "Mikrofon ställer också in mikrofonens bearbetning (ClearCast, "
                        "brusreducering, brusspärr, kompressor), inte bara dess EQ.\n\n"
                        "── Automatisk förinställning per spel ──\n"
                        "När ”Automatisk förinställning per spel” är på verkställer ASM den "
                        "förinställning för Spel som hör till ett spel så snart det startar — "
                        "spelet hittas via Steam, Lutris, Heroic eller programmets namn — som "
                        "QuickSet i GG. En förinställning du väljer för hand medan spelet körs "
                        "sparas för det spelet, och en avisering talar om det. Menyn i "
                        "systemfältet → ”Förinställning för <game>” låter dig gå tillbaka till "
                        "”Automatisk”, tvinga fram en förinställning eller välja ”Ändra inte”. Av "
                        "som standard; byte av förinställning startar om filter-chain, vilket "
                        "bryter ljudet en kort stund, som i GG.\n\n"
                        "── Utgångsenhet ──\n"
                        "Varje kanal har en enhetsväljare bredvid sin EQ: headsetet eller en annan "
                        "utgång (HDMI, högtalare…). Det är samma val som på kortet på sidan "
                        "Hem.\n\n"
                        "── Makroreglage ──\n"
                        "Tre snabbreglage under kurvan: Bas, Röst (mellanregister) och Diskant, "
                        "vart och ett ±12 dB.\n\n"
                        "── Rumsligt ljud (Spel / Media / Aux) ──\n"
                        "Skickar kanalen genom HeSuVi virtuellt 7.1-surroundljud. Ett spel inställt "
                        "på 5.1 eller 7.1 skickar sina riktiga mitt- och bakkanaler, som placeras "
                        "runt dig. Reglagen Inlevelse (0–12 dB förstärkning) och Avstånd "
                        "(plattreverb) låter dig finjustera effekten.\n"
                        "Precis som i Sonar ritas de virtuella högtalarna runt ditt huvud: klicka "
                        "på en för att höja eller sänka den (−12 till +6 dB) — mitthögtalaren för "
                        "dialog, de bakre högtalarna för fotsteg. ”Återställ högtalarnivåer” "
                        "sätter tillbaka alla till 0 dB.\n"
                        "Menyn ⋮ sparar Inlevelse, Avstånd och högtalarnivåerna för den aktiva "
                        "förinställningen eller för alla förinställningar; en förinställning utan "
                        "egna värden använder de gemensamma. På/av-reglaget är detsamma för alla "
                        "förinställningar.\n"
                        "Hörlurar / Högtalare: Hörlurar placerar högtalarna runt ditt huvud (HRTF). "
                        "Högtalare är för stereohögtalare: ingen hörlursrendering, 7.1 viks ned "
                        "till stereo med dina högtalarnivåer; Inlevelse och Avstånd gäller bara "
                        "Hörlurar.\n"
                        "”Bara för surroundkällor (5.1 / 7.1)” låter stereoljud — musik, video, "
                        "spel i sitt eget hörlursläge — förbli vanlig stereo, och slår på det "
                        "virtuella surroundljudet av sig självt när något spelar i 5.1 eller "
                        "7.1.\n\n"
                        "── CPU och minne i viloläge ──\n"
                        "För att hålla ljudmotorn lätt laddar ASM inte det du inte använder. Att "
                        "stänga av Aux tar bort dess EQ och virtuella surroundljud. Rumsligt ljud "
                        "satt till Av på en kanal laddar ur dess HeSuVi-faltare (stereonedmixen och "
                        "högtalarnivåerna finns kvar). En Sonar-EQ som inte ändrar något (alla band "
                        "på 0 dB, makron och boost på 0, Smart volym av) laddar en enkel "
                        "genomkoppling i stället för overksamma filter; Smart volym förblir aktiv "
                        "med platt EQ.\n"
                        "Att växla rumsligt ljud mellan Av och På, eller flytta en platt EQ från "
                        "platt, startar om ljudmotorn en gång (ett avbrott på ett par sekunder). "
                        "Auto startar aldrig om. Den första starten efter en uppdatering kan göra "
                        "det en gång.\n\n"
                        "── Volymförstärkning ──\n"
                        "Lägger till upp till +12 dB förstärkning i slutet av filterkedjan.\n\n"
                        "── Smart volym ──\n"
                        "Jämnar ut volymskillnader mellan källor med Sonars ljudstyrkemål, med tre "
                        "profiler: Låg / Balanserad / Hög.\n\n"
                        "Alla ändringar verkställs direkt via PipeWires filter-chain "
                        "(biquad-noder)."
                    ),
                },
                {
                    "heading": "Import / export av EQ-förinställningar",
                    "body": (
                        "Med ASM kan du exportera och importera EQ-förinställningar för att dela "
                        "dem med andra eller säkerhetskopiera dem.\n\n"
                        "── Exportera en förinställning ──\n"
                        "Välj en förinställning på sidan Sonar-EQ och klicka på exportknappen (↑ "
                        "eller ”Exportera” i förinställningsmenyn). Exportdialogen öppnas med "
                        "följande alternativ:\n"
                        "• Delningslänk — en kompakt arctis-asm://import?data=…-URL. Kopiera den "
                        "och skicka den till någon som kör ASM; mottagaren kan klistra in den i "
                        "importdialogen och direkt läsa in exakt dina EQ-inställningar.\n"
                        "• Kopiera JSON — kopierar förinställningens rådata till urklipp.\n"
                        "• Spara till fil — sparar förinställningen som en .json-fil på din "
                        "dator.\n"
                        "• Dela med communityn — publicerar förinställningen på communitysajten "
                        "ASM Presets (kräver inloggning med GitHub). En bekräftelseruta visas "
                        "innan den publiceras.\n\n"
                        "── Importera en förinställning ──\n"
                        "Klicka på importknappen (↓ eller ”Importera” i förinställningsmenyn). "
                        "Importdialogen tar emot:\n"
                        "• En arctis-asm://-djuplänk (klistra in från en delningslänk)\n"
                        "• En djuplänk från SteelSeries GG (https://www.steelseries.com/deeplink/…)\n"
                        "• En .json-fil — klicka på ”Bläddra efter fil” för att välja en från "
                        "disken\n"
                        "• Klicka på ”Bläddra i ASM Presets ↗” för att öppna communitysajten och "
                        "importera förinställningar som andra har delat.\n\n"
                        "Importerade förinställningar sparas i "
                        "~/.config/arctis_manager/sonar_presets/ och visas direkt i listan över "
                        "förinställningar."
                    ),
                },
                {
                    "heading": "Communityn ASM Presets",
                    "body": (
                        "På communitysajten ASM Presets kan du bläddra bland, dela och rösta på "
                        "EQ-förinställningar som andra ASM-användare har skapat.\n\n"
                        "Sajt: https://loteran.github.io/asm-presets/\n\n"
                        "── Vad du kan göra ──\n"
                        "• Bläddra bland alla publicerade förinställningar — filtrera på spel, "
                        "kanal eller enhet\n"
                        "• Rösta på förinställningar du gillar (kräver inloggning med GitHub)\n"
                        "• Publicera dina egna förinställningar från exportdialogen i ASM\n"
                        "• Ta bort dina egna förinställningar (syns bara för upphovspersonen)\n"
                        "• Kopiera delningslänken till valfri förinställning\n"
                        "• Importera en förinställning direkt genom att klicka på ”Import in ASM” "
                        "— djuplänken öppnas automatiskt i ASM\n\n"
                        "── Publicera ──\n"
                        "Klicka på ”Dela med communityn” i exportdialogen i ASM. Om du inte är "
                        "inloggad skickas du till GitHub för att logga in och kommer sedan "
                        "automatiskt tillbaka till sidan för att skicka in.\n\n"
                        "Ingen moderering — förinställningar publiceras direkt. Communityn förlitar "
                        "sig på röster för att lyfta fram de bästa."
                    ),
                },
                {
                    "heading": "Mikrofonbearbetning",
                    "body": (
                        "Fliken Mikrofon i Sonar-EQ har funktioner för ljudbearbetning av din "
                        "mikrofon, som verkställs i realtid via PipeWires filter-chain.\n\n"
                        "── ClearCast AI-brusreducering ──\n"
                        "Använder rnnoise (ett neuralt nätverk) för att isolera din röst och ta "
                        "bort bakgrundsljud i realtid. Reglaget justerar känsligheten för "
                        "tröskeln för VAD (Voice Activity Detection, röstaktivitetsdetektering).\n"
                        "Kräver LADSPA-pluginet noise-suppression-for-voice "
                        "(Arch: pacman, Debian/Ubuntu: apt, Fedora/Nobara: COPR — "
                        "se verktygstipset på reglaget för installationskommandon).\n\n"
                        "── Brusreducering ──\n"
                        "• Bakgrund — ett högpassfilter som tar bort lågfrekvent muller "
                        "(fläktar, luftkonditionering). Reglaget justerar brytfrekvensen.\n"
                        "• Anslag — ett högshelf-filter som mjukar upp korta ljud "
                        "(tangentklick, smällar). Reglaget justerar hur mycket som dämpas.\n\n"
                        "── Brusspärr ──\n"
                        "Stänger av ljud under en tröskel i dB — tystar mikrofonen när du inte "
                        "pratar. Tröskeln kan ställas in från -60 till -10 dB. "
                        "I autoläget räknar systemet ut den bästa tröskeln.\n"
                        "Kräver paketet swh-plugins.\n\n"
                        "── Kompressor ──\n"
                        "En volymstabilisator som jämnar ut starka och svaga partier. "
                        "Reglaget styr hur kraftig komprimeringen är (tröskel, kvot och "
                        "utjämningsförstärkning). Bra för att hålla en jämn mikrofonnivå i "
                        "röstchatt.\n"
                        "Kräver paketet swh-plugins.\n\n"
                        "── DeepFilterNet ──\n"
                        "En andra motor för brusreducering, som finns vid sidan av ClearCast. Den "
                        "belastar processorn mer och är bättre på jämnt bakgrundsbrus; ClearCast "
                        "reagerar snabbare. Bara en körs åt gången — välj den som låter bäst med "
                        "din röst och ditt rum.\n\n"
                        "── Vilken mikrofon ──\n"
                        "Som standard följer kedjan headsetets mikrofon. Du kan i stället låta den "
                        "använda en bordsmikrofon, och låta ASM växla mellan de två av sig självt "
                        "— när headsetet kopplas från, när dess mikrofon är avstängd, eller "
                        "båda.\n\n"
                        "Bearbetningskedjans ordning: EQ → Förstärkning → Brusreducering → "
                        "Brusspärr → ClearCast → Kompressor."
                    ),
                },
                {
                    "heading": "ANC / Transparens",
                    "body": (
                        "Med ANC-widgeten på sidan Headset kan du styra den aktiva "
                        "brusreduceringen direkt från gränssnittet.\n\n"
                        "Tre lägen finns:\n"
                        "• Av — brusreduceringen är avstängd\n"
                        "• Transparens — släpper in ljud utifrån (nivån kan justeras 10–100 %)\n"
                        "• ANC — full aktiv brusreducering\n\n"
                        "Ändringar som görs med knapparna på headsetet visas i realtid i "
                        "gränssnittet, och tvärtom."
                    ),
                },
                {
                    "heading": "Händelser",
                    "body": (
                        "Kortet Händelser på sidan Inställningar samlar det som sker automatiskt: när headsetet ansluts "
                        "eller kopplas från, när mikrofonen stängs av, när det inte har använts på ett tag, när du "
                        "tar av det och när du loggar in.\n\n"
                        "Varje händelse är en ruta. Punkten är ifylld när något händer, och rutan säger vad med några "
                        "ord (\"Ljud → Media\", \"Stängs av\"…), eller \"Inget händer\". Klicka på en ruta för att "
                        "öppna den under rutnätet: vad som räknas som händelsen, varje följd i sin helhet och "
                        "inställningarna som ändrar den — flytta ljudet och vart, byta mikrofon, viloläget, "
                        "bärsensorn, starta ASM och hämta nya Sonar-förinställningar vid inloggning. Klicka igen för "
                        "att stänga den. Händelser som ditt headset inte rapporterar (mikrofon av, bärsensor) visas inte. "
                        "Rutan ”används inte” har också ett experimentellt alternativ, ”Låt headsetet somna när inget spelas”: efter det antal minuter du väljer utan något ljud släpper ASM ljudet så att headsetets egen automatiska avstängning kan slå till. Av som standard."
                    ),
                },
                {
                    "heading": "Info om headset / DAC",
                    "body": (
                        "Den här sidan visar teknisk information om den anslutna enheten:\n\n"
                        "• Enhetens namn och modell\n"
                        "• USB Vendor ID och Product ID\n"
                        "• Batterinivå och laddningsstatus\n"
                        "• Status och reglage för ANC / Transparens\n"
                        "• Headsetets egna inställningar, ett kort per grupp, beroende på\n"
                        "  modell: medhörning, mikrofonvolym, volymbegränsare, automatisk\n"
                        "  avstängning, LED-ljusstyrka, den trådlösa sändarens effekt… Var och\n"
                        "  en verkställs på headsetet så fort du ändrar den.\n"
                        "• Nova Elite och Nova Pro Omni: basstationens mikrofon och\n"
                        "  Bluetooth-EQ-förinställningar. Vid start (även Nova Pro Wireless)\n"
                        "  tar ASM de inställningar som basen rapporterar, så en ändring som\n"
                        "  gjorts på basen eller i GG behålls.\n"
                        "• Arctis Pro GameDAC: DAC-förstärkning, linjeutgång och dess\n"
                        "  streammix, skärmens ljusstyrka (testas).\n"
                        "• Nova Pro Wired: linjeutgång och dess streammix, nedtoning av\n"
                        "  skärmen (testas).\n"
                        "• Familjerna Arctis 7 och Arctis 1 Wireless: mikrofonvolym\n"
                        "  (testas).\n"
                        "• Åtkomst till headset (Inställningar): hidraw, standard, låter\n"
                        "  kärnan behålla headsetets gränssnitt; libusb är ASM:s tidigare sätt.\n"
                        "  ASM faller tillbaka på libusb av sig självt om hidraw inte kan öppnas.\n"
                        "  udev-regler som skrevs före 1.7.0 saknar hidraw-raden: dialogrutan\n"
                        "  för installation erbjuder nu att skriva om dem.\n"
                        "• Arctis Nova 5: status läses från donglens egna rapporter, som hämtas\n"
                        "  var 5:e minut i stället för varannan sekund (inget mer knaster).\n"
                        "• Arctis Nova 5X: ChatMix-ratten balanserar Spel och Chatt (vanliga\n"
                        "  Nova 5 har ingen ratt).\n"
                        "• Arctis Nova 5: ljudkälla, 2,4 GHz-dongel eller Bluetooth, och\n"
                        "  den som QuickSwitch-knappen valt (testas).\n"
                        "• Arctis GameBuds: ljudkälla, 2,4 GHz-dongel eller Bluetooth\n"
                        "  (testas).\n"
                        "• Arctis GameBuds: pekgesterna kan ändras (sidan Headset, kortet\n"
                        "  Knappar): 1 och 2 tryck på varje lur, samma 4 gester som i\n"
                        "  SteelSeries GG.\n"
                        "• Arctis Pro Wireless: volymbegränsare, LED för avstängd mikrofon,\n"
                        "  skärmsläckare och dess fördröjning, Bluetooth-alternativ (testas).\n"
                        "• Arctis GameBuds: när laddfodralet är anslutet till den här datorn\n"
                        "  via USB visas dess batteri, laddningsstatus, locket och vilka\n"
                        "  lurar som sitter i det\n\n"
                        "Informationen är användbar vid felsökning eller när du rapporterar "
                        "problem."
                    ),
                },
                {
                    "heading": "DAC — OLED-skärm",
                    "body": (
                        "Sidan DAC finns på enheter med OLED-skärm: Arctis Nova Pro Wireless / X, "
                        "Nova Elite, Nova Pro Omni, Arctis Pro GameDAC och basstationen till "
                        "Arctis Pro Wireless. Den visas bara i sidofältet när enheten har "
                        "upptäckts.\n\n"
                        "── Anpassad skärm ──\n"
                        "Reglaget högst upp växlar mellan DAC:ns ursprungliga visning och det "
                        "anpassade läget. När det anpassade läget är aktivt kan alla element "
                        "nedan ställas in.\n\n"
                        "── DAC-inställningar ──\n"
                        "• Ljusstyrka — styr OLED-skärmens ljusstyrka\n"
                        "• Skärmens tidsgräns — stänger av skärmen efter en stunds inaktivitet\n"
                        "• Rullningshastighet — styr hur snabbt text rullar på skärmen\n\n"
                        "── Skärmelement ──\n"
                        "Välj vilken information som visas på OLED-skärmen och i vilken ordning:\n"
                        "• Tid — visas alltid; justera teckenstorleken (7–30 pt)\n"
                        "• Batteri — visas alltid; justera teckenstorleken\n"
                        "• Profil — visar namnet på den aktiva ljudprofilen\n"
                        "• EQ-förinställning — visar EQ-förinställningen för kanalen du lyssnar "
                        "på (”Media: Bass Boost”). Den följer kanalen som faktiskt spelar; ett "
                        "Discord-samtal tar inte över den från ett spel som körs\n"
                        "• Spelas nu — ”Artist - Titel” från musik- eller videospelaren, "
                        "rullande\n"
                        "• Väder — visar aktuell temperatur\n\n"
                        "Elementen kan sorteras om med knapparna ▲/▼. "
                        "Varje element har en kryssruta för att slå på/av det och en inställning "
                        "för teckenstorlek.\n\n"
                        "── Skärmen av när du är borta ──\n"
                        "När ”Stäng av skärmen när sessionen är låst eller inaktiv” är markerad "
                        "släcks skärmen medan du är borta och tänds igen när du kommer tillbaka "
                        "eller vrider på volym- eller ChatMix-hjulet. Det skyddar OLED-panelen "
                        "mot inbränning.\n\n"
                        "── Väder ──\n"
                        "Skriv in namnet på en stad och klicka på Sök för att koppla din plats. "
                        "Välj °C eller °F. Temperaturen hämtas automatiskt och visas på "
                        "OLED-skärmen."
                    ),
                },
                {
                    "heading": "Clips",
                    "body": (
                        "Clips håller de senaste trettio sekunderna av din skärm i minnet och "
                        "skriver dem till en fil när du ber om det — inget spelas in på disken "
                        "förrän du trycker på Spara, så det ögonblick som är värt att behålla är "
                        "redan inspelat när du bestämmer dig för att det var det.\n\n"
                        "Clips är avstängt från början. Slå på det på sidan Clips; paketen det "
                        "behöver installeras från samma reglage.\n\n"
                        "── Spara ett klipp ──\n"
                        "• Starta aktiverar den rullande bufferten. Spara skriver det den "
                        "innehåller.\n"
                        "• Ett globalt kortkommando sparar utan att du byter fönster. Det är ditt "
                        "skrivbord som äger kopplingen, så kombinationen som visas är den som det "
                        "faktiskt delade ut — ändra den med knappen Ändra…, som öppnar systemets "
                        "egna inställningar för kortkommandon.\n"
                        "• Spela in automatiskt medan ett spel körs aktiverar bufferten när ett "
                        "spel börjar spela ljud och släpper den när spelet är borta. En buffert "
                        "som måste aktiveras för hand aktiveras först efter det ögonblick som var "
                        "värt att behålla.\n\n"
                        "── Vad som finns i filen ──\n"
                        "Varje Sonar-kanal skrivs som ett eget ljudspår: spel, chatt, media och "
                        "mikrofonen hålls isär, så ett klipp kan mixas om i efterhand i stället "
                        "för att låsas till det du råkade höra.\n\n"
                        "── Redigeraren ──\n"
                        "Dubbelklicka på ett klipp för att öppna det. Förhandsvisningen är en "
                        "mixer: alla spår spelas samtidigt med egen nivå och ljud av, och det du "
                        "ställer in är det som exporteras. Dra på tidslinjen för att spola, dra "
                        "det upplysta blocket för att flytta markeringen och dess kanter för att "
                        "ändra storlek. Beskärning och nivåer sparas per klipp, så det arbetet "
                        "går inte längre förlorat när du stänger redigeraren.\n\n"
                        "── Var klippen sparas ──\n"
                        "I din videomapp, under ”ASM Clips”. Ändra det via kugghjulet på sidan "
                        "Clips — Mapp: Ändra…. Klipp som redan spelats in ligger kvar där de är; "
                        "bara nya hamnar i den nya mappen. Standard går tillbaka till "
                        "videomappen."
                    ),
                },
                {
                    "heading": "Skärmdelningsskydd",
                    "body": (
                        "När du delar skärmen följer normalt allt ljud som datorn spelar med. "
                        "Skärmdelningsskyddet håller de kanaler du inte har tillåtit utanför "
                        "strömmen, så att ett privat samtal eller en video i ett annat fönster "
                        "inte når din publik.\n\n"
                        "Det körs som en egen bakgrundstjänst och gör bara något medan något "
                        "faktiskt spelar in din skärm."
                    ),
                },
                {
                    "heading": "Inställningar",
                    "body": (
                        "Sidan Inställningar innehåller ASM:s egna alternativ, i kort. Headsetets "
                        "egna inställningar (medhörning, automatisk avstängning, LED…) finns på "
                        "sidan Headset.\n\n"
                        "Att flytta ljudet när headsetet ansluts eller kopplas från ställs in i "
                        "kortet Händelser på sidan Inställningar.\n\n"
                        "── Allmänna inställningar ──\n"
                        "• Starta vid inloggning — slår på/av autostart av systemfältet via "
                        "systemd. När det är på visas ikonen i systemfältet automatiskt efter "
                        "inloggning.\n"
                        "• Språk — byter gränssnittets språk (EN / FR / ES).\n"
                        "• Överlägg för Chat/Mix — när du vrider på ChatMix-ratten (eller "
                        "använder fältet på sidan Hem) visas ChatMix-fältet en stund längst ned "
                        "på skärmen, ovanför aktivitetsfältet och över spel i helskärm.\n"
                        "• Överlägg för DAC-hjulet — samma sak för volymhjulet på en basstation "
                        "eller GameDAC.\n"
                        "• Ladda ner nya Sonar-förinställningar vid start — ASM hämtar de "
                        "förinställningar som SteelSeries lägger till i GG från sitt eget "
                        "GitHub-förråd. Av: ingen begäran görs, och de förinställningar du redan "
                        "har ligger kvar.\n\n"
                        "── Flera headset ──\n"
                        "När mer än en Arctis är ansluten väljer du vilken ASM ska styra med "
                        "”Föredragen Arctis-enhet” på sidan Headset.\n\n"
                        "── Sök efter uppdateringar ──\n"
                        "Knappen ”Sök efter uppdateringar” längst ned på sidan tvingar fram en "
                        "omedelbar kontroll mot den senaste versionen på GitHub, förbi den vanliga "
                        "cachen på 24 timmar. Om en nyare version finns klickar du på resultatet "
                        "för att öppna uppdateringsdialogen: för installationer via "
                        "pakethanterare (pacman, dnf, apt) visas kommandot och en terminal kan "
                        "öppnas automatiskt; för installationer via pipx/pip laddas wheel-filen "
                        "ned och installeras i programmet.\n"
                        "På en Ubuntu-version som inte längre stöds får PPA:n inga nya versioner och "
                        "\"apt upgrade\" gör ingenting: dialogrutan säger det och erbjuder att uppgradera "
                        "Ubuntu eller installera .deb-filen från den senaste versionen."
                    ),
                },
                {
                    "heading": "Använda ASM utan ett SteelSeries-headset",
                    "body": (
                        "Kanalerna, volymen per kanal, Sonar-equalizern, rumsligt ljud, "
                        "programdirigeringen och Clips pratar aldrig med USB — de arbetar med "
                        "PipeWire-enheter. Bara kommunikationen med headsetet kräver en Arctis: "
                        "batteri, ANC, medhörning, ChatMix, OLED-skärmen.\n\n"
                        "Därför kan ASM köras på vilken utgång som helst. Slå på ”Använd ASM utan "
                        "ett SteelSeries-headset” i Inställningar och välj enheten dina hörlurar "
                        "är anslutna till. En ingångsenhet är valfri — lämna den tom om du bara "
                        "vill spela upp ljud, så sätts ingen kedja för mikrofonen upp.\n\n"
                        "I det här läget är sidorna Headset och DAC tomma i stället för att visa "
                        "reglage som inte skulle göra något.\n\n"
                        "Inget ändras för ett SteelSeries-headset: läget är av som standard, det "
                        "slås aldrig på åt dig, och en ansluten Arctis har alltid företräde."
                    ),
                },
                {
                    "heading": "Systemfältet",
                    "body": (
                        "Ikonen i systemfältet ger snabb åtkomst utan att öppna hela fönstret.\n\n"
                        "• Vänster- eller högerklicka på ikonen för att öppna snabbmenyn.\n"
                        "• Menyn visar headsetets aktuella status (batteri, anslutning).\n"
                        "• Öppna Arctis Sound Manager — tar fram huvudfönstret.\n"
                        "• Profiler och EQ-förinställningar — verkställ en utan att öppna "
                        "fönstret.\n"
                        "• Utgångsdirigering — utgångsenheten för varje kanal.\n"
                        "• Förinställning för <game> — medan ett spel körs, när Automatisk "
                        "förinställning per spel är på.\n"
                        "• Flytta ljudet till headsetet — se avsnittet ovan.\n"
                        "• Avsluta — avslutar programmet helt (systemfältet och tjänsten).\n\n"
                        "── Plasma-widget och statusfält ──\n"
                        "I KDE Plasma 6 visar en widget headsetets strömstatus och batteri, "
                        "reservbatteriet, brusreduceringen och mikrofonen, och öppnar ASM.\n"
                        "På andra skrivbord ger asm-cli status --json samma information till "
                        "Waybar, Polybar eller valfritt skript.\n\n"
                        "Om du stänger huvudfönstret är systemfältet fortfarande aktivt. "
                        "Programmet stängs bara när du väljer Avsluta i menyn i systemfältet."
                    ),
                },
                {
                    "heading": "Surroundljud",
                    "body": (
                        "Arctis Sound Manager har stöd för virtuellt 7.1-surroundljud via PipeWire "
                        "och HeSuVi-kompatibla HRTF-faltningsfilter.\n\n"
                        "── Så fungerar det ──\n"
                        "En virtuell 7.1-sink skapas i PipeWire. Ljud som skickas dit bearbetas "
                        "med HRTF-faltning (HeSuVi) och viks ned till stereo för ditt headset.\n\n"
                        "── Installation ──\n"
                        "Surround ställs in automatiskt under den första installationen "
                        "(asm-setup). En 'Virtual Surround Sink' visas i dina ljudinställningar "
                        "när installationen är klar.\n\n"
                        "── Rumsligt ljud (Sonar) ──\n"
                        "I läget Sonar-EQ kan kanalerna Spel, Media och Aux skickas genom HeSuVi "
                        "med reglaget Rumsligt ljud. Dessa kanaler tar emot 5.1 / 7.1, så ett "
                        "spel inställt på surround skickar sina riktiga mitt- och bakkanaler. "
                        "Reglage för Inlevelse och Avstånd ingår — ingen manuell installation "
                        "behövs.\n\n"
                        "── Högtalare och receivrar ──\n"
                        "En kanal som skickas till en 5.1 / 7.1-receiver eller tv får sina kanaler "
                        "som de är, utan hörlursrendering. Med Rumsligt ljud av på en stereoenhet "
                        "viks surround ned till stereo (mitt och surround på -3 dB) så att "
                        "dialogen i ett 7.1-spel inte försvinner.\n\n"
                        "── HRIR-profil ──\n"
                        "Rullgardinsmenyn HRIR-profil finns på sidan Inställningar. "
                        "Där kan du välja bland 57 inbyggda profiler grupperade efter märke: "
                        "Dolby Atmos, CMSS-3D, SBX Pro Studio, Sennheiser GSX, DTS Headphone:X, "
                        "Windows Sonic, Razer Surround, Out Of Your Head, Waves NX, Flux HEar, "
                        "OpenAL / DirectSound3D, Nahimic, Spatial Sound Card med flera.\n"
                        "När du väljer en profil kopieras WAV-filen och filter-chain startas om "
                        "automatiskt — inga manuella steg behövs. Ditt val sparas mellan "
                        "sessioner.\n\n"
                        "Avancerat: du kan fortfarande manuellt ersätta "
                        "~/.local/share/pipewire/hrir_hesuvi/hrir.wav med valfri HeSuVi-kompatibel "
                        "WAV-fil med 14 kanaler och sedan starta om filter-chain."
                    ),
                },
                {
                    "heading": "Autostart vid inloggning",
                    "body": (
                        "För att starta Arctis Sound Manager automatiskt när du loggar in "
                        "använder du reglaget ”Starta vid inloggning” på sidan Inställningar.\n\n"
                        "När det är på startar ikonen i systemfältet (asm-gui --systray) "
                        "automatiskt vid inloggning via systemd (arctis-gui.service). Tjänsten "
                        "(arctis-manager.service) startas alltid, oavsett detta reglage.\n\n"
                        "Stäng av reglaget för att inaktivera autostart."
                    ),
                },
                {
                    "heading": "Felsökning",
                    "body": (
                        "Enheten upptäcks inte:\n"
                        "• Kontrollera att udev-reglerna är installerade: kör asm-cli udev "
                        "write-rules --reload\n"
                        "• Anslut USB-kabeln igen.\n"
                        "• Kontrollera att tjänsten körs:\n"
                        "  systemd: systemctl --user status arctis-manager.service\n"
                        "  dinit:   dinitctl status arctis-manager\n\n"
                        "Inställningarna verkställs inte:\n"
                        "• Starta om tjänsten:\n"
                        "  systemd: systemctl --user restart arctis-manager.service\n"
                        "  dinit:   dinitctl restart arctis-manager\n\n"
                        "Gränssnittet öppnas inte:\n"
                        "• Kör asm-gui -vvvv i en terminal för att se detaljerade loggar.\n"
                        "• \"libxcb-cursor0 is needed to load the Qt xcb platform plugin\":\n"
                        "  sudo apt install libxcb-cursor0 (Fedora/Arch: xcb-util-cursor).\n"
                        "• Kontrollera att tjänsten körs (se ovan).\n\n"
                        "Ikonen i systemfältet visas inte vid inloggning:\n"
                        "• Slå på ”Starta vid inloggning” i Inställningar, eller kontrollera:\n"
                        "  systemd: systemctl --user status arctis-gui.service\n"
                        "  dinit:   kontrollera ~/.config/autostart/arctis-gui-autostart.desktop\n\n"
                        "Inget ljud / platt ljud och en banderoll om felsäkert läge på sidan "
                        "Sonar:\n"
                        "• Felsäkert läge är ett skyddsnät: om PipeWires ljudfilterkedja\n"
                        "  (filter-chain) kraschar om och om igen inaktiverar ASM EQ:n så att du\n"
                        "  får stabilt (platt) ljud i stället för ständiga avbrott. 7.1-surround\n"
                        "  och Sonar-EQ är avstängda medan det är aktivt.\n"
                        "• När orsaken är borta (oftast en uppdatering av ASM eller PipeWire),\n"
                        "  klicka på ”Aktivera EQ igen” på banderollen: ASM återställer EQ:n och\n"
                        "  startar om filter-chain. Kraschar den igen slås felsäkert läge på igen.\n"
                        "• ASM stänger också av felsäkert läge av sig självt efter ett byte av\n"
                        "  ASM- eller PipeWire-version, så de flesta behöver aldrig knappen.\n\n"
                        "Ljudet försvinner / ”Ljudet svarar inte” på sidan Hem:\n"
                        "• När PipeWire slutar svara startar ASM om ljudeffekttjänsten (filter-chain) efter några\n"
                        "  misslyckade kontroller, därefter WirePlumber vid behov — aldrig PipeWire självt. Den agerar högst\n"
                        "  två gånger i timmen, med 10 minuters paus mellan försöken. Stäng av med auto_repair_audio i\n"
                        "  inställningsfilen (på som standard).\n"
                        "• Vill du göra det själv, klicka på ”Reparera” i banderollen på Hem, eller starta om\n"
                        "  filter-chain / WirePlumber:\n"
                        "  systemctl --user restart filter-chain.service wireplumber.service\n"
                        "• Anslutning, frånkoppling, batteribyte och byte av utgång hanteras en i taget, så de kan inte\n"
                        "  längre hänga ljudservern.\n"
                        "• Vid start rensar ASM motstridiga inställningar (t.ex. reservutgång = själva headsetet) och\n"
                        "  noterar det på Hem, i loggen och i felrapporter.\n\n"
                        "Beteendeövervakning (Inställningar → Avancerat, av som standard):\n"
                        "• Varje ASM-process kontrollerar sin bakgrundsaktivitet en gång per minut: sådant som startas eller\n"
                        "  ansluts när inget pågår, ökande minne / filhandtag / trådar och upprepade loggrader. Fynden stannar i en\n"
                        "  lokal fil (~/.local/state/arctis_manager/watch/); inget skickas.\n"
                        "• ”Show findings” visar dem från de senaste 24 timmarna; i terminalen: asm-cli watch on | off | status | live.\n"
                        "• Felrapporter innehåller alltid ett kort avsnitt ”Behaviour check”, även när övervakningen är av.\n\n"
                        "Rapportera ett problem nu (systemfältet → Underhåll):\n"
                        "• Använd det MEDAN problemet pågår: det fångar vad som spelas just nu och den senaste\n"
                        "  routingloggen, så att rapporten visar det verkliga läget.\n\n"
                        "Hjälp till att kartlägga ditt headset (systemfältet → Underhåll → ”Help map your headset…”):\n"
                        "• En guidad sondering för headset som ASM ännu inte känner till helt. Slå på headsetet, stäng\n"
                        "  alla andra program som använder det (HeadsetControl, OpenRGB…), kör sonderingen och kopiera\n"
                        "  resultatet till GitHub-ärende #331."
                    ),
                },
            ],
    },
    "hu": {
        "title": "Súgó",
        "subtitle": "Arctis Sound Manager — Felhasználói kézikönyv",
        "sections": [
            {
                "heading": "Áttekintés",
                "body": (
                    "Az Arctis Sound Manager egy linuxos alkalmazás SteelSeries Arctis "
                    "fejhallgatók beállításához. USB HID-en keresztül kommunikál az eszközzel, a "
                    "beállításokat pedig grafikus felületen és tálcaikonon teszi elérhetővé.\n\n"
                    "Az alkalmazás egy systemd által kezelt háttérszolgáltatásból (asm-daemon) és "
                    "egy ahhoz D-Buson kapcsolódó grafikus felületből (asm-gui) áll."
                ),
            },
            {
                "heading": "Első lépések",
                "body": (
                    "1. Csatlakoztassa a SteelSeries fejhallgatót vagy DAC-ot USB-n.\n"
                    "2. Indítsa el az alkalmazást az alkalmazásmenüből, vagy futtassa az asm-gui "
                    "parancsot egy terminálban.\n"
                    "3. A tálcaikon automatikusan megjelenik. Kattintson rá a menü megnyitásához.\n"
                    "4. Az első indításkor a főablak azonnal megnyílik. A bezárása nem lépteti ki "
                    "a tálcaikont – az alkalmazás tovább fut a háttérben.\n"
                    "5. Az ablak újbóli megnyitásához kattintson a tálcaikonra → Arctis Sound "
                    "Manager megnyitása, vagy indítsa el újra az asm-guit."
                ),
            },
            {
                "heading": "Kezdőlap",
                "body": (
                    "A Kezdőlap a fejhallgató állapotát (Elérhető / Nem elérhető / Töltés, a "
                    "fejhallgató és a bázisállomásban lévő tartalék akkumulátor töltöttsége) és a "
                    "csatornakeverőt mutatja.\n\n"
                    "── Állapotsor ──\n"
                    "Közvetlenül az állapot alatt egy sor pötty mutatja egy pillantásra, mi "
                    "működik: PipeWire, Hangeffektek (a szűrőlánc), USB (libusb vagy hidraw) és "
                    "Fejhallgató. A részletekért vigye az egérmutatót egy pötty fölé.\n\n"
                    "Ha a hang nem válaszol, megjelenik „A hang nem válaszol” sáv egy „Javítás” "
                    "gombbal: ez újraindítja a hangeffektek szolgáltatását, majd szükség esetén a "
                    "WirePlumbert – magát a PipeWire-t soha. Az ASM ezt néhány sikertelen "
                    "ellenőrzés után magától is megteszi (lásd: Hibaelhárítás). Egy sor azokat a "
                    "beállításokat is említheti, amelyeket az ASM indításkor ellentmondásosnak "
                    "talált és törölt (például ha a tartalék kimenet maga a fejhallgató volt).\n\n"
                    "── Profilsáv ──\n"
                    "Kattintson egy profilra az összes mentett beállítás azonnali "
                    "visszaállításához. Új profil a „＋ Jelenlegi beállítások mentése” gombbal "
                    "hozható létre. (A részleteket lásd lent, a Profilok résznél.)\n\n"
                    "── Csatornakártyák ──\n"
                    "• Mikrofon – az alkalmazások által felvett hang hangereje, a forrásául "
                    "szolgáló mikrofon és az éppen felvevő alkalmazások\n"
                    "• Fő – a fejhallgató saját kimenete. Bázisállomásnál vagy GameDAC-nál a "
                    "„DAC-tárcsa” kijelző mutatja, hol áll a hangerőtárcsa\n"
                    "• Játék – játékok és általános hang (Arctis_Game)\n"
                    "• Chat – beszédalkalmazások: Discord, TeamSpeak… (Arctis_Chat)\n"
                    "• Média – böngészők és videolejátszók, amelyek automatikusan ide kerülnek "
                    "(Arctis_Media)\n"
                    "• Aux – tartalék csatorna, amely bekapcsolásig nem aktív\n"
                    "• Kimenet – külső eszköz: HDMI, hangszórók, másik hangkártya. Az 5.1 / 7.1 "
                    "változatlanul megy át. Ha a Kimenet lapon bekapcsolja a „Közvetlen átvitel "
                    "(EQ nélkül)” lehetőséget, a csatorna minden alkalmazásának hangja "
                    "változatlanul jut el az eszközhöz – a többcsatornás hang többcsatornás marad, "
                    "a Dolby / DTS adatfolyamok pedig bitfolyamként mennek ki. Az ASM a "
                    "HDMI-kártyát a legszélesebb profiljára (7.1) is átkapcsolja, hogy semmi ne "
                    "keveredjen sztereóra; ha a saját profilját szeretné megtartani, kapcsolja ki "
                    "a Beállításokban „A kimeneti eszköz legtöbb csatornájának használata” "
                    "lehetőséget\n"
                    "• DualSense – csak amíg egy DualSense vagy DualSense Edge hangkimenetként "
                    "csatlakozik. Egy csúszka és egy némítás tartozik a hangszórójához (vagy a "
                    "fejhallgató-csatlakozójához, ha van bedugva valami), egy pedig a rezgéséhez. "
                    "Egyes játékok közvetlenül a kontrolleren játszanak le hangokat, a csatornákon "
                    "kívül: ezeket itt halkíthatja le. Az ASM ezeket a hangokat a kontrolleren "
                    "hagyja, alkalmazásokat pedig nem lehet ide húzni. A szintek visszaállnak, "
                    "amikor a kontroller újra csatlakozik\n\n"
                    "Minden kártya mutatja annak az eszköznek a nevét, amelyen szól; kattintson rá "
                    "másik eszköz választásához. A csúszka alatti EQ-választó a csatornához a "
                    "Hangszín oldalon mentett kedvenceket sorolja fel, és azonnal alkalmazza a "
                    "kiválasztottat.\n\n"
                    "── Kártyák megjelenítése és elrejtése ──\n"
                    "A „Csatornák ▾” menü minden kártyát felsorol. Vegye ki a pipát a nem "
                    "használtak mellől: az elrejtés csak az oldalról veszi le a kártyát, a "
                    "csatorna tovább működik. Az Aux be- vagy kikapcsolása viszont magát a "
                    "csatornát hozza létre vagy távolítja el.\n\n"
                    "── ChatMix sáv ──\n"
                    "A Chat és a többi csatorna arányát állítja, ahogy a fejhallgató ChatMix "
                    "tárcsája, amelyet valós időben követ. Az alatta lévő jelölőnégyzetekkel "
                    "választható ki, hogy a Játék, a Média és az Aux közül melyik vegyen részt "
                    "benne. A keverés úgy halkítja a csendesebb oldalt, ahogy a SteelSeries Sonar.\n\n"
                    "── A többi halkítása, ha a Chaten beszélnek ──\n"
                    "Automatikus halkítás, alapértelmezés szerint kikapcsolva: a ChatMix sáv alatt "
                    "kapcsolható be. Amíg valaki beszél a Chat csatornán, a Játék, a Média és az "
                    "Aux elhalkul – enyhén, közepesen vagy erősen –, majd a beszéd vége után egy "
                    "pillanattal finoman visszaáll. A ChatMix mellett működik, így a sáv és a "
                    "tárcsa megtartja a beállított arányt. Csak akkor figyeli a Chatet, amikor egy "
                    "alkalmazás hangot játszik le rajta, és a háttérszolgáltatásban fut, ezért "
                    "bezárt ablakkal és a Steam Játék módjában is működik.\n\n"
                    "── Alkalmazások ──\n"
                    "Minden kártya ikonként mutatja a rajta szóló alkalmazásokat. Az alkalmazás "
                    "nevéhez vigye az egérmutatót az ikon fölé. Áthelyezéshez húzza másik "
                    "kártyára, vagy kattintson rá, és válasszon csatornát. Az egyik csatornán sem "
                    "szereplő alkalmazások az „Egyéb alkalmazások” alatt láthatók. Az ASM "
                    "megjegyzi a választásait, és a következő indításkor visszaállítja őket."
                ),
            },
            {
                "heading": "Hang vissza a fejhallgatóra",
                "body": (
                    "Ha egy alkalmazásnak hirtelen nincs hangja, annak többnyire az az oka, hogy "
                    "nem a fejhallgatón, hanem rossz kimeneti eszközön szól: HDMI-n csatlakozó "
                    "tévén, S/PDIF-kimeneten vagy másik hangkártyán. Ez akkor fordul elő, ha a "
                    "rendszer (a WirePlumber) egy régi kimenetre emlékszik az adott alkalmazásnál.\n\n"
                    "A tálcamenü → „Hang vissza a fejhallgatóra” ezt egy kattintással megoldja. "
                    "Megkeres minden alkalmazást, amely éppen nem Arctis eszközön szól, és "
                    "visszahelyezi az alapértelmezett Arctis kimenetre; egy értesítés jelzi, hány "
                    "alkalmazás került át. A már csatornán lévő alkalmazásokhoz nem nyúl.\n\n"
                    "A csatornák saját kimenetét nem módosítja: ha a Médiát másik eszközre küldte, "
                    "az a választás megmarad. Egy csatorna visszahozásához válassza ki a "
                    "fejhallgatót a csatorna kártyáján.\n\n"
                    "Bármikor nyugodtan rákattinthat: ha minden a helyén van, nem csinál semmit."
                ),
            },
            {
                "heading": "Csatornák vezérlése billentyűvel",
                "body": (
                    "A csatornák hangereje billentyűhöz rendelhető – akár azokhoz a nem használt "
                    "funkcióbillentyűkhöz is, amelyeket egy makrópad tárcsája küld.\n\n"
                    "Az ASM Waylanden nem foglalhat le magának billentyűkombinációt: ez a "
                    "kompozitor dolga, a kiosztásukra szolgáló megoldás pedig nem érhető el minden "
                    "asztali környezetben, és nem is tud egy *konkrét* billentyűt megadni. Ezért a "
                    "művelet egy parancs, a billentyűt pedig az asztali környezet rendeli hozzá – "
                    "ez mindenhol ugyanúgy működik.\n\n"
                    "Ezeket rendelje billentyűkhöz az asztali környezet billentyűzetbeállításaiban:\n"
                    "• asm-cli volume game +5 – öt ponttal hangosabb\n"
                    "• asm-cli volume chat -5 – öt ponttal halkabb\n"
                    "• asm-cli volume media 40 – pontos szint beállítása\n"
                    "• asm-cli volume game mute – lehet unmute vagy toggle is\n"
                    "• asm-cli volume game +5 chat -5 – több csatorna egy billentyűvel\n"
                    "• asm-cli volume --list – a csatornák jelenlegi szintje\n"
                    "• asm-cli preset game \"Counter-Strike 2\" – Sonar-beállításkészlet alkalmazása\n"
                    "• asm-cli route Firefox media – alkalmazás küldése egy csatornára, mentéssel\n"
                    "• asm-cli repair – a hangeffektek és a WirePlumber újraindítása\n\n"
                    "A módosítás közvetlenül a PipeWire-hez megy, így a hozzárendelt billentyű "
                    "akkor is működik, ha ez az ablak nincs nyitva, és az ASM az új szintet "
                    "ugyanúgy megjegyzi, mint a csúszkákét.\n\n"
                    "A némított csatorna ezt a kártyáján is jelzi: a százalék át van húzva, a "
                    "mellette lévő hangszórógomb pedig világít. Kattintson rá, hogy újra hallja a "
                    "csatornát – a billentyűzet némítógombjával vagy a tálca hangerőikonjával "
                    "beállított némítás is itt látszik."
                ),
            },
            {
                "heading": "Eszközváltás billentyűvel",
                "body": (
                    "Egy billentyűvel egy csatorna a lista következő eszközére is átváltható: a "
                    "mikrofon a fejhallgatóról egy asztali mikrofonra, vagy a Játék a "
                    "hangszórókra, miközben a Chat a fejhallgatón marad.\n\n"
                    "Nyissa meg a Beállítások → Általános → Eszközváltó gyorsbillentyűk részt, "
                    "vagy a tálcamenüben az Eszközváltó gyorsbillentyűk pontot. Minden csatornánál "
                    "jelöljön be legalább két eszközt, és állítsa be a sorrendjüket. Minden "
                    "lenyomás a következő csatlakoztatott eszközre vált; a kihúzott eszközök "
                    "kimaradnak, de megtartják a helyüket.\n\n"
                    "Itt kérhet egy billentyűt, és az asztali környezet dönti el, melyiket adja "
                    "meg. Vagy hagyja üresen, és rendelje hozzá a parancsot az asztali környezet "
                    "billentyűzetbeállításaiban:\n"
                    "• asm-cli cycle micro – következő mikrofon\n"
                    "• asm-cli cycle game – használható chat, media, aux és output értékkel is\n\n"
                    "Az ASM-ben kért billentyű addig működik, amíg a tálcaikon fut. A parancshoz "
                    "csak az ASM háttérszolgáltatása kell. Mindkettőhöz Sonar módban kell lennie a "
                    "hangszínszabályzónak."
                ),
            },
            {
                "heading": "Steam Deck: Játék mód (Decky bővítmény)",
                "body": (
                    "Játék módban nincs tálca és nincs ASM-ablak. Ha a Decky Loader telepítve van, "
                    "az Arctis Sound Manager bővítmény a Gyorselérés menübe teszi a csatornák "
                    "hangerejét és némítását, az egyes csatornák Sonar-beállításkészletét, a "
                    "lejátszó alkalmazások csatornáját és egy hangjavító gombot.\n\n"
                    "Telepítés: Decky → Settings → Developer → Install plugin from URL:\n"
                    "https://github.com/loteran/Arctis-Sound-Manager/releases/latest/download/arctis-sound-manager-decky.zip\n\n"
                    "A bővítmény a telepített ASM asm-cli parancsát használja, ezért mindig illik "
                    "a meglévő ASM-verzióhoz."
                ),
            },
            {
                "heading": "Streamer mód",
                "body": (
                    "A Streamer mód egy második, független keverést ad a Játék, a Chat, a Média, "
                    "az Aux és a feldolgozott Mikrofon hangjából, csatornánként külön hangerővel "
                    "és némítással. „<eszköz> Stream Mix” nevű virtuális sztereó forrásként érhető "
                    "el, amelyet az OBS vagy bármely felvevő rögzíthet – mint a SteelSeries Sonar "
                    "Stream módja a GG-ben.\n\n"
                    "── Bekapcsolás ──\n"
                    "A Csatornák oldalon kapcsolja be a Csatornák menü melletti „Streamer mód” "
                    "kapcsolót. Ekkor a Játék, a Chat, a Média, az Aux és a Mikrofon kártyáján a "
                    "hangerőcsúszka alatt megjelenik egy kisebb „Stream” csúszka (0–100) "
                    "némítógombbal. A módosítások azonnal, kimaradás nélkül érvényesülnek. A mód "
                    "be- vagy kikapcsolása egyszer újraindítja a hangláncot, ezért egy rövid "
                    "kimaradás várható, mint beállításkészlet-váltáskor.\n\n"
                    "── Használat OBS-ben ──\n"
                    "Források → + → Hangbemenet-felvétel (Audio Input Capture) → válassza a "
                    "„<eszköz> Stream Mix” elemet. Távolítsa el a külön asztalihang- és "
                    "mikrofonforrásokat, különben a nézők mindent kétszer hallanak.\n\n"
                    "── Mit hallanak a nézők? ──\n"
                    "A stream keverése a saját hangerőbeállításai, valamint a csatornánkénti EQ és "
                    "a térhatású hang előtt készül, így a nézők a tiszta játékhangot hallják, nem "
                    "a fejhallgatóhoz beállított EQ-t vagy HRTF-et. A 7.1-es játékhang megfelelő "
                    "lekeveréssel kerül sztereóra, amely megtartja a középső csatornát (a "
                    "párbeszédeket). A fejhallgató hangerejei és a ChatMix tárcsa nem hatnak a "
                    "stream keverésére, és az sem hat rájuk."
                ),
            },
            {
                "heading": "Profilok",
                "body": (
                    "A profilokkal a teljes hangbeállítás egy kattintással menthető és "
                    "visszaállítható.\n\n"
                    "── Mit tartalmaz egy profil? ──\n"
                    "• EQ mód (Sonar vagy Egyéni)\n"
                    "• Az egyes csatornák aktív EQ-beállításkészlete (Játék / Chat / Mikrofon)\n"
                    "• A makrócsúszkák értéke (Mély / Beszédhang / Magas) csatornánként\n"
                    "• A térhatású hang állapota (bekapcsolás, átélés, távolság, hangszórószintek)\n"
                    "• A csatornák hangereje (Játék / Chat / Média)\n"
                    "• A Kezdőlapon megjelenő csatornakártyák\n\n"
                    "── Profil létrehozása ──\n"
                    "1. Állítsa be a hangot tetszés szerint.\n"
                    "2. Kattintson a „＋ Jelenlegi beállítások mentése” gombra a Kezdőlap "
                    "profilsávján.\n"
                    "3. Adjon nevet a profilnak, és válassza ki, mit tartalmazzon.\n"
                    "4. Kattintson a Mentés gombra – a profil azonnal megjelenik.\n\n"
                    "── Profil alkalmazása ──\n"
                    "Kattintson egy profilra a Kezdőlap sávján, vagy válassza ki a tálcamenüből. A "
                    "beállítások azonnal érvényesülnek: a hangerők rögtön beállnak, az EQ- és "
                    "PipeWire-konfiguráció újragenerálódik, a szűrőlánc pedig a háttérben "
                    "újraindul.\n\n"
                    "── Profil törlése ──\n"
                    "Kattintson jobb gombbal a profilra → Törlés.\n\n"
                    "── Külön profil minden kimenethez ──\n"
                    "Jobb kattintás egy profilra → az „Automatikus használat ezen: <kimenet>” a "
                    "profilt az éppen szóló kimenethez köti (fejhallgató, tévé, hangszórók…); a "
                    "„Használat a profil nélküli kimeneteken” tartalékprofillá teszi. A funkciót "
                    "ugyanebben a menüben kapcsolhatja be („Profilváltás a kimenet változásakor”, "
                    "alapértelmezés szerint kikapcsolva). Ha a kimenet megváltozik, és három "
                    "másodpercig úgy marad, az ASM alkalmazza a hozzá tartozó profilt, és "
                    "értesítést küld – például amikor a fejhallgatót kikapcsolja, és a hang a "
                    "tévére kerül. Az automatikus váltás nem módosítja a csatornák kimeneti "
                    "eszközeit, a DAC képernyőjét és a látható kártyákat, a hangerőket viszont "
                    "visszaállítja, hacsak ezt ki nem kapcsolja a menüben. A kézzel választott "
                    "profil a kimenet következő változásáig marad érvényben, a futó játék pedig "
                    "megtartja a saját Játék-beállításkészletét. Mindez a háttérszolgáltatásban "
                    "fut, akár nyitva van az ablak, akár nem. Terminálból: az asm-cli profile "
                    "felsorolja a profilokat és az aktív kimenetet; az asm-cli profile <név> "
                    "alkalmaz egyet.\n\n"
                    "── Jellemző használat ──\n"
                    "Hozzon létre egy „Játék” profilt (Sonar EQ, bekapcsolt térhatású hang, nagy "
                    "Játék-hangerő) és egy „Munka” profilt (Egyéni EQ, kikapcsolt térhatás, "
                    "kiegyensúlyozott hangerők). A tálcáról vagy a Kezdőlapról egy kattintással "
                    "válthat köztük."
                ),
            },
            {
                "heading": "Hangszín",
                "body": (
                    "A Hangszín oldalon a fejhallgató frekvenciamenete állítható. Két mód közül "
                    "választhat: Egyéni és Sonar.\n\n"
                    "── Egyéni mód ──\n"
                    "10 sávos hangszínszabályzó (31 Hz → 16 kHz). Húzza a csúszkát felfelé a "
                    "kiemeléshez, lefelé a csökkentéshez. A módosítások azonnal az eszközre "
                    "kerülnek. A beállításkészletek menthetők és betölthetők.\n\n"
                    "── Sonar mód ──\n"
                    "Átvált a PipeWire szűrőláncán alapuló teljes Sonar EQ-rendszerre (lásd lent, "
                    "a Sonar EQ résznél)."
                ),
            },
            {
                "heading": "Sonar EQ",
                "body": (
                    "A Sonar EQ oldal a SteelSeries Sonarhoz hasonló, teljes paraméteres "
                    "EQ-rendszert ad, csatornánként külön lappal: Játék, Chat, Média, Aux (ha be "
                    "van kapcsolva), Kimenet és Mikrofon.\n\n"
                    "── EQ-görbe ──\n"
                    "Minden csatornának saját, interaktív paraméteres EQ-ja van, legfeljebb 10 "
                    "sávval. Kattintson a görbére új sáv hozzáadásához, húzással állítsa a "
                    "frekvenciát és az erősítést, görgetéssel pedig a Q-t (sávszélességet).\n\n"
                    "── Beállításkészletek ──\n"
                    "353 Játék-, 9 Chat- és 14 Mikrofon-beállításkészlet a SteelSeries Sonarból. A "
                    "keresősávval szűrhet, és legfeljebb 9 kedvencet jelölhet meg a gyors "
                    "eléréshez. A Mikrofon-beállításkészlet az EQ mellett a mikrofon feldolgozását "
                    "is beállítja (ClearCast, zajcsökkentés, zajkapu, kompresszor).\n\n"
                    "── Automatikus beállításkészlet játékonként ──\n"
                    "Ha az „Automatikus beállításkészlet játékonként” be van kapcsolva, az ASM a "
                    "játék indulásakor azonnal alkalmazza a hozzá illő Játék-beállításkészletet – "
                    "a játékot a Steam, a Lutris, a Heroic vagy a program neve alapján ismeri fel "
                    "–, mint a GG QuickSet funkciója. Ha a játék futása közben kézzel választ "
                    "egyet, az ASM megjegyzi ahhoz a játékhoz, és erről értesítést küld. A "
                    "tálcamenü → „Beállításkészlet ehhez: <játék>” pontjában visszaállhat az "
                    "„Automatikus” értékre, megadhat egy konkrét beállításkészletet, vagy "
                    "választhatja a „Ne változzon” lehetőséget. A háttérszolgáltatásban fut, nem "
                    "az ablakban, ezért tálca nélkül is működik, például a Steam Deck Játék "
                    "módjában. Alapértelmezés szerint ki van kapcsolva; a váltás újraindítja a "
                    "szűrőláncot, ami egy pillanatra megszakítja a hangot, ahogy a GG-ben is.\n\n"
                    "── Kimeneti eszköz ──\n"
                    "Minden csatorna EQ-ja mellett van egy eszközválasztó: a fejhallgató vagy "
                    "másik kimenet (HDMI, hangszórók…). Ez ugyanaz a választás, mint a Kezdőlap "
                    "kártyáján.\n\n"
                    "── Makrócsúszkák ──\n"
                    "Három gyorsbeállító csúszka a görbe alatt: Mély, Beszédhang (középhangok) és "
                    "Magas, mindegyik ±12 dB.\n\n"
                    "── Térhatású hang (Játék / Média / Aux) ──\n"
                    "A csatornát a HeSuVi virtuális 7.1-es térhatásán vezeti át. Az 5.1-re vagy "
                    "7.1-re állított játék a valódi középső és hátsó csatornáit küldi, amelyek a "
                    "hallgató köré kerülnek. A hatás az Átélés (0–12 dB erősítés) és a Távolság "
                    "(lemezzengető) csúszkával finomítható. Minden csatorna megtartja a saját "
                    "beállításait.\n"
                    "Ahogy a Sonarban, a virtuális hangszórók a fej körül láthatók: kattintson "
                    "egyre a hangosításához vagy halkításához (−12 és +6 dB között) – a középsőre "
                    "a párbeszédekhez, a hátsókra a lépések hangjához. A „Hangszórószintek "
                    "visszaállítása” mindet 0 dB-re állítja.\n"
                    "A ⋮ menü az Átélés, a Távolság és a hangszórószintek értékét az aktív vagy az "
                    "összes beállításkészlethez menti; amelyiknek nincs sajátja, az a közöset "
                    "használja. A be- és kikapcsolás minden beállításkészletnél közös.\n"
                    "Fejhallgató / Hangszórók: a Fejhallgató a fej köré helyezi a hangszórókat "
                    "(HRTF). A Hangszórók mód sztereó hangszórókhoz való: nincs fejhallgatós "
                    "feldolgozás, a 7.1 a megadott hangszórószintekkel keveredik sztereóra; az "
                    "Átélés és a Távolság csak Fejhallgató módban érvényes.\n"
                    "A „Csak térhatású forrásokhoz (5.1 / 7.1)” lehetőség a sztereó hangot – "
                    "zenét, videót, saját fejhallgató módot használó játékot – sima sztereóban "
                    "hagyja, és magától bekapcsolja a virtuális térhatást, amíg valami 5.1-ben "
                    "vagy 7.1-ben szól.\n\n"
                    "── Processzor- és memóriahasználat tétlenül ──\n"
                    "Hogy a hangmotor könnyű maradjon, az ASM nem tölti be azt, amit nem használ. "
                    "Az Aux kikapcsolása eltávolítja az EQ-ját és a virtuális térhatását. Ha egy "
                    "csatornán ki van kapcsolva a térhatású hang, a HeSuVi konvolúciója kikerül a "
                    "memóriából (a sztereó lekeverés és a hangszórószintek megmaradnak). Az a "
                    "Sonar EQ, amely semmin sem változtat (minden sáv 0 dB, a makrók és az "
                    "erősítés 0, az Intelligens hangerő kikapcsolva), tétlen szűrők helyett "
                    "egyszerű átvezetést tölt be; az Intelligens hangerő semleges EQ mellett is "
                    "aktív marad.\n"
                    "A térhatású hang Ki és Be közötti váltása, illetve a semleges EQ elállítása "
                    "egyszer újraindítja a hangmotort (néhány másodperces szünet). Az Automatikus "
                    "soha nem indítja újra. Frissítés után az első indításkor ez egyszer "
                    "előfordulhat.\n"
                    "Az ASM rendszeres ellenőrzései (kimenetválasztók, játékfelismerés, a "
                    "háttérszolgáltatás felügyelete) folyamatonként egyetlen, tartósan nyitott "
                    "PulseAudio-kapcsolatot használnak, így a többi hangalkalmazás (Discord) már "
                    "nem látja, hogy az ASM néhány másodpercenként kapcsolódik és lekapcsolódik. A "
                    "médiaútválasztó ugyanígy egyetlen D-Bus-kapcsolatot tart fenn a "
                    "háttérszolgáltatással, nem kapcsolódik újra néhány másodpercenként. A "
                    "háttérszolgáltatás és a médiaútválasztó a PipeWire gráfját is egyetlen tartós "
                    "figyelővel követi az ismételt beolvasás helyett, és csak akkor kérdezi le a "
                    "szűrőláncot a systemdtől/dinittől, ha a gráf hibát mutat.\n\n"
                    "── Hangerőnövelés ──\n"
                    "Legfeljebb +12 dB erősítést ad a szűrőlánc végén.\n\n"
                    "── Intelligens hangerő ──\n"
                    "Kiegyenlíti a források hangerőkülönbségeit a Sonar hangosságcéljai alapján, "
                    "három profillal: Halk / Kiegyensúlyozott / Hangos.\n\n"
                    "Minden módosítás élőben, a PipeWire szűrőláncán (biquad csomópontok) "
                    "érvényesül."
                ),
            },
            {
                "heading": "EQ-beállításkészletek importálása / exportálása",
                "body": (
                    "Az ASM-ben az EQ-beállításkészletek exportálhatók és importálhatók, hogy "
                    "megoszthassa őket másokkal, vagy biztonsági mentést készítsen róluk.\n\n"
                    "── Exportálás ──\n"
                    "A Sonar EQ oldalon válasszon ki egy beállításkészletet, és kattintson az "
                    "exportálás gombra (↑, vagy „Exportálás” a beállításkészlet menüjében). A "
                    "megnyíló ablak lehetőségei:\n"
                    "• Megosztási hivatkozás – rövid arctis-asm://import?data=… cím. Másolja ki, "
                    "és küldje el bárkinek, aki ASM-et használ; az importálás ablakába beillesztve "
                    "azonnal betöltheti a pontos EQ-beállításokat.\n"
                    "• JSON másolása – a beállításkészlet nyers adatait a vágólapra másolja.\n"
                    "• Mentés fájlként – .json fájlként menti a beállításkészletet a számítógépre.\n"
                    "• Megosztás a közösséggel – közzéteszi a beállításkészletet az ASM Presets "
                    "közösségi oldalon (GitHub-bejelentkezés szükséges). Közzététel előtt "
                    "megerősítést kér.\n\n"
                    "── Importálás ──\n"
                    "Kattintson az importálás gombra (↓, vagy „Importálás” a beállításkészlet "
                    "menüjében). Az ablak ezeket fogadja el:\n"
                    "• arctis-asm:// hivatkozás (megosztási hivatkozásból beillesztve)\n"
                    "• SteelSeries GG hivatkozás (https://www.steelseries.com/deeplink/…)\n"
                    "• .json fájl – a „JSON-fájl tallózása…” gombbal választhatja ki a lemezről\n"
                    "• Az „ASM Presets böngészése ↗” gombbal megnyithatja a közösségi oldalt, és "
                    "importálhatja mások megosztott beállításkészleteit.\n\n"
                    "Az importált beállításkészletek a ~/.config/arctis_manager/sonar_presets/ "
                    "mappába kerülnek, és azonnal megjelennek a listában."
                ),
            },
            {
                "heading": "ASM Presets közösség",
                "body": (
                    "Az ASM Presets közösségi oldalon más ASM-felhasználók EQ-beállításkészletei "
                    "között böngészhet, megoszthatja a sajátjait, és szavazhat rájuk.\n\n"
                    "Oldal: https://loteran.github.io/asm-presets/\n\n"
                    "── Mire használható? ──\n"
                    "• A közzétett beállításkészletek böngészése – szűrés játék, csatorna vagy "
                    "eszköz szerint\n"
                    "• Szavazás a tetszetősekre (GitHub-bejelentkezés szükséges)\n"
                    "• Saját beállításkészletek közzététele az ASM exportálás ablakából\n"
                    "• Saját beállításkészletek törlése (csak a szerzőnek látható)\n"
                    "• Bármelyik beállításkészlet megosztási hivatkozásának másolása\n"
                    "• Közvetlen importálás az „Import in ASM” gombbal – ez automatikusan "
                    "megnyitja a hivatkozást az ASM-ben\n\n"
                    "── Közzététel ──\n"
                    "Kattintson a „Megosztás a közösséggel” lehetőségre az ASM exportálás "
                    "ablakában. Ha nincs bejelentkezve, az oldal a GitHubra irányítja a "
                    "hitelesítéshez, majd automatikusan visszatér a beküldéshez.\n\n"
                    "Nincs moderálás – a beállításkészletek azonnal megjelennek. A legjobbakat a "
                    "közösség szavazatai emelik ki."
                ),
            },
            {
                "heading": "Mikrofon feldolgozása",
                "body": (
                    "A Sonar EQ Mikrofon lapján hangfeldolgozási funkciók vannak a mikrofonhoz, "
                    "amelyek valós időben, a PipeWire szűrőláncán érvényesülnek.\n\n"
                    "── ClearCast MI-alapú zajszűrés ──\n"
                    "Az rnnoise (neurális hálózat) segítségével elkülöníti a hangját, és valós "
                    "időben eltávolítja a háttérzajt. A csúszka a beszédérzékelés (VAD) küszöbének "
                    "érzékenységét állítja.\n"
                    "A noise-suppression-for-voice LADSPA bővítmény szükséges hozzá (Arch: pacman, "
                    "Debian/Ubuntu: apt, Fedora/Nobara: COPR – a telepítőparancsok a kapcsoló "
                    "buboréksúgójában láthatók).\n\n"
                    "── Zajcsökkentés ──\n"
                    "• Háttér – felüláteresztő szűrő, amely levágja a mély morajt (ventilátor, "
                    "légkondicionáló). A csúszka a vágási frekvenciát állítja.\n"
                    "• Ütődés – magas polcszűrő, amely tompítja a rövid zajokat (billentyűkopogás, "
                    "koppanás). A csúszka a csillapítás erősségét állítja.\n\n"
                    "── Zajkapu ──\n"
                    "Egy dB-küszöb alatt levágja a hangot – elnémítja a mikrofont, amikor nem "
                    "beszél. A küszöb -60 és -10 dB között állítható. Automatikus módban a "
                    "rendszer számítja ki az optimális küszöböt.\n"
                    "Szükséges hozzá: swh-plugins csomag.\n\n"
                    "── Kompresszor ──\n"
                    "Hangerő-stabilizáló, amely kiegyenlíti a hangos és halk részeket. A csúszka a "
                    "tömörítés erősségét szabályozza (küszöb, arány és kiegyenlítő erősítés). "
                    "Hasznos az egyenletes mikrofonszinthez hangcsevegésben.\n"
                    "Szükséges hozzá: swh-plugins csomag.\n\n"
                    "── DeepFilterNet ──\n"
                    "Második zajszűrő motor a ClearCast mellett. Jobban terheli a processzort, és "
                    "jobb az állandó háttérzajnál; a ClearCast gyorsabban reagál. Egyszerre csak "
                    "az egyik fut – válassza azt, amelyik az Ön hangjával és szobájában jobban "
                    "szól.\n\n"
                    "── Melyik mikrofon? ──\n"
                    "A lánc alapértelmezés szerint a fejhallgató mikrofonját követi. Beállíthat "
                    "helyette asztali mikrofont, és az ASM magától is válthat a kettő között – "
                    "amikor a fejhallgató lecsatlakozik, amikor a mikrofonja némítva van, vagy "
                    "mindkét esetben.\n\n"
                    "A feldolgozás sorrendje: EQ → Hangerőnövelés → Zajcsökkentés → Zajkapu → "
                    "ClearCast → Kompresszor."
                ),
            },
            {
                "heading": "ANC / Áteresztő mód",
                "body": (
                    "A Fejhallgató oldal ANC-vezérlőjével az aktív zajszűrés közvetlenül a "
                    "felületről szabályozható.\n\n"
                    "Három mód érhető el:\n"
                    "• Ki – a zajszűrés ki van kapcsolva\n"
                    "• Áteresztő – beengedi a külső hangokat (10–100% között állítható szint)\n"
                    "• ANC – teljes aktív zajszűrés (a Nova Pro Omnin Alacsony / Közepes / Magas "
                    "erősség)\n\n"
                    "A fejhallgató gombjaival végzett módosítások valós időben megjelennek a "
                    "felületen, és fordítva."
                ),
            },
            {
                "heading": "Bal / jobb hangerő",
                "body": (
                    "Ha a két fülével eltérően hall: a Fejhallgató oldal Általános kártyájának "
                    "alján kapcsolja be a „Külön hangerő balra és jobbra” lehetőséget, és állítsa "
                    "be mindkét oldalt a fő hangerő százalékában. Alapértelmezés szerint ki van "
                    "kapcsolva; a fő hangerőcsúszka megtartja az arányt. Arra a hangra vonatkozik, "
                    "amelyet ez a számítógép játszik le a fejhallgatón, a más eszközről érkező "
                    "Bluetooth-hangra nem."
                ),
            },
            {
                "heading": "Események",
                "body": (
                    "A Beállítások oldal Események kártyája összegyűjti, mi történik "
                    "automatikusan: amikor a fejhallgató csatlakozik vagy lecsatlakozik, amikor a "
                    "mikrofonja némítva van, amikor egy ideje nem használta, amikor leveszi, és "
                    "amikor bejelentkezik.\n\n"
                    "Minden esemény egy csempe. A pötty akkor telített, ha történik valami, a "
                    "csempe pedig néhány szóban megmondja, mi („Hang → Média”, „Kikapcsol”…), vagy "
                    "azt írja: „Nem történik semmi”. Kattintson egy csempére, és a rács alatt "
                    "megnyílik a részletezése: mi számít eseménynek, mi minden történik, és mely "
                    "beállítások módosítják – a hang áthelyezése és a célja, a mikrofonváltás, az "
                    "automatikus kikapcsolás, a viselésérzékelés, az ASM indítása és az új "
                    "Sonar-beállításkészletek letöltése bejelentkezéskor. Újabb kattintással "
                    "bezárható. Azok az események, amelyeket a fejhallgató nem tud jelezni "
                    "(némítás, viselésérzékelés), nem jelennek meg. Ha lecsatlakozásnál be van "
                    "kapcsolva a hang áthelyezése, a hang mindig valódi kimenetre kerül: ha a "
                    "kiválasztott eszköz nem található (például egy tévé, amelynek HDMI-kimenete "
                    "kikapcsolva „HDMI 0”, bekapcsolva pedig a tévé nevét viseli), az ASM az "
                    "eszközhöz legutóbb társított kimenetet használja, majd a Kimenet csatorna "
                    "eszközét, végül a legjobb másik kimenetet – soha nem egy korábbi "
                    "alapértelmezettet. A választás megmarad, az állapotsor pedig jelzi, hogy "
                    "semminek sem felel meg. Ugyanez érvényes, ha az ASM vagy a PipeWire már "
                    "kikapcsolt fejhallgatóval indul el. A használaton kívüli állapot csempéjén "
                    "van egy kísérleti lehetőség is: „A fejhallgató alhat, ha nem szól semmi”. A "
                    "megadott számú, hang nélkül eltelt perc után az ASM elengedi a hangot, hogy a "
                    "fejhallgató saját automatikus kikapcsolása életbe léphessen. Alapértelmezés "
                    "szerint ki van kapcsolva."
                ),
            },
            {
                "heading": "Fejhallgató / DAC adatai",
                "body": (
                    "Ez az oldal a csatlakoztatott eszköz műszaki adatait mutatja:\n\n"
                    "• Az eszköz neve és típusa\n"
                    "• USB-gyártóazonosító és -termékazonosító\n"
                    "• Akkumulátor töltöttsége és töltési állapota\n"
                    "• Az ANC / Áteresztő mód állapota és vezérlői\n"
                    "• A fejhallgató saját beállításai csoportonként egy kártyán, a típustól "
                    "függően: önhang, mikrofon hangereje, hangerőkorlátozó, automatikus "
                    "kikapcsolás, LED fényereje, vezeték nélküli adóteljesítmény… Mindegyik "
                    "azonnal érvényesül a fejhallgatón, amint módosítja.\n"
                    "• Nova Elite és Nova Pro Omni: a bázisállomás mikrofon- és "
                    "Bluetooth-EQ-beállításai. Indításkor (a Nova Pro Wireless esetében is) az ASM "
                    "átveszi a bázisállomás által jelentett beállításokat, így a bázison vagy a "
                    "GG-ben végzett módosítás megmarad.\n"
                    "• Arctis Pro GameDAC: DAC-erősítés, vonalkimenet és annak stream-keverése, "
                    "képernyő fényereje (tesztelés alatt).\n"
                    "• Nova Pro Wired: vonalkimenet és annak stream-keverése, képernyő "
                    "elhalványítása (tesztelés alatt).\n"
                    "• Arctis 7 és Arctis 1 Wireless család: mikrofon hangereje (tesztelés alatt).\n"
                    "• Fejhallgató elérése (Beállítások): az alapértelmezett hidraw meghagyja a "
                    "rendszermagnak a fejhallgató interfészeit; a libusb az ASM korábbi módszere. "
                    "Ha a hidraw nem nyitható meg, az ASM magától visszavált a libusbre. Az 1.7.0 "
                    "előtt írt udev-szabályokban nincs hidraw-sor: a beállítási ablak most "
                    "felajánlja az újraírásukat.\n"
                    "• Arctis 1 Xbox, Arctis 7 (2018/2019) és Arctis 9 Linux 7.3+ rendszeren: a "
                    "hid-steelseries-arctis rendszermag-illesztőprogram már 3 másodpercenként "
                    "lekérdezi az akkumulátort. Hidraw esetén az ASM ezeket a válaszokat olvassa "
                    "ahelyett, hogy újra kérdezne (feleannyi USB-forgalom), és csak akkor kérdez "
                    "maga, ha 10 másodpercig nem érkezik válasz. Ha az illesztőprogram tiltólistán "
                    "van, a hidraw nem nyitható meg, és az ASM a libusbt használja.\n"
                    "• Arctis Nova 5: az állapot az adapter saját jelentéseiből származik, a "
                    "lekérdezés 2 másodperc helyett 5 percenként történik (nincs több recsegés).\n"
                    "• Arctis Nova 5X: a ChatMix tárcsa a Játék és a Chat arányát állítja (a sima "
                    "Nova 5-ön nincs tárcsa).\n"
                    "• Arctis Nova 5: hangforrás – 2,4 GHz-es adapter vagy Bluetooth –, valamint a "
                    "QuickSwitch gombbal választott forrás (tesztelés alatt).\n"
                    "• Arctis GameBuds: hangforrás, 2,4 GHz-es adapter vagy Bluetooth (tesztelés "
                    "alatt).\n"
                    "• Arctis GameBuds: az érintési gesztusok átállíthatók (Fejhallgató oldal, "
                    "Gombok kártya): 1 és 2 koppintás mindkét fülhallgatón, ugyanaz a 4 gesztus, "
                    "mint a SteelSeries GG-ben.\n"
                    "• Arctis Pro Wireless: hangerőkorlátozó, némított mikrofon LED-je, "
                    "képernyővédő és késleltetése, Bluetooth-beállítások (tesztelés alatt).\n"
                    "• Arctis GameBuds: amíg a töltőtok USB-n ehhez a számítógéphez csatlakozik, "
                    "látható a töltöttsége, a töltési állapota, a fedele és az, hogy melyik "
                    "fülhallgató van benne\n\n"
                    "Ezek az adatok hibaelhárításhoz és hibajelentéshez hasznosak."
                ),
            },
            {
                "heading": "DAC – OLED-kijelző",
                "body": (
                    "A DAC oldal az OLED-képernyős eszközöknél érhető el: Arctis Nova Pro Wireless "
                    "/ X, Nova Elite, Nova Pro Omni, Arctis Pro GameDAC és az Arctis Pro Wireless "
                    "bázisállomása. Az oldalsávon csak akkor jelenik meg, ha az eszköz csatlakozik.\n\n"
                    "── Egyéni kijelző ──\n"
                    "A felső kapcsoló a DAC eredeti kijelzője és az egyéni mód között vált. Az "
                    "egyéni mód bekapcsolásakor az alábbi elemek mind beállíthatók.\n\n"
                    "── DAC beállításai ──\n"
                    "• Fényerő – az OLED-képernyő fényereje\n"
                    "• Képernyő kikapcsolása – tétlenség után kikapcsolja a képernyőt\n"
                    "• Görgetési sebesség – milyen gyorsan gördül a szöveg a kijelzőn\n\n"
                    "── Megjelenített elemek ──\n"
                    "Válassza ki, milyen adatok jelenjenek meg az OLED-képernyőn, és milyen "
                    "sorrendben:\n"
                    "• Idő – mindig látható; a betűméret állítható (7–30 pt)\n"
                    "• Akkumulátor – mindig látható; a betűméret állítható\n"
                    "• Profil – az aktív hangprofil neve\n"
                    "• EQ-beállításkészlet – annak a csatornának az EQ-beállításkészlete, amelyet "
                    "éppen hallgat („Média: Basszuskiemelés”). A ténylegesen szóló csatornát "
                    "követi; egy Discord-hívás nem veszi át a helyét egy futó játéktól\n"
                    "• Most szól – a zene- vagy videolejátszó „Előadó - Cím” adata, görgetve\n"
                    "• Tartalék akkumulátor – a bázisállomásban töltődő akkumulátor (Nova Pro "
                    "Wireless, Nova Pro Omni, Nova Elite). A „--” azt jelenti, hogy a hely üres, "
                    "vagy az akkumulátor lemerült: a bázis a kettőt egyformán jelzi\n"
                    "• ANC mód – Be / Ki / Áteresztés, rejtve, amíg a fejhallgató ki van kapcsolva\n"
                    "• Időjárás – az aktuális hőmérséklet. Ha a város el van rejtve, a tartalék "
                    "akkumulátor és az ANC mód mellé kerül, ha elfér\n\n"
                    "Az elemek sorrendje a ▲/▼ gombokkal módosítható. Minden elemhez tartozik egy "
                    "be- és kikapcsoló jelölőnégyzet és egy betűméret-beállítás.\n\n"
                    "── Képernyő ki, amíg távol van ──\n"
                    "Ha a „Képernyő kikapcsolása zárolt vagy tétlen munkamenet alatt” be van "
                    "jelölve, a képernyő elsötétül, amíg távol van, és újra világít, amikor "
                    "visszatér, vagy elforgatja a hangerő- vagy ChatMix tárcsát. Ez védi az "
                    "OLED-panelt a beégéstől.\n\n"
                    "── Időjárás ──\n"
                    "A tartózkodási hely beállításához írja be a város nevét, és kattintson a "
                    "Keresés gombra. Válasszon a °C és a °F közül. Az ASM automatikusan lekéri a "
                    "hőmérsékletet, és megjeleníti az OLED-képernyőn."
                ),
            },
            {
                "heading": "Klipek",
                "body": (
                    "A Klipek a képernyő utolsó harminc másodpercét tartja a memóriában, és "
                    "kérésre fájlba írja – a Mentés gombig semmi sem kerül a lemezre, így mire "
                    "eldönti, hogy egy pillanat megőrzésre érdemes, az már rögzítve van.\n\n"
                    "A Klipek alapértelmezés szerint ki van kapcsolva. A Klipek oldalon "
                    "kapcsolhatja be; ugyanez a kapcsoló telepíti a szükséges csomagokat.\n\n"
                    "── Klip mentése ──\n"
                    "• Az indítás elkezdi a folyamatos pufferelést. A mentés kiírja, ami a "
                    "pufferben van.\n"
                    "• Globális gyorsbillentyűvel ablakváltás nélkül is menthet. A hozzárendelés "
                    "az asztali környezeté, így az itt látható kombináció az, amelyet ténylegesen "
                    "megadott – a Módosítás… gomb megnyitja a rendszer saját "
                    "gyorsbillentyű-beállításait.\n"
                    "• Az „Automatikus rögzítés, amíg egy játék fut” akkor indítja a pufferelést, "
                    "amikor egy játék hangot kezd lejátszani, és akkor állítja le, amikor a játék "
                    "bezárul. A kézzel indított pufferelés mindig csak a megőrzésre érdemes "
                    "pillanat után indul.\n\n"
                    "── Mi van a fájlban? ──\n"
                    "Minden Sonar-csatorna külön hangsávra kerül: a játék, a chat, a média és a "
                    "mikrofon külön marad, így a klip utólag újrakeverhető, és nem csak az marad "
                    "meg, amit éppen hallott.\n\n"
                    "── A szerkesztő ──\n"
                    "Kattintson duplán egy klipre a megnyitásához. Az előnézet egy keverő: minden "
                    "sáv egyszerre szól, saját szinttel és némítással, és pontosan az "
                    "exportálódik, amit beállít. Az idővonalon húzva tekerhet, a kiemelt blokkot "
                    "húzva a kijelölés mozgatható, a széleinél átméretezhető. A vágás és a szintek "
                    "klipenként mentődnek, így a szerkesztő bezárásakor ez a munka már nem vész el.\n\n"
                    "── Hova kerülnek a klipek? ──\n"
                    "A videómappába, az „ASM Clips” alá. A Klipek oldal fogaskerekénél módosítható "
                    "– Mappa: Módosítás…. A már rögzített klipek a helyükön maradnak; csak az újak "
                    "kerülnek az új mappába. Az Alapértelmezett gomb visszaállítja a videómappát."
                ),
            },
            {
                "heading": "Stream-védelem",
                "body": (
                    "Képernyőmegosztáskor általában minden hang továbbmegy, amit a gép lejátszik. "
                    "A Stream-védelem távol tartja a megosztástól azokat a csatornákat, amelyeket "
                    "nem engedélyezett, így egy magánbeszélgetés vagy egy másik ablakban futó "
                    "videó nem jut el a közönséghez.\n\n"
                    "Saját háttérszolgáltatásként fut, és csak akkor avatkozik be, amikor valami "
                    "ténylegesen rögzíti a képernyőt."
                ),
            },
            {
                "heading": "Beállítások",
                "body": (
                    "A Beállítások oldal az ASM saját lehetőségeit tartalmazza, kártyákra bontva. "
                    "A fejhallgató saját beállításai (önhang, automatikus kikapcsolás, LED-ek…) a "
                    "Fejhallgató oldalon vannak.\n\n"
                    "A hang áthelyezése a fejhallgató csatlakozásakor vagy lecsatlakozásakor a "
                    "Beállítások oldal Események kártyáján állítható be.\n\n"
                    "── Általános beállítások ──\n"
                    "• Indítás bejelentkezéskor – a tálcaikon automatikus indítását kapcsolja be "
                    "vagy ki a systemden keresztül. Bekapcsolva a tálcaikon bejelentkezés után "
                    "automatikusan megjelenik.\n"
                    "• Nyelv – a felület nyelvének váltása.\n"
                    "• ChatMix kijelzése a képernyőn – a ChatMix tárcsa (vagy a Kezdőlap sávja) "
                    "állításakor a képernyő alján egy pillanatra megjelenik a ChatMix sáv, a tálca "
                    "fölött és a teljes képernyős játékok előtt.\n"
                    "• DAC-tárcsa kijelzése a képernyőn – ugyanez a bázisállomás vagy a GameDAC "
                    "hangerőtárcsájához.\n"
                    "• Új Sonar-beállításkészletek letöltése indításkor – az ASM a saját "
                    "GitHub-tárolójából tölti le azokat a beállításkészleteket, amelyeket a "
                    "SteelSeries a GG-hez ad. Kikapcsolva nem küld kérést, a meglévő "
                    "beállításkészletek pedig megmaradnak.\n\n"
                    "── Több fejhallgató ──\n"
                    "Ha egynél több Arctis csatlakozik, a Fejhallgató oldal „Előnyben részesített "
                    "Arctis eszköz” beállításával választhatja ki, melyiket kezelje az ASM.\n\n"
                    "── Frissítések keresése ──\n"
                    "Az oldal alján lévő „Frissítések keresése” gomb azonnal ellenőrzi a legújabb "
                    "GitHub-kiadást, a szokásos 24 órás gyorsítótár megkerülésével. Ha van újabb "
                    "verzió, kattintson az eredmény feliratára a frissítési ablak megnyitásához: "
                    "csomagkezelős telepítésnél (pacman, dnf, apt) megmutatja a parancsot, és "
                    "automatikusan terminált is nyithat; pipx/pip telepítésnél az alkalmazáson "
                    "belül letölti és telepíti a wheel csomagot.\n"
                    "Az Ubuntu által már nem támogatott kiadásokon a PPA nem kap új verziókat, "
                    "ezért az „apt upgrade” semmit sem csinál: az ablak ilyenkor ezt jelzi, és "
                    "felajánlja az Ubuntu frissítését vagy a legújabb kiadás .deb csomagjának "
                    "telepítését."
                ),
            },
            {
                "heading": "Az ASM használata SteelSeries fejhallgató nélkül",
                "body": (
                    "A csatornák, a csatornánkénti hangerő, a Sonar hangszínszabályzó, a térhatású "
                    "hang, az alkalmazások útválasztása és a Klipek soha nem kommunikálnak az "
                    "USB-vel – PipeWire-eszközökkel dolgoznak. Arctis csak a fejhallgatóval "
                    "folytatott kommunikációhoz kell: akkumulátor, ANC, önhang, ChatMix, "
                    "OLED-képernyő.\n\n"
                    "Az ASM tehát bármilyen kimenettel használható. A Beállításokban kapcsolja be "
                    "„Az ASM használata SteelSeries fejhallgató nélkül” lehetőséget, és válassza "
                    "ki azt az eszközt, amelyhez a fejhallgató csatlakozik. A bemeneti eszköz nem "
                    "kötelező – hagyja üresen, ha csak lejátszani szeretne, ilyenkor nem jön létre "
                    "mikrofonlánc.\n\n"
                    "Ebben a módban a Fejhallgató és a DAC oldal üresen jelenik meg, nem mutat "
                    "hatástalan vezérlőket.\n\n"
                    "SteelSeries fejhallgatónál semmi sem változik: a mód alapértelmezés szerint "
                    "ki van kapcsolva, magától soha nem kapcsol be, és a csatlakoztatott Arctis "
                    "mindig elsőbbséget élvez."
                ),
            },
            {
                "heading": "Rendszertálca",
                "body": (
                    "A tálcaikon gyors elérést ad a teljes ablak megnyitása nélkül.\n\n"
                    "• A helyi menü megnyitásához kattintson az ikonra bal vagy jobb gombbal.\n"
                    "• A menü a fejhallgató jelenlegi állapotát mutatja (akkumulátor, kapcsolat).\n"
                    "• Ha az egérmutatót az ikon fölé viszi, megjelenik a töltöttség és a ChatMix "
                    "aránya (pl. ChatMix: Játék 100% · Chat 60%), semmit sem kell megnyitnia.\n"
                    "• Arctis Sound Manager megnyitása – előtérbe hozza a főablakot.\n"
                    "• Profilok és EQ-beállításkészletek – alkalmazás az ablak megnyitása nélkül.\n"
                    "• Kimenetek útválasztása – az egyes csatornák kimeneti eszköze.\n"
                    "• Beállításkészlet ehhez: <játék> – játék futása közben, ha az „Automatikus "
                    "beállításkészlet játékonként” be van kapcsolva.\n"
                    "• Hang vissza a fejhallgatóra – lásd a fenti részt.\n"
                    "• Kilépés – teljesen bezárja az alkalmazást (a tálcaikont és a "
                    "háttérszolgáltatást).\n\n"
                    "── Plasma-widget és állapotsávok ──\n"
                    "KDE Plasma 6-on egy widget mutatja a fejhallgató állapotát és töltöttségét, a "
                    "tartalék akkumulátort, a zajszűrést, a mikrofont és a ChatMix arányát, és "
                    "megnyitja az ASM-et.\n"
                    "Máshol az asm-cli status --json ugyanezeket az adatokat adja a Waybarnak, a "
                    "Polybarnak vagy bármilyen szkriptnek.\n\n"
                    "A főablak bezárása után a tálcaikon aktív marad. Az alkalmazás csak akkor áll "
                    "le, ha a tálcamenüben a Kilépés pontot választja."
                ),
            },
            {
                "heading": "Térhatású hang",
                "body": (
                    "Az Arctis Sound Manager a PipeWire és HeSuVi-kompatibilis HRTF-konvolúciós "
                    "szűrők segítségével támogatja a virtuális 7.1-es térhatású hangot.\n\n"
                    "── Hogyan működik? ──\n"
                    "A PipeWire-ben létrejön egy virtuális 7.1-es kimenet. Az ide irányított "
                    "hangot a HRTF-konvolúció (HeSuVi) dolgozza fel, majd sztereóra keveri a "
                    "fejhallgatóhoz.\n\n"
                    "── Beállítás ──\n"
                    "A térhatás a kezdeti beállításkor (asm-setup) automatikusan konfigurálódik. A "
                    "beállítás után megjelenik egy „Virtual Surround Sink” a hangbeállításokban.\n\n"
                    "── Térhatású hang (Sonar) ──\n"
                    "Sonar EQ módban a Játék, a Média és az Aux csatorna a Térhatású hang "
                    "kapcsolóval a HeSuVin vezethető át. Ezek a csatornák 5.1-es / 7.1-es hangot "
                    "fogadnak, így a térhatásra állított játék a valódi középső és hátsó "
                    "csatornáit küldi. Az Átélés és a Távolság vezérlője is elérhető – kézi "
                    "beállítás nem szükséges.\n\n"
                    "── Hangszórók és erősítők ──\n"
                    "Az 5.1-es / 7.1-es erősítőre vagy tévére küldött csatorna változatlanul, "
                    "fejhallgatós feldolgozás nélkül szól. Ha sztereó eszközön a térhatású hang ki "
                    "van kapcsolva, a térhatás sztereóra keveredik (a középső és a térhatású "
                    "csatornák -3 dB-lel), így egy 7.1-es játék párbeszédei nem vesznek el.\n\n"
                    "── HRIR-profil ──\n"
                    "A HRIR-profil legördülő listája a Beállítások oldalon található. 57 "
                    "beépített, márkánként csoportosított profil közül választhat: Dolby Atmos, "
                    "CMSS-3D, SBX Pro Studio, Sennheiser GSX, DTS Headphone:X, Windows Sonic, "
                    "Razer Surround, Out Of Your Head, Waves NX, Flux HEar, OpenAL / "
                    "DirectSound3D, Nahimic, Spatial Sound Card és mások.\n"
                    "A profil kiválasztásakor az ASM automatikusan átmásolja a WAV-fájlt, és "
                    "újraindítja a szűrőláncot – kézi lépés nem szükséges. A választás a következő "
                    "munkamenetekben is megmarad.\n\n"
                    "Haladóknak: a ~/.local/share/pipewire/hrir_hesuvi/hrir.wav továbbra is "
                    "kicserélhető kézzel bármilyen 14 csatornás, HeSuVi-kompatibilis WAV-fájlra; "
                    "ezután indítsa újra a szűrőláncot."
                ),
            },
            {
                "heading": "Automatikus indítás bejelentkezéskor",
                "body": (
                    "Ha szeretné, hogy az Arctis Sound Manager bejelentkezéskor automatikusan "
                    "elinduljon, használja a Beállítások oldal „Indítás bejelentkezéskor” "
                    "kapcsolóját.\n\n"
                    "Bekapcsolva a tálcaikon (asm-gui --systray) bejelentkezéskor automatikusan "
                    "elindul a systemden keresztül (arctis-gui.service). A háttérszolgáltatás "
                    "(arctis-manager.service) ettől a kapcsolótól függetlenül mindig elindul.\n\n"
                    "Az automatikus indítás megszüntetéséhez kapcsolja ki a kapcsolót."
                ),
            },
            {
                "heading": "Hibaelhárítás",
                "body": (
                    "Az eszköz nem található:\n"
                    "• Ellenőrizze, hogy telepítve vannak-e az udev-szabályok: futtassa az asm-cli "
                    "udev write-rules --reload parancsot\n"
                    "• Csatlakoztassa újra az USB-kábelt.\n"
                    "• Ellenőrizze, hogy fut-e a háttérszolgáltatás:\n"
                    "  systemd: systemctl --user status arctis-manager.service\n"
                    "  dinit:   dinitctl status arctis-manager\n\n"
                    "A beállítások nem érvényesülnek:\n"
                    "• Indítsa újra a háttérszolgáltatást:\n"
                    "  systemd: systemctl --user restart arctis-manager.service\n"
                    "  dinit:   dinitctl restart arctis-manager\n\n"
                    "A grafikus felület nem nyílik meg:\n"
                    "• A részletes naplóhoz futtassa az asm-gui -vvvv parancsot egy terminálban.\n"
                    "• „libxcb-cursor0 is needed to load the Qt xcb platform plugin”:\n"
                    "  sudo apt install libxcb-cursor0 (Fedora/Arch: xcb-util-cursor).\n"
                    "• Ellenőrizze, hogy fut-e a háttérszolgáltatás (lásd fent).\n\n"
                    "A tálcaikon nem jelenik meg bejelentkezéskor:\n"
                    "• Kapcsolja be az „Indítás bejelentkezéskor” lehetőséget a Beállításokban, "
                    "vagy ellenőrizze:\n"
                    "  systemd: systemctl --user status arctis-gui.service\n"
                    "  dinit:   ellenőrizze ezt: ~/.config/autostart/arctis-gui-autostart.desktop\n\n"
                    "Nincs hang / semleges a hang, és „A biztonsági mód be van kapcsolva” sáv "
                    "látszik a Sonar oldalon:\n"
                    "• A biztonsági mód védőháló: ha a PipeWire szűrőlánca ismétlődően összeomlik, "
                    "az ASM kikapcsolja az EQ-t, hogy az állandó megszakadások helyett stabil "
                    "(semleges) hang maradjon. Amíg aktív, a 7.1-es térhatás és a Sonar EQ ki van "
                    "kapcsolva.\n"
                    "• Ha a hiba oka megszűnt (többnyire egy ASM- vagy PipeWire-frissítéssel), "
                    "kattintson a sáv „EQ újbóli bekapcsolása” gombjára: az ASM visszaállítja az "
                    "EQ-konfigurációt, és újraindítja a szűrőláncot. Ha továbbra is összeomlik, a "
                    "biztonsági mód automatikusan újra bekapcsol.\n"
                    "• Az ASM verzióváltás (ASM vagy PipeWire) után magától is kikapcsolja a "
                    "biztonsági módot, így a legtöbb felhasználónak soha nem kell a gomb.\n\n"
                    "A hang leáll / „A hang nem válaszol” a Kezdőlapon:\n"
                    "• Ha a PipeWire nem válaszol, az ASM néhány sikertelen ellenőrzés után "
                    "újraindítja a hangeffektek szolgáltatását (szűrőlánc), majd szükség esetén a "
                    "WirePlumbert – magát a PipeWire-t soha. Óránként legfeljebb kétszer avatkozik "
                    "be, a próbálkozások között 10 perc szünettel. A beállításfájl "
                    "auto_repair_audio értékével kapcsolható ki (alapértelmezés szerint be van "
                    "kapcsolva).\n"
                    "• Ha saját maga szeretné elvégezni, kattintson a Kezdőlap sávján a „Javítás” "
                    "gombra, vagy indítsa újra a szűrőláncot / a WirePlumbert:\n"
                    "  systemctl --user restart filter-chain.service wireplumber.service\n"
                    "• A csatlakozást, a lecsatlakozást, az akkumulátorcserét és a kimenetváltást "
                    "az ASM egyenként kezeli, így ezek már nem akaszthatják meg a hangkiszolgálót.\n"
                    "• Indításkor az ASM törli az ellentmondásos beállításokat (pl. ha a tartalék "
                    "kimenet maga a fejhallgató); ezt jelzi a Kezdőlapon, a naplóban és a "
                    "hibajelentésekben.\n\n"
                    "Működésfigyelő (Beállítások → Speciális, alapértelmezés szerint kikapcsolva):\n"
                    "• Minden ASM-folyamat percenként egyszer ellenőrzi a saját "
                    "háttértevékenységét: mi indult el vagy kapcsolódott, amikor semmi sem "
                    "történt, nő-e a memória, a fájlleírók vagy a szálak száma, ismétlődnek-e "
                    "naplósorok. Az eredmények helyi fájlban maradnak "
                    "(~/.local/state/arctis_manager/watch/); az ASM semmit sem küld el.\n"
                    "• Az „Eredmények megjelenítése” az utolsó 24 óráét sorolja fel; terminálból: "
                    "asm-cli watch on | off | status | live.\n"
                    "• A hibajelentések mindig tartalmaznak egy rövid „Behaviour check” részt, "
                    "akkor is, ha a figyelő ki van kapcsolva.\n\n"
                    "Probléma jelentése most (tálca → Karbantartás):\n"
                    "• AKKOR használja, amikor a probléma éppen fennáll: rögzíti, mi szól abban a "
                    "pillanatban, valamint a friss útválasztási naplót, így a jelentés a tényleges "
                    "állapotot mutatja.\n\n"
                    "Segítsen feltérképezni a fejhallgatót (tálca → Karbantartás → „Segítsen "
                    "feltérképezni a fejhallgatót…”):\n"
                    "• Vezetett vizsgálat olyan fejhallgatókhoz, amelyeket az ASM még nem ismer "
                    "teljesen. Kapcsolja be a fejhallgatót, zárjon be minden más programot, amely "
                    "használja (HeadsetControl, OpenRGB…), futtassa a vizsgálatot, majd másolja az "
                    "eredményt a GitHub 331-es hibajegyébe."
                ),
            },
        ],
    },
}

# ── Styles ─────────────────────────────────────────────────────────────────────


_HEADING_STYLE = (
    f"color: {TEXT_PRIMARY}; font-size: 14pt; font-weight: bold; "
    "background: transparent; padding: 0;"
)

_BODY_STYLE = (
    f"color: {TEXT_SECONDARY}; font-size: 11pt; background: transparent; "
    "padding: 0; line-height: 1.5;"
)


# ── HelpPage ───────────────────────────────────────────────────────────────────

class HelpPage(QWidget):
    _current_lang: str = "en"

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setStyleSheet(f"background-color: {BG_MAIN};")

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # ── Header (title + lang selector) — fixed, outside scroll ──────────
        # Painted from the active theme in apply_theme(); the module-level
        # BG_MAIN is the default theme's and left a grey band on any other.
        header_widget = QWidget()
        self._header_widget = header_widget
        header_layout = QVBoxLayout(header_widget)
        header_layout.setContentsMargins(36, 28, 36, 0)
        header_layout.setSpacing(6)

        title_row = QHBoxLayout()
        title_row.setSpacing(16)

        self._title_label = SectionTitle("Help")
        title_row.addWidget(self._title_label, stretch=1)

        # Report a bug button
        _BTN = (
            "QPushButton {{ background-color: {bg}; color: {fg}; border: none; "
            "border-radius: 6px; padding: 6px 14px; font-size: 9pt; }}"
            "QPushButton:hover {{ background-color: {hover}; }}"
        )
        report_btn = QPushButton(I18n.translate('ui', 'report_bug'))
        report_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._report_btn, self._report_btn_qss = report_btn, _BTN
        report_btn.clicked.connect(lambda: ReportBugDialog(parent=self).exec())
        title_row.addWidget(report_btn)
        header_layout.addLayout(title_row)

        self._subtitle_label = QLabel("Arctis Sound Manager — User Manual")
        self._subtitle_label.setStyleSheet(
            f"color: {TEXT_SECONDARY}; font-size: 11pt; background: transparent;"
        )
        header_layout.addWidget(self._subtitle_label)
        header_layout.addSpacing(16)

        outer.addWidget(header_widget)

        divider = DividerLine()
        outer.addWidget(divider)

        # ── Scrollable content area ──────────────────────────────────────────
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setStyleSheet(
            f"QScrollArea {{ background-color: {BG_MAIN}; border: none; }}"
        )

        self._content_widget = QWidget()
        self._content_widget.setObjectName("helpContent")
        self._content_layout = QVBoxLayout(self._content_widget)
        self._content_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self._content_layout.setContentsMargins(36, 24, 36, 36)
        self._content_layout.setSpacing(0)

        scroll.setWidget(self._content_widget)
        outer.addWidget(scroll, stretch=1)

        # apply_theme() builds the sections; building them here first as well
        # made every page build lay the whole manual out twice.
        self._current_lang = I18n.current_lang()
        I18n.on_language_changed(lambda: self._set_language(I18n.current_lang()))

        # Apply the currently-active theme on first paint.
        self.apply_theme()

    # ── Theme propagation ─────────────────────────────────────────────────────

    def apply_theme(self, t=None) -> None:
        """Restyle the help page for the current active theme."""
        self.setStyleSheet(f"background-color: {_theme.c('BG_MAIN')};")

        self._header_widget.setStyleSheet(f"background-color: {_theme.c('BG_MAIN')};")
        self._report_btn.setStyleSheet(self._report_btn_qss.format(
            bg=_theme.c('BG_BUTTON'), fg=_theme.c('TEXT_PRIMARY'), hover=_theme.c('BG_BUTTON_HOVER')))
        self._title_label.apply_theme()
        self._subtitle_label.setStyleSheet(
            f"color: {_theme.c('TEXT_SECONDARY')}; font-size: 11pt; background: transparent;"
        )
        # One stylesheet for all section cards, matched by object name. Each
        # card, heading, divider and body used to get its own setStyleSheet:
        # ~200 separate parses, most of this page's build time.
        self._content_widget.setStyleSheet(f"""
            QWidget#helpContent {{ background-color: {_theme.c('BG_MAIN')}; }}
            QWidget#helpCard {{
                background-color: {_theme.c('BG_CARD')}; border-radius: 10px;
                border: 1px solid {_theme.c('BORDER')};
            }}
            QLabel#helpHeading {{
                color: {_theme.c('TEXT_PRIMARY')}; font-size: 14pt; font-weight: bold;
                background: transparent; padding: 0; border: none;
            }}
            QWidget#helpSep {{ background-color: {_theme.c('BORDER')}; border: none; }}
            QLabel#helpBody {{
                color: {_theme.c('TEXT_SECONDARY')}; font-size: 11pt;
                background: transparent; padding: 0; border: none;
            }}
        """)

        # Rebuild the content section cards with the new theme colors
        self._set_language(self._current_lang)

    # ── Language switching ─────────────────────────────────────────────────

    def _set_language(self, lang: str) -> None:
        lang = lang if lang in HELP_CONTENT else 'en'
        self._current_lang = lang
        data = HELP_CONTENT[lang]

        # Update header labels
        self._title_label.setText(data["title"])
        self._subtitle_label.setText(data["subtitle"])

        # Rebuild content
        self._clear_content()
        for section in data["sections"]:
            self._add_section(section["heading"], section["body"])

    def _clear_content(self) -> None:
        while self._content_layout.count():
            item = self._content_layout.takeAt(0)
            if item.widget():
                # Hidden now: deleteLater() only runs on the next event-loop
                # pass, and until then the old cards drew under the new ones.
                item.widget().hide()
                item.widget().deleteLater()

    def _add_section(self, heading: str, body: str) -> None:
        # Section card — uses active-theme colors so apply_theme rebuilds correctly
        accent_link = _theme.c("ACCENT")
        card = QWidget()
        card.setObjectName("helpCard")
        card.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(20, 16, 20, 16)
        card_layout.setSpacing(8)

        h_label = QLabel(heading)
        h_label.setObjectName("helpHeading")
        card_layout.addWidget(h_label)

        sep = QWidget()
        sep.setFixedHeight(1)
        sep.setObjectName("helpSep")
        sep.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        card_layout.addWidget(sep)

        import re as _re
        html_body = _re.sub(
            r'(https?://[^\s]+)',
            rf'<a href="\1" style="color: {accent_link};">\1</a>',
            body.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\n", "<br>"),
        )
        b_label = QLabel(html_body)
        b_label.setWordWrap(True)
        b_label.setObjectName("helpBody")
        b_label.setTextFormat(Qt.TextFormat.RichText)
        b_label.setOpenExternalLinks(True)
        b_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextBrowserInteraction
        )
        b_label.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        card_layout.addWidget(b_label)

        self._content_layout.addWidget(card)
        self._content_layout.addSpacing(12)
