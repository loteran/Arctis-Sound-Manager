# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""Screen + multi-track audio capture feeding a rolling clip buffer.

The GStreamer/portal half of the clip feature. It keeps a live capture running
and hands encoded frames to :mod:`clip_buffer`, so that "save the last N
seconds" is answered from memory rather than by starting a recording after the
fact — the moment worth clipping has always already happened.

GStreamer and PyGObject are an optional dependency: ASM works exactly as before
without them, and only the clip feature is unavailable. Nothing here is
imported at ASM start-up for that reason.

Four things about this pipeline were established by measurement on real
hardware, and each of them fails in a way that points somewhere else:

* **The portal session must last as long as the capture.** It is bound to the
  D-Bus client that created it; drop that and the node id stays valid-looking
  while its stream is dead. pipewiresrc then reports "target not found". It
  must also be closed once the capture is over — see ScreenCastPortal.close().
  Releasing the reference is not closing it, and the compositor draws a
  recording indicator for every session still open.
* **Downstream caps must be concrete.** With an ANY-caps sink, pipewiresrc has
  no format to offer, connects with "no format given", and the core rejects it
  as — again — "target not found", a message about the target for what is
  really an empty format list.
* **Never connect without a target.** With autoconnect and no path,
  pipewiresrc binds whatever source it finds first; on a machine with a
  capture card that means silently recording the webcam instead of the game.
* **The frame never needs to leave the GPU.** nvh264enc accepts GLMemory
  directly, so glupload → glcolorconvert → encoder avoids a full-resolution
  copy per frame.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from arctis_sound_manager.clip_buffer import NANOSECONDS, ClipBuffer, Frame

log = logging.getLogger(__name__)

CONFIG_DIR = Path.home() / ".config" / "arctis_manager"
TOKEN_FILE = CONFIG_DIR / "clip_screencast_token.json"
# The clip folder is resolved per save, not frozen here: it follows the
# user's localised video directory (issue #192). clip_library is import-
# cheap (json/shutil/subprocess), which matters because this module is
# imported at ASM start-up.
from arctis_sound_manager.clip_library import clip_dir
from arctis_sound_manager.pw_utils import CLIP_STREAM_PREFIX

# How long a portal request may wait for its Response — long enough for a
# person to find the window in the picker, short enough that a dismissed
# picker does not hold the capture start (and the page's start guard) for
# the rest of the session.
PORTAL_RESPONSE_TIMEOUT_S = 120

PORTAL = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
SCREENCAST = "org.freedesktop.portal.ScreenCast"

# Encoders in preference order: (element, extra props, needs GL upload).
# The GL forms keep the frame on the GPU; x264enc is the portable last resort
# and the only one that costs real CPU. openh264enc is available on Fedora
# (fedora-cisco-openh264 repo) as a fallback when x264enc is not installed.
ENCODERS = [
    ("nvh264enc", "preset=low-latency-hq gop-size={gop} bitrate={kbps}", True),
    ("vah264enc", "key-int-max={gop} bitrate={kbps}", False),
    ("vah264lpenc", "key-int-max={gop} bitrate={kbps}", False),
    ("x264enc", "speed-preset=veryfast tune=zerolatency key-int-max={gop} bitrate={kbps}", False),
    ("openh264enc", "key-int-max={gop} bitrate={kbps}", False),
]

# Apps that play audio but are never what a clip is about, as the *words* their
# stream names are built from. Matching whole names was the mistake: PulseAudio
# reports "Google Chrome", not "chrome", and "OBS Studio", not "obs" — so an
# exact-membership test passed both straight through and clips came out labelled
# after the browser the user happened to have open.
_NOT_A_GAME = {
    "firefox", "chromium", "chrome", "brave", "vivaldi", "librewolf", "epiphany",
    "discord", "vesktop", "armcord", "spotify", "vlc", "mpv", "telegram",
    "speech-dispatcher", "obs", "asm-gui", "plasmashell", "kdeconnect", "zapzap",
    # Video and music players. Watching a saved clip is the likeliest moment
    # for one to be playing, and one routed to the Game channel would arm the
    # capture and put the portal picker over the clip being watched.
    "haruna", "celluloid", "totem", "smplayer", "dragon", "dragonplayer",
    "elisa", "audacious", "strawberry", "clementine", "rhythmbox",
    # The Steam client itself — its store, library and overlay make sound too.
    "steam", "steamwebhelper",
    # Remote-desktop clients: they play the other machine's sound, and one
    # routed to the Game channel is no game.
    "rustdesk", "anydesk", "teamviewer", "remmina", "krdc",
    # Names that only mean anything as a phrase. "webrtc" and "voiceengine" are
    # each too generic to block on their own; together they are what every
    # Chromium tab calls its audio stream.
    "webrtc voiceengine",
    # The rest of the desktop's own noise, which is never the subject of a clip.
    "asm", "arctis", "notification", "notifications", "canberra", "libcanberra",
    "kded", "kded6", "kwin", "kwin_wayland", "xdg-desktop-portal",
}


def _is_not_a_game(name: str) -> bool:
    """Whether *name* is one of the apps a clip is never about.

    Split into words first, then tested word by word, because the names that
    reach the audio graph are display names: "Google Chrome", "OBS Studio",
    "Brave Browser", "WEBRTC_VoiceEngine". A whole-string test only ever caught
    the bare binary name, which is the one form users do not see.

    Word matching rather than a plain substring so a game is not blocked for
    containing a blocked word inside a longer one — "Chromatic" is not Chrome.
    Multi-word entries are matched against the normalised name as a phrase.
    """
    words = [w for w in "".join(
        c if c.isalnum() else " " for c in name.lower()).split() if w]
    if not words:
        return True
    normalised = " ".join(words)
    for blocked in _NOT_A_GAME:
        if " " in blocked or "-" in blocked:
            if blocked.replace("-", " ") in normalised:
                return True
        elif blocked in words:
            return True
    return False

# The Game channel, by the node names a stream can be sitting on: the virtual
# sink when the Sonar EQ is off, its filter-chain input when it is on.
_GAME_SINK_NAMES = ("Arctis_Game", "effect_input.sonar-game-eq")

# Capture rates offered, and the one used unless asked otherwise.
#
# 60 when the frames are encoded on the graphics card. The default was 30,
# reasoned as "a ceiling the compositor rarely reaches" — but it was reached,
# and under it a game running between 30 and 60 came out at 17-22 fps with
# frames held for 100 ms at a time, while the editor can always bring a clip
# down at export and can never bring one up. On a GPU encoder the higher
# ceiling costs next to nothing; the bitrate is fixed, so neither do the
# buffer or the file grow.
#
# 30 on the CPU encoders (x264, openh264), where every frame is real work at
# 1440p and a game is already competing for the same cores. Either default
# applies only until a rate is chosen by hand.
FPS_CHOICES = (15, 30, 60)
DEFAULT_FPS = 60
CPU_DEFAULT_FPS = 30
_GPU_ENCODERS = frozenset({"nvh264enc", "vah264enc", "vah264lpenc"})

SONAR_MONITORS = [
    ("game", "Arctis_Game.monitor"),
    ("chat", "Arctis_Chat.monitor"),
    ("media", "Arctis_Media.monitor"),
]

# What is recorded when no Sonar channel exists: the system output, once.
# PulseAudio's own alias for "the default sink's monitor", so it follows the
# default rather than naming a device that may be gone by the next login.
NO_SONAR_TRACKS = [("game", "@DEFAULT_MONITOR@")]

# The output of ASM's microphone chain (Micro EQ + noise suppression) — what
# every application hears as "the microphone" while the daemon runs.
PROCESSED_MIC_SOURCE = "effect_output.sonar-micro-eq"

# What each capture stream calls itself on the PipeWire graph. Left to
# pulsesrc, all of them were "python / Record Stream": four identical
# entries in the mixer, and — worse — one identity to WirePlumber, which
# remembers a stream's last target under `application.name` and re-applies
# it. One stream ending up on Arctis_Game while the Sonar sinks were being
# recreated taught it "python → Arctis_Game", and from then on the chat and
# media tracks were byte-for-byte copies of game: Discord and music never
# reached a clip again. A distinct application.id per track gives each its
# own memory, and state.restore-target=false keeps that memory from ever
# overriding the device we asked for (the loopbacks opt out the same way).
#
# The node.name prefix is what ASM's own media router keys on to leave these
# alone: its capture pass moves any stream it finds reading a monitor onto
# the Game monitor (#225), which is right for Steam's recorder and exactly
# wrong for a recorder that reads each channel on purpose.
CAPTURE_CLIENT_NAME = "Arctis Sound Manager"
CAPTURE_APP_ID = "com.github.loteran.arctis-sound-manager.clip"


def capture_stream_properties(track: str) -> str:
    """The pulsesrc `stream-properties` structure for one audio track."""
    return (f"props,application.id=(string){CAPTURE_APP_ID}.{track},"
            f"node.name=(string){CLIP_STREAM_PREFIX}{track},"
            f"state.restore-target=(string)false")


class ClipCaptureUnavailable(RuntimeError):
    """Raised when the machine cannot support clip capture at all."""


def announce_clip(path: Path, seconds: float, game: str | None = None) -> None:
    """Say a clip was taken, with a sound and a desktop notification.

    A shortcut pressed mid-game gives no other feedback: the window is not on
    screen, the log is not either, and the only way to know whether it worked
    is to alt-tab and look in a folder — by which point the moment is gone and
    the user has pressed it three more times. Both channels are best-effort;
    neither is worth failing a save over.
    """
    import subprocess

    title = "Clip saved"
    body = f"{seconds:.0f}s · {game}" if game else f"{seconds:.0f}s"

    try:
        subprocess.Popen(
            ["notify-send", "--app-name=Arctis Sound Manager",
             "--icon=media-record", "--expire-time=4000",
             title, f"{body}\n{path.name}"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as exc:
        log.debug("no desktop notification: %s", exc)

    # A concrete file first, not a sound-theme id. canberra-gtk-play exits 0
    # whether or not the theme actually contains "screen-capture", so asking for
    # an id gives a success that plays nothing — which is how the shortcut ended
    # up silent while appearing to work.
    for path_candidate in (
        "/usr/share/sounds/freedesktop/stereo/camera-shutter.oga",
        "/usr/share/sounds/freedesktop/stereo/screen-capture.oga",
        "/usr/share/sounds/freedesktop/stereo/message.oga",
    ):
        if not Path(path_candidate).exists():
            continue
        for player in ("paplay", "pw-play", "canberra-gtk-play"):
            argv = ([player, "-f", path_candidate] if player == "canberra-gtk-play"
                    else [player, path_candidate])
            try:
                subprocess.Popen(argv, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
                return
            except OSError:
                continue
    log.debug("no sound player or cue file available for the clip cue")


def _track_title(track: str) -> str:
    """The channel name as a person reads it: ``google_chrome`` → Google Chrome."""
    return track.replace("_", " ").title()


def _finish_matroska(path: Path, order: list[str], frames: dict) -> None:
    """Name every audio track, and leave exactly one flagged as the default.

    Both are things matroskamux will not do from an appsrc branch, and both are
    fixed in the one remux this already ran for the default flag — a stream
    copy, ~50 ms on a 30 s clip, so naming the tracks costs nothing on top.

    **The names.** matroskamux takes titles from stream tags, which appsrc does
    not carry, so every track was written as a bare "Audio". ASM itself was fine
    — it writes the channel names into a sidecar and reads them back — but the
    clip was only self-describing inside ASM. Opened in mpv or VLC, or handed to
    anyone else, a five-channel clip offered five tracks called Audio, and
    finding the microphone meant playing each one. The sidecar stays: it also
    carries the game and the duration, and it survives a player that drops
    unknown tags on a re-encode.

    **The default flag.** Matroska's FlagDefault is 1 when it is not written,
    and matroskamux never writes it — so a clip carrying five channels tells
    every player that all five are the default. The player then picks by its own
    tie-break, and since most channels in a normal session are empty (nothing is
    routed to Chat, the microphone is muted), what it usually picks is silence.
    The clip looks like it recorded no audio when two of its tracks are
    perfectly loud, which is exactly the report this fixes.

    Which track to keep is decided by how many encoded bytes it holds. Opus
    compresses silence to almost nothing — in the reported clip the three empty
    channels came to ~15 kB each while the two real ones were 30 kB and 151 kB
    — so the answer is already sitting in the buffer and costs nothing. It
    beats picking the first channel, which is the Game channel and is empty for
    anyone playing through the headset directly.

    Any failure leaves the original file exactly as it was — a clip with
    unnamed tracks and an awkward default flag is worth far more than no clip.
    """
    import subprocess

    ffmpeg = shutil.which("ffmpeg")
    audio = [t for t in order if t != "video"]
    if ffmpeg is None or not audio:
        return

    argv = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(path),
            "-map", "0", "-c", "copy"]
    for index, track in enumerate(audio):
        argv += [f"-metadata:s:a:{index}", f"title={_track_title(track)}"]

    # One default only matters when there is a choice to get wrong.
    loudest = None
    if len(audio) > 1:
        loudest = max(range(len(audio)),
                      key=lambda i: sum(len(f.payload) for f in frames[audio[i]]))
        argv += ["-disposition:a", "0", f"-disposition:a:{loudest}", "default"]

    temp = path.with_name(path.name + ".tagged.mkv")
    argv.append(str(temp))
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=60)
        if result.returncode != 0 or not temp.exists() or temp.stat().st_size == 0:
            log.debug("could not name the clip's tracks: %s",
                      (result.stderr or "").strip()[:200])
            temp.unlink(missing_ok=True)
            return
        temp.replace(path)
        log.info("clip tracks: %s%s", ", ".join(_track_title(t) for t in audio),
                 f" (default: {_track_title(audio[loudest])})"
                 if loudest is not None else "")
    except (OSError, subprocess.SubprocessError) as exc:
        log.debug("could not name the clip's tracks: %s", exc)
        temp.unlink(missing_ok=True)


def _require_gst():
    """Import GStreamer, turning a missing optional dependency into a clear error."""
    try:
        import gi
        gi.require_version("Gst", "1.0")
        from gi.repository import Gio, GLib, Gst  # noqa: F401
    except (ImportError, ValueError) as exc:
        raise ClipCaptureUnavailable(
            "Clip capture needs PyGObject and GStreamer "
            "(python-gobject, gst-plugins-base/good/bad, gst-plugin-pipewire)."
        ) from exc
    return Gio, GLib, Gst


# Runtimes a game is launched through. A process living under one of these is
# a game far more reliably than one that merely fails a blocklist test — which
# is why these are checked first, and why the feature is not limited to titles
# anyone thought to list.
_GAME_RUNTIME_HINTS = (
    "steamapps", "proton", "wine", "lutris", "heroic", "bottles",
    "/steam/", "gamescope", "vkd3d", "dxvk",
)


def _process_cmdline(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            return fh.read().replace(b"\0", b" ").decode("utf-8", "replace").lower()
    except OSError:
        return ""


def _process_environ(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/environ", "rb") as fh:
            return fh.read().replace(b"\0", b"\n").decode("utf-8", "replace").lower()
    except OSError:
        return ""       # not ours to read; only a hint is lost


def process_environ_dict(pid: int) -> dict[str, str]:
    """A process's environment as a case-preserving ``{name: value}`` map.

    ``_process_environ`` lowercases everything for substring hints; launcher
    variables (``SteamAppId``, ``GAME_NAME``) need their exact spelling.
    Empty when the process is not ours to read or has gone away.
    """
    try:
        with open(f"/proc/{pid}/environ", "rb") as fh:
            raw = fh.read()
    except OSError:
        return {}
    env: dict[str, str] = {}
    for item in raw.split(b"\0"):
        key, sep, value = item.partition(b"=")
        if sep and key:
            env[key.decode("utf-8", "replace")] = value.decode("utf-8", "replace")
    return env


# PulseAudio's "no sink": a stream that exists but is connected to nothing.
_PA_INVALID_INDEX = 0xFFFFFFFF


def _is_audible(si) -> bool:
    """Whether a stream is actually delivering audio somewhere.

    Corked streams and streams with no sink are apps that opened a playback
    connection and are not using it — a slicer, a launcher, a paused player.
    They used to count, and the capture armed itself (picker and all) for a
    3D-printing app that had never made a sound.
    """
    if getattr(si, "corked", False):
        return False
    return getattr(si, "sink", _PA_INVALID_INDEX) != _PA_INVALID_INDEX


def detect_game(strict: bool = False) -> str | None:
    """Name the app a clip is most likely about, for labelling it.

    Thin wrapper over :func:`detect_game_process`, which carries the full
    description of the detection rules; only the name is returned here.
    """
    found = detect_game_process(strict)
    return found[0] if found else None


def _client_props(pulse, si) -> dict:
    """The proplist of the client that opened stream *si*, or {}."""
    index = getattr(si, "client", None)
    if index is None or index == 0xFFFFFFFF:
        return {}
    try:
        return pulse.client_info(index).proplist or {}
    except Exception:  # noqa: BLE001 — client gone between the two calls
        return {}


def detect_game_process(strict: bool = True) -> tuple[str, int | None] | None:
    """Name the app a clip is most likely about, for labelling it.

    With ``strict`` only the positive rules answer — a stream the user put on
    the Game channel, or one running under a game runtime. The last-resort
    guess ("a playback stream that is not obviously not a game") is fine for
    naming a clip, where a wrong word costs nothing, and wrong for arming the
    capture, where it costs a portal picker in the user's face for whatever
    unlisted app happened to open an audio stream.

    This is a *name for the clip*, not the screen being captured. What is on
    screen was chosen in the portal picker and Wayland never tells us what it
    was — so anything built on this must say "Game", never "Recording": a user
    who picked their OBS window and read "Recording: Google Chrome" has been
    told the capture is pointed somewhere it is not.

    Wayland forbids enumerating other apps' windows, so the screen cannot say
    what is on it. The audio graph can, and ASM already watches it.

    The first question asked is the one only this app can answer: *which stream
    did the user put on the Game channel?* That is a routing decision they made
    themselves (or that video_router made for them), and it beats every
    heuristic — no list to maintain, and it is right by construction. It is also
    what kept mislabelling clips: with a browser playing and a game running,
    name-based detection picked whichever stream came first and wrote
    "WEBRTC_VoiceEngine" onto a Genshin clip.

    Identification is then positive first and negative second. A blocklist alone
    ("anything that is not a browser is a game") only works for titles someone
    remembered to exclude, and mislabels every unlisted app — so a stream whose
    process runs under Steam, Proton, Wine, Lutris, Heroic, Bottles or gamescope
    is taken as the game outright, whatever it is called. Only when nothing
    matches does the blocklist decide, which keeps ordinary native games working
    without needing to be known in advance.
    """
    try:
        import pulsectl
    except ImportError:
        return None

    def label(si) -> str:
        name = (si.proplist.get("application.name")
                or si.proplist.get("application.process.binary") or "")
        return name.removesuffix(".exe").strip()

    try:
        from arctis_sound_manager import shared_pulse
        with shared_pulse.connection() as pulse:

            def pid_of(si) -> int | None:
                # Some streams carry no process id of their own — Black Myth:
                # Wukong's, under Proton — while the client that opened them
                # does. Without it there is no SteamAppId to read, the game is
                # known only by its binary ("b1"), and no per-game preset
                # matches it while it sits on the Game channel (#328).
                for props in (si.proplist, _client_props(pulse, si)):
                    try:
                        return int(props.get("application.process.id", ""))
                    except (TypeError, ValueError):
                        continue
                return None

            streams = [si for si in pulse.sink_input_list() if _is_audible(si)]

            # 0. Whatever the user routed to the Game channel.
            game_sinks = {
                sink.index for sink in pulse.sink_list()
                if ((getattr(sink, "proplist", None) or {}).get("node.name")
                    or getattr(sink, "name", "")) in _GAME_SINK_NAMES}
            for si in streams:
                if si.sink not in game_sinks:
                    continue
                name = label(si)
                if name and not _is_not_a_game(name):
                    return name, pid_of(si)

            # 1. A stream running under a known game runtime. The blocklist
            # still applies: the Steam client runs from the same tree as its
            # games, and its own UI (steamwebhelper, which reports itself as
            # "Chromium") passed for a game and put the picker over the store.
            for si in streams:
                pid = pid_of(si)
                if pid is None:
                    continue
                haystack = _process_cmdline(pid) + _process_environ(pid)
                if any(hint in haystack for hint in _GAME_RUNTIME_HINTS):
                    name = label(si)
                    if name and not _is_not_a_game(name):
                        return name, pid

            # 2. Fall back to "a playback stream that is not obviously not a game".
            if strict:
                return None
            for si in streams:
                name = label(si)
                if name and not _is_not_a_game(name):
                    return name, pid_of(si)
    except Exception as exc:
        log.debug("game detection failed: %s", exc)
    return None


def resolve_audio_sources() -> list[tuple[str, str]]:
    """Choose which monitors to record, as (track name, PulseAudio source).

    Every Sonar channel that exists is recorded — game, chat and media — plus
    any non-Sonar sink that has application streams on it, plus the mic.

    Which channels are *in use* deliberately does not come into it. This runs
    once, when capture starts, and capture is started long before the thing
    worth clipping happens: launch the game after that and its channel was
    empty at the moment the pipeline was built, so the branch was never
    created and the clip comes out with no game audio at all. Nothing can
    recover it afterwards — the buffer only holds what was wired up. An idle
    channel costs one Opus encoder on silence; a missing one costs the clip.

    The non-Sonar sinks are what covers a game left on the headset directly or
    on a Bluetooth headset, where the Sonar monitors would genuinely be silent.

    When none of the Sonar channels exist yet — the daemon has not built them,
    which is the normal state of a capture autostarted at login — the answer
    is one track on whatever the system is playing through, never the Sonar
    names on faith. A monitor that does not exist is not an error to
    PipeWire: ``pulsesrc device=Arctis_Game.monitor`` quietly opens the
    default source instead, so "game", "chat" and "media" came out as three
    byte-identical copies of the headset's full mix. Summed back together in
    the editor and on export, three copies is +9.5 dB — every clip clipped.
    """
    try:
        import pulsectl
    except ImportError:
        return list(NO_SONAR_TRACKS)

    sonar = {name for _, m in SONAR_MONITORS for name in (m.removesuffix(".monitor"),)}
    tracks: list[tuple[str, str]] = []
    try:
        with pulsectl.Pulse("asm-clip-sources") as pulse:
            sinks = {s.index: s for s in pulse.sink_list()}
            present = {s.name for s in sinks.values()}
            apps: dict[int, list[str]] = {}
            for si in pulse.sink_input_list():
                name = (si.proplist.get("application.name")
                        or si.proplist.get("application.process.binary"))
                if name and si.sink in sinks:
                    apps.setdefault(si.sink, []).append(name)

            tracks += [(label, mon) for label, mon in SONAR_MONITORS
                       if mon.removesuffix(".monitor") in present]

            # Output passthrough: the device must stay free for a bitstream, and
            # reading its monitor is a link WirePlumber makes (and counts) on it.
            from arctis_sound_manager.external_output import passthrough_sink_name
            held_free = passthrough_sink_name(list(sinks.values()))

            for idx, names in apps.items():
                sink = sinks[idx]
                if sink.name in sonar or sink.name == held_free:
                    continue
                tracks.append((_track_label(sorted(set(names))[0]),
                               sink.name + ".monitor"))

            if not tracks:
                tracks += list(NO_SONAR_TRACKS)

            # The microphone is always its own track. Per-channel game/chat
            # separation depends on those apps being routed through the Sonar
            # channels, which a user listening on Bluetooth earbuds is not doing
            # at all — but the mic is a separate capture device regardless, so
            # this is the one split that always works. It is also the split
            # people actually want: being able to mute yourself in a clip after
            # the fact, without touching the game audio.
            if (mic := _default_microphone(pulse)):
                tracks.append(("mic", mic))
    except Exception as exc:
        log.warning("could not resolve audio sources: %s", exc)
        return list(NO_SONAR_TRACKS)

    return _unique_tracks(tracks) or list(NO_SONAR_TRACKS)


def audio_source_ids(names: list[str]) -> dict[str, int | None]:
    """PipeWire node id per source name — the thing that changes when a
    monitor is torn down and built again under the same name. None for a
    name that is not there (or an alias like @DEFAULT_MONITOR@)."""
    try:
        import pulsectl
        with pulsectl.Pulse("asm-clip-source-ids") as pulse:
            by_name = {s.name: s.index for s in pulse.source_list()}
    except Exception:  # noqa: BLE001 — no answer is "unchanged"
        return {n: None for n in names}
    return {n: by_name.get(n) for n in names}


def sonar_sinks_present() -> bool:
    """Whether any of the Sonar channels exist right now."""
    try:
        import pulsectl
        with pulsectl.Pulse("asm-clip-sonar-check") as pulse:
            present = {s.name for s in pulse.sink_list()}
    except Exception:  # noqa: BLE001 — no answer is "no"
        return False
    return any(m.removesuffix(".monitor") in present for _, m in SONAR_MONITORS)


def _track_label(app_name: str) -> str:
    """Turn an application name into something usable as a track name.

    The label ends up in a GStreamer element name (``appsink name=audio_x``)
    and in a Matroska track title, and parse_launch rejects anything outside
    ``[A-Za-z0-9_-]`` — an app called "Rocket League (Steam)" would take the
    whole pipeline down with a parse error, which reads as "clips are broken"
    rather than "that app has brackets in its name".
    """
    cleaned = "".join(
        c if c.isalnum() else "_"
        for c in app_name.removesuffix(".exe").strip().lower())
    return "_".join(part for part in cleaned.split("_") if part) or "app"


def _unique_tracks(tracks: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Drop repeats and make the names distinct.

    Two sinks can carry the same application, and two appsinks cannot carry the
    same element name: the duplicate makes parse_launch fail and takes every
    track down with it, including the Sonar ones that were fine.
    """
    seen_sources: set[str] = set()
    seen_labels: set[str] = set()
    out: list[tuple[str, str]] = []
    for label, source in tracks:
        if source in seen_sources:
            continue
        seen_sources.add(source)
        unique, suffix = label, 2
        while unique in seen_labels:
            unique, suffix = f"{label}_{suffix}", suffix + 1
        seen_labels.add(unique)
        out.append((unique, source))
    return out


def _default_microphone(pulse) -> str | None:
    """The source ASM's Micro EQ is pinned to, else the system default input.

    Honours micro_input_source when the user has chosen one, so a clip records
    the same microphone they hear themselves on. Monitors are never candidates:
    they are a sink's own output, not an input.

    A Bluetooth input is never selected automatically. Opening one forces the
    card off A2DP and onto HSP/HFP, because Bluetooth audio cannot do
    high-quality playback and microphone capture at the same time. The user
    hears their music collapse to 16 kHz mono the instant capture starts, and
    on some headsets the transport switch drops the link outright. Recording a
    microphone is never worth silently wrecking playback, so a Bluetooth mic is
    used only when explicitly chosen — at which point the trade is the user's
    to make, not ours.
    """
    chosen = None
    try:
        from arctis_sound_manager.settings import GeneralSettings
        chosen = getattr(GeneralSettings.read_from_file(), "micro_input_source", None)
    except Exception:
        chosen = None

    all_sources = list(pulse.source_list())
    # ASM's own microphone chain comes first. Its output — Micro EQ, noise
    # suppression, DeepFilterNet when enabled — is what Discord and every
    # other app hear; recording the raw capture behind it put the room, the
    # fans and the mic's own floor into every clip (a −47 dBFS floor on a
    # DuoCast, heard as "an engine running") while the voice everyone else
    # got was clean. The chain only exists while the daemon has a device,
    # so the raw input stays as the fallback.
    for source in all_sources:
        if source.name == PROCESSED_MIC_SOURCE:
            return source.name
    sources = [s for s in all_sources
               if not s.name.endswith(".monitor")
               and s.proplist.get("device.class", "") != "monitor"
               and not s.name.startswith("effect_")]
    if not sources:
        return None

    if chosen and chosen not in ("__auto__", "__manual__"):
        for source in sources:
            if chosen in (source.name, source.proplist.get("node.name", "")):
                return source.name

    def is_bluetooth(source) -> bool:
        return (source.name.startswith("bluez_")
                or str(source.proplist.get("device.api", "")) == "bluez5"
                or str(source.proplist.get("device.bus", "")) == "bluetooth")

    wired = [s for s in sources if not is_bluetooth(s)]
    if not wired:
        log.info("only Bluetooth microphones available — leaving the mic track "
                 "out rather than forcing the headset off A2DP")
        return None

    try:
        default = pulse.server_info().default_source_name
    except Exception:
        default = None
    for source in wired:
        if source.name == default:
            return source.name
    return wired[0].name


def screencast_portal_available() -> bool:
    """Whether this desktop's portal actually implements ScreenCast.

    Asked, never assumed. XDG_SESSION_TYPE says nothing useful here: X11 under
    GNOME or KDE has a portal that implements ScreenCast perfectly well, and
    treating "x11" as "no portal" would give up window and multi-monitor
    selection on desktops that support both. What matters is whether the
    interface answers — xdg-desktop-portal-gtk, the backend XFCE, MATE and
    Cinnamon use, does not implement it at all (#214).

    The version property is read rather than a session created: it is the
    cheapest call that fails the same way a real one would, and it puts no
    recording indicator on screen.
    """
    try:
        import gi
        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib
    except Exception:  # noqa: BLE001 — no GI means no portal path anyway
        return False
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        reply = bus.call_sync(
            PORTAL, PORTAL_PATH, "org.freedesktop.DBus.Properties", "Get",
            GLib.Variant("(ss)", (SCREENCAST, "version")),
            None, Gio.DBusCallFlags.NONE, 2000, None)
        return reply is not None
    except Exception as exc:  # noqa: BLE001
        log.info("no ScreenCast portal on this desktop (%s) — using X11 capture", exc)
        return False


def x11_capture_region() -> tuple[int, int, int, int] | None:
    """The monitor to record on X11, as (startx, starty, endx, endy).

    The portal asks the user which output to record and remembers the answer.
    With no portal there is nobody to ask, so this picks the monitor the
    pointer is on — the one being looked at — and falls back to the primary.

    Returns None when the geometry cannot be read, which leaves ximagesrc to
    capture the whole X screen: right on a single-monitor machine, and on a
    multi-monitor one still better than not recording.
    """
    if not shutil.which("xrandr"):
        return None
    try:
        out = subprocess.run(["xrandr", "--listactivemonitors"],
                             capture_output=True, text=True, timeout=3).stdout
    except Exception:  # noqa: BLE001
        return None

    # " 0: +*eDP-1 1920/344x1080/193+0+0  eDP-1"  — the * marks the primary.
    monitors: list[tuple[bool, int, int, int, int]] = []
    for line in out.splitlines():
        m = re.search(r"(\*)?\S*\s+(\d+)/\d+x(\d+)/\d+\+(\d+)\+(\d+)", line)
        if not m:
            continue
        primary = bool(m.group(1))
        w, h, x, y = (int(m.group(i)) for i in (2, 3, 4, 5))
        monitors.append((primary, x, y, w, h))
    if not monitors:
        return None

    chosen = None
    pointer = _x11_pointer()
    if pointer is not None:
        px, py = pointer
        chosen = next((mo for mo in monitors
                       if mo[1] <= px < mo[1] + mo[3] and mo[2] <= py < mo[2] + mo[4]),
                      None)
    if chosen is None:
        chosen = next((mo for mo in monitors if mo[0]), monitors[0])

    _p, x, y, w, h = chosen
    # ximagesrc's end coordinates are inclusive.
    return x, y, x + w - 1, y + h - 1


def _x11_pointer() -> tuple[int, int] | None:
    """Pointer position in root-window coordinates, or None."""
    if not shutil.which("xdotool"):
        return None
    try:
        out = subprocess.run(["xdotool", "getmouselocation"],
                             capture_output=True, text=True, timeout=2).stdout
    except Exception:  # noqa: BLE001
        return None
    m = re.search(r"x:(\d+)\s+y:(\d+)", out)
    return (int(m.group(1)), int(m.group(2))) if m else None


class ScreenCastPortal:
    """xdg-desktop-portal ScreenCast client.

    Instances must be kept alive for as long as the stream is used: the portal
    ties the session to its creating client and tears it down when that client
    disappears, leaving a node id whose stream no longer produces anything.
    """

    def __init__(self):
        self._Gio, self._GLib, _ = _require_gst()
        self.bus = self._Gio.bus_get_sync(self._Gio.BusType.SESSION, None)
        self.unique = self.bus.get_unique_name()[1:].replace(".", "_")
        self.session: str | None = None
        self.closed = False
        self._result: tuple[int, dict] | None = None
        self._token = 0
        # Kept so close() can drop it: a subscription outlives the session it
        # was made for, and the callback holds this object alive with it.
        self._closed_sub: int | None = None

    def _call(self, method: str, signature: str, pre_args: tuple, options: dict) -> dict:
        GLib, Gio = self._GLib, self._Gio
        self._token += 1
        token = f"asm_clip_{os.getpid()}_{self._token}"
        req_path = f"/org/freedesktop/portal/desktop/request/{self.unique}/{token}"

        loop = GLib.MainLoop()
        self._result = None
        sub = self.bus.signal_subscribe(
            PORTAL, "org.freedesktop.portal.Request", "Response", req_path, None,
            Gio.DBusSignalFlags.NONE,
            lambda *a: (setattr(self, "_result", a[-1].unpack()), loop.quit()))
        # A Response that never comes must not hold the page for ever. The
        # picker can be dismissed in ways that emit nothing, and while this
        # loop runs the page's start guard is up: every Start press and
        # every autostart is refused, with the window looking perfectly
        # alive. Give up after the window a person needs to pick, and let
        # the caller report a failed start.
        GLib.timeout_add_seconds(PORTAL_RESPONSE_TIMEOUT_S, lambda: (loop.quit(), False)[1])
        try:
            # handle_token must go in with the other options: an a{sv} needs
            # every value to be a GLib.Variant, and patching it in afterwards
            # is what turns them back into bare Python types.
            opts = dict(options)
            opts["handle_token"] = GLib.Variant("s", token)
            self.bus.call_sync(PORTAL, PORTAL_PATH, SCREENCAST, method,
                               GLib.Variant(signature, (*pre_args, opts)),
                               None, Gio.DBusCallFlags.NONE, -1, None)
            loop.run()
        finally:
            self.bus.signal_unsubscribe(sub)

        if self._result is None:
            raise ClipCaptureUnavailable(
                f"{method}: no answer from the portal in {PORTAL_RESPONSE_TIMEOUT_S}s "
                "(picker dismissed?)")
        code, results = self._result  # type: ignore[misc]
        if code != 0:
            raise ClipCaptureUnavailable(
                f"{method}: portal returned {code}"
                f"{' (cancelled)' if code == 1 else ''}")
        return results

    def open(self, window: bool = False, game: str | None = None) -> tuple[int, int]:
        """Handshake through to a live stream; returns (pipewire fd, node id).

        A saved restore_token makes the picker appear only the first time.
        Wayland requires that consent once and gives no way around it — every
        screen recorder on the platform has the same one-off prompt.

        Tokens are kept per *game*: a picked window is restored by its app id
        and title, so a token only ever brings back the game it was granted
        for. With one token for everything, picking Pal overwrote Genshin's,
        and the next Genshin launch replayed a Pal token, matched nothing and
        put the picker up again — every time a different game had been played
        in between.
        """
        GLib, Gio = self._GLib, self._Gio

        res = self._call("CreateSession", "(a{sv})", (), {
            "session_handle_token": GLib.Variant("s", f"asm_clip_{os.getpid()}")})
        self.session = res["session_handle"]

        self._closed_sub = self.bus.signal_subscribe(
            PORTAL, "org.freedesktop.portal.Session", "Closed", self.session,
            None, Gio.DBusSignalFlags.NONE,
            lambda *a: setattr(self, "closed", True))

        select = {
            "types": GLib.Variant("u", 2 if window else 1 | 2),
            "multiple": GLib.Variant("b", False),
            "cursor_mode": GLib.Variant("u", 2),
            "persist_mode": GLib.Variant("u", 2),
        }
        if (saved := self._load_token(window, game)):
            select["restore_token"] = GLib.Variant("s", saved)

        self._call("SelectSources", "(oa{sv})", (self.session,), select)
        res = self._call("Start", "(osa{sv})", (self.session, ""), {})

        if res.get("restore_token"):
            self._save_token(res["restore_token"], window, game)

        streams = res.get("streams") or []
        if not streams:
            raise ClipCaptureUnavailable("portal returned no stream")
        node_id = streams[0][0]

        reply, fds = self.bus.call_with_unix_fd_list_sync(
            PORTAL, PORTAL_PATH, SCREENCAST, "OpenPipeWireRemote",
            GLib.Variant("(oa{sv})", (self.session, {})),
            GLib.VariantType("(h)"), Gio.DBusCallFlags.NONE, -1, None, None)
        return fds.get(reply.unpack()[0]), node_id

    def close(self) -> None:
        """Close the portal session on the bus, not just this reference to it.

        Dropping the Python object does nothing: the portal keeps a session
        alive until its client calls Close or disconnects from the bus, and the
        GUI does neither when a capture stops — it goes on running. The
        compositor draws one recording indicator per live session, so every
        Stop/Start cycle and every restart() left another indicator on screen,
        stacked in the corner and pointing at a session with no pipeline behind
        it. Reported as three overlapping record symbols.

        Never raises: this runs on the way out of a capture, and a session that
        cannot be closed is not a reason to fail the stop.
        """
        if self.session is None:
            return
        if self._closed_sub is not None:
            try:
                self.bus.signal_unsubscribe(self._closed_sub)
            except Exception:  # noqa: BLE001
                pass
            self._closed_sub = None
        try:
            self.bus.call_sync(
                PORTAL, self.session, "org.freedesktop.portal.Session", "Close",
                None, None, self._Gio.DBusCallFlags.NONE, -1, None)
        except Exception as exc:  # noqa: BLE001
            log.debug("could not close the screencast session: %s", exc)
        self.session = None
        self.closed = True

    @staticmethod
    def forget() -> None:
        """Drop the saved choice, so the next open() asks the picker again.

        A staticmethod because it touches nothing on an instance and is called
        without one — the caller wanting to re-pick a source has, by
        definition, no live session to call it on. It was previously an
        instance method invoked as `ScreenCastPortal.forget(ScreenCastPortal)`,
        which worked by passing the class as `self` and read like a mistake.
        """
        TOKEN_FILE.unlink(missing_ok=True)

    @staticmethod
    def _read_tokens(window: bool) -> dict:
        """The token file, or an empty one when it was written for the other kind."""
        try:
            saved = json.loads(TOKEN_FILE.read_text())
        except Exception:
            return {}
        if not isinstance(saved, dict) or "window" not in saved \
                or bool(saved["window"]) != bool(window):
            return {}
        return saved

    @staticmethod
    def _load_token(window: bool = False, game: str | None = None) -> str | None:
        """The saved token, if it was granted for the kind of source asked for.

        A token names what was picked, and the portal restores *that* — a
        token from a window pick replayed in screen mode brings back the
        window, not a screen, and once that window is gone the picker comes
        up on every game launch. That is how switching the default back to
        screen capture left a window token on disk still being replayed:
        forget() only runs when the setting is changed from the page. So the
        kind is stored beside the token, and a token for the other kind is
        ignored (and the picker asked once, for the right thing). A file with
        no kind was written by a build that could have minted it for either;
        it is not trusted, at the cost of one picker.

        With a *game*, that game's own token. The single shared token is only
        fallen back on while no game has one yet — the file a previous build
        left, whose token is most likely the game played last — so another
        game's window is never restored in its place once tokens are per game.
        """
        saved = ScreenCastPortal._read_tokens(window)
        games = saved.get("games") or {}
        if game and game in games:
            return games[game]
        if game and games:
            return None
        return saved.get("restore_token")

    @staticmethod
    def _save_token(token: str, window: bool = False, game: str | None = None) -> None:
        saved = ScreenCastPortal._read_tokens(window)
        games = dict(saved.get("games") or {})
        if game:
            games[game] = token
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            TOKEN_FILE.write_text(json.dumps(
                {"restore_token": token, "window": bool(window), "games": games}))
        except OSError as exc:
            log.warning("could not persist the screencast token: %s", exc)


def convert_chain(needs_gl: bool, max_fps: int) -> list[str]:
    """The colour-convert stage, and the frame rate ceiling that rides on it.

    The ceiling is `max-framerate`, not `framerate`, and that distinction is the
    whole fix. The portal negotiates `framerate=0/1` — a variable-rate stream,
    which is what a screen is, since it sends a frame only when something
    changes. In that mode videorate has no cadence to measure against and
    `max-rate` alone drops nothing at all: asked for 15 fps the capture kept 59,
    and clips came out at roughly twice the size the setting implied.
    `max-framerate` is the field a variable-rate stream carries its ceiling in,
    and constraining it here propagates back up — far enough that the portal
    itself starts producing at the lower rate, so the frames are never made
    rather than made and dropped.

    Pinning `framerate` instead would force an exact cadence onto a stream that
    does not have one, which is what used to hold frames long enough to look
    frozen.

    Two chains when GL is in play, tried in order: glupload keeps the frame on
    the GPU, which is worth a great deal at 1440p, but it cannot always import
    what the portal hands out (driver and modifier dependent). The
    system-memory path always negotiates, so it is held in reserve — without it
    a GL failure takes the video branch down silently and the clip comes out
    audio-only.
    """
    ceiling = f",max-framerate={int(max_fps)}/1"
    system_memory = f"videoconvert ! video/x-raw,format=NV12{ceiling}"
    if not needs_gl:
        return [system_memory]
    return [
        "glupload ! glcolorconvert "
        f"! video/x-raw(memory:GLMemory),format=NV12{ceiling}",
        system_memory,
    ]


def video_branch(source: str, convert: str, encoder: str) -> list[str]:
    """The video half of the capture pipeline, source to appsink.

    No videorate. The ceiling already rides on `convert` as max-framerate, and
    the compositor honours it at the source (measured: 58.7, 29.9 and 15.8 fps
    for ceilings of 60, 30 and 15). videorate on top of that only did harm:
    KWin stamps frames on its own vblank grid — 4.17 ms steps on a 240 Hz
    screen — so a 60 fps game arrives as a mix of 12.5 and 16.7 ms gaps, and
    `max-rate=60 drop-only=true` threw away every frame that came in early.
    Against a game running at 60 the capture kept 36 fps with videorate and
    58.9 without, and in the GUI, where the encoder thread also waits on
    Python, that came out as 22–28 fps clips.
    """
    return [
        source,
        f"! {convert} ! {encoder}",
        "! h264parse config-interval=-1",
        # Pin the byte format here. appsink accepts anything, so h264parse
        # would settle on byte-stream — and matroskamux only takes avc, so the
        # saved clip's appsrc then fails to negotiate and the file comes out
        # empty. Deciding it at capture time means the caps we cache are
        # already the ones the muxer will accept.
        "! video/x-h264,stream-format=avc,alignment=au",
        "! appsink name=video emit-signals=true sync=false max-buffers=0 drop=false",
    ]


def pick_encoder(Gst, gop: int, kbps: int) -> tuple[str, bool]:
    """Return (encoder description, needs_gl) for the best available encoder."""
    for element, props, needs_gl in ENCODERS:
        if Gst.ElementFactory.find(element):
            return f"{element} {props.format(gop=gop, kbps=kbps)}", needs_gl
    raise ClipCaptureUnavailable(
        "No usable H.264 encoder (looked for nvh264enc, vah264enc, x264enc).")


def default_fps(Gst) -> int:
    """The ceiling to record at when none was chosen — see DEFAULT_FPS."""
    for element, _props, _needs_gl in ENCODERS:
        if Gst.ElementFactory.find(element):
            return DEFAULT_FPS if element in _GPU_ENCODERS else CPU_DEFAULT_FPS
    return CPU_DEFAULT_FPS


class ClipCapture:
    """Runs the capture and answers save_clip() from the rolling buffer."""

    def __init__(self, history_s: float = 90.0, fps: int | None = None,
                 bitrate_kbps: int = 20000, window: bool = False,
                 game: str | None = None):
        self._Gio, self._GLib, self._Gst = _require_gst()
        self._Gst.init(None)

        # The ceiling asked of the screencast — not the rate being achieved. What
        # capture is actually managing is measured from the buffer and read off
        # the `fps` property below. None means nobody chose one, and the
        # encoder decides (see DEFAULT_FPS).
        self.max_fps = fps or default_fps(self._Gst)
        # What the last saved clip actually measured, so a save can report the
        # number that ended up in the file rather than leaving it to be
        # discovered in a player. See `fps` for why the two differ.
        self.last_clip_fps = 0.0
        self.bitrate_kbps = bitrate_kbps
        self.window = window
        # Which game this capture is for — the key its restore token is kept
        # under (see ScreenCastPortal.open).
        self.game = game
        self.buffer: ClipBuffer = ClipBuffer(window_s=history_s)
        self.portal: ScreenCastPortal | None = None
        self.pipeline = None
        self.caps: dict[str, object] = {}
        self.audio_tracks: list[tuple[str, str]] = []
        self._pts_offset: dict[str, int] = {}
        self._convert_chain: list[str] = []
        self._convert_index = 0
        self._started_at = 0.0
        # When the last encoded video frame reached the buffer — see
        # video_stalled_s. None until the first one arrives.
        self._last_video_at: float | None = None
        # Set when a stream that had been delivering frames errored out; the
        # page rebuilds or stops the capture on its next game poll.
        self.stream_lost = False

    # ── capture ───────────────────────────────────────────────────────────────

    def start(self) -> None:
        Gst = self._Gst
        self._last_video_at = None
        self.stream_lost = False

        # A session already here means a previous start was never stopped.
        # Overwriting the reference would strand it on the bus, still drawing
        # its own recording indicator, with nothing left able to close it.
        if self.portal is not None:
            self.portal.close()
            self.portal = None

        # Desktops whose portal has no ScreenCast — xdg-desktop-portal-gtk, so
        # XFCE, MATE, Cinnamon — could not record at all. There is nothing to
        # ask there, so X11 is captured directly and no session is opened
        # (#214). Probed, not guessed: X11 under GNOME or KDE does have the
        # portal, and this must not take that path away from them.
        self._x11_source = None
        if not screencast_portal_available():
            region = x11_capture_region()
            props = "use-damage=false show-pointer=true do-timestamp=true"
            if region:
                x0, y0, x1, y1 = region
                props += f" startx={x0} starty={y0} endx={x1} endy={y1}"
                log.info("no ScreenCast portal — capturing X11 region "
                         "%dx%d at %d,%d", x1 - x0 + 1, y1 - y0 + 1, x0, y0)
            else:
                log.info("no ScreenCast portal — capturing the whole X screen")
            # Ask for the configured rate explicitly. ximagesrc produces 25 fps
            # unless told otherwise, and max-rate downstream is a ceiling, not a
            # floor — without this a 60 fps setting silently recorded 25.
            self._x11_source = (f"ximagesrc name=screen {props} "
                                f"! video/x-raw,framerate={int(self.max_fps)}/1")

        if self._x11_source is None:
            self.portal = ScreenCastPortal()
            try:
                fd, node_id = self.portal.open(window=self.window, game=self.game)
            except BaseException:
                # CreateSession may well have succeeded before whatever failed
                # here — a cancelled picker, a refused stream. That half-open
                # session is exactly as visible to the compositor as a working
                # one.
                self.portal.close()
                self.portal = None
                raise
            log.info("screencast node %s on fd %s", node_id, fd)

        # gop == fps gives a keyframe every second, which bounds how far the
        # clip start can be rounded back (see clip_buffer).
        encoder, needs_gl = pick_encoder(Gst, gop=self.max_fps, kbps=self.bitrate_kbps)
        # Keeping the frame on the GPU is worth a lot at 1440p, but glupload
        # cannot always import what the portal hands out (driver and modifier
        # dependent). The system-memory path always negotiates, so it is held in
        # reserve: without it a GL failure takes the video branch down silently
        # and the clip comes out audio-only.
        if not self._convert_chain:
            self._convert_chain = convert_chain(needs_gl, self.max_fps)
        convert = self._convert_chain[self._convert_index]

        self.audio_tracks = resolve_audio_sources()
        self._source_ids = audio_source_ids([src for _, src in self.audio_tracks])
        log.info("audio tracks: %s", ", ".join(n for n, _ in self.audio_tracks) or "none")

        # No `video/x-raw` filter and no forced framerate here. Naming plain
        # video/x-raw pins the stream to system memory, so every frame is pulled
        # off the GPU and pushed straight back up by glupload — at 1440p that
        # copy alone is enough to starve the encoder. And forcing an exact rate
        # onto a variable-rate portal stream makes videorate drop frames to fit
        # the cadence rather than encode what arrived; between them the result
        # was a recording at a fraction of the real rate, with frames held long
        # enough to look frozen.
        #
        # The rate is capped, not fixed, so a busy scene cannot run the encoder
        # past what it can sustain. Clip lengths stay correct regardless: the
        # buffer measures time from buffer timestamps, never from a frame count.
        parts = video_branch(
            self._x11_source or (
                f"pipewiresrc name=screen fd={fd} path={node_id} "
                f"do-timestamp=true keepalive-time=1000"),
            convert, encoder)
        for name, source in self.audio_tracks:
            parts.append(
                f"pulsesrc device={source} provide-clock=false "
                f'client-name="{CAPTURE_CLIENT_NAME}" '
                f'stream-properties="{capture_stream_properties(name)}" '
                f"! audioconvert ! audioresample ! audio/x-raw,rate=48000,channels=2 "
                f"! opusenc bitrate=128000 "
                f"! appsink name=audio_{name} emit-signals=true sync=false "
                f"max-buffers=0 drop=false")

        desc = " ".join(parts)
        log.info("video path: %s | encoder: %s", convert.split(" !")[0], encoder.split()[0])
        log.debug("capture pipeline: %s", desc)
        self.pipeline = Gst.parse_launch(desc)
        # The system clock, not the one pipewiresrc offers. Left to choose,
        # the pipeline takes the PipeWire clock, and with the pulsesrc branches
        # slaved to it the screencast lost frames in bursts: three runs of the
        # same capture against a game at 60 kept 34, 53 and 58 fps, with gaps
        # of exactly four frames. On the system clock it held 58+ every time.
        # Nothing here needs the graph's clock — every branch is timestamped on
        # arrival and the sinks do not sync.
        self.pipeline.use_clock(Gst.SystemClock.obtain())
        # No Python on the raw frame path. There used to be a pad probe on
        # pipewiresrc counting frames as they left the portal; it ran in the
        # source's own streaming thread and so needed the GIL once per frame.
        # Inside the GUI the GIL is often held for tens of milliseconds at a
        # time, and while the source thread waited for it KWin found no free
        # buffer and skipped frames: a game at 60 recorded at 34 fps in the
        # GUI and 58 from a bare process. With a 47 ms GIL hog standing in for
        # the GUI the same capture kept 40 fps with the probe and 58.5
        # without. The appsink callbacks, downstream of the encoder, made no
        # measurable difference.

        self.buffer.add_video("video")
        self._wire_sink("video", "video")
        for name, _ in self.audio_tracks:
            self.buffer.add_audio(name)
            self._wire_sink(f"audio_{name}", name)

        # Watch the bus. A branch that fails to negotiate takes itself down
        # quietly while the rest of the pipeline keeps running, and the only
        # visible symptom is a clip that is missing a track — which looks like
        # a buffer bug and is not one.
        bus = self.pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self._on_bus_message)

        self.pipeline.set_state(Gst.State.PLAYING)
        self._started_at = time.monotonic()

    def _on_bus_message(self, _bus, message) -> None:
        Gst = self._Gst
        if message.type == Gst.MessageType.ERROR:
            err, debug = message.parse_error()
            source = message.src.get_name() if message.src else "?"
            log.error("capture error from %s: %s", source, err.message)
            if debug:
                log.debug("%s", debug)
            if self._last_video_at is not None:
                # Frames were flowing, so the video path is not what failed:
                # the stream went away under us — a captured window closed,
                # the compositor dropped the cast. Restarting here asked the
                # portal again and put the picker up as the game quit. The
                # page decides instead: rebuild if the game is still on,
                # stop if it is gone.
                log.warning("screencast stream lost after it had been running")
                self._release_pipeline()
                self.stream_lost = True
                return
            if self._convert_index + 1 < len(self._convert_chain):
                self._convert_index += 1
                log.warning("video path failed — retrying on the system-memory "
                            "path (%s)", self._convert_chain[self._convert_index])
                try:
                    self.restart()
                except Exception:
                    log.exception("could not restart capture on the fallback path")
        elif message.type == Gst.MessageType.WARNING:
            warn, _ = message.parse_warning()
            log.warning("capture warning from %s: %s",
                        message.src.get_name() if message.src else "?", warn.message)

    def _wire_sink(self, element: str, track: str) -> None:
        """Route one appsink's samples into its track in the buffer."""
        Gst = self._Gst
        sink = self.pipeline.get_by_name(element)
        if sink is None:
            log.warning("appsink %s missing from the pipeline", element)
            return

        is_video = track == "video"

        def on_sample(appsink):
            sample = appsink.emit("pull-sample")
            if sample is None:
                return Gst.FlowReturn.OK
            buf = sample.get_buffer()
            if track not in self.caps:
                self.caps[track] = sample.get_caps()

            pts = buf.pts if buf.pts != Gst.CLOCK_TIME_NONE else 0
            pts = self._to_running_time(track, pts)
            keyframe = True
            if is_video:
                keyframe = not buf.has_flags(Gst.BufferFlags.DELTA_UNIT)
                self._last_video_at = time.monotonic()

            # extract_dup, not map()/unmap(): with gst-python's overrides
            # installed, map() hands back the override's MapInfo and unmap()
            # rejects it ("Expected Gst.MapInfo, but got
            # gi.repository.Gst.MapInfo", #426). extract_dup copies the bytes
            # through plain introspection, the same on every install.
            payload = buf.extract_dup(0, buf.get_size())
            if payload is None:
                return Gst.FlowReturn.OK

            target = self.buffer.video if is_video else self.buffer.audio.get(track)
            if target is not None:
                target.push(Frame(pts=pts, payload=payload, keyframe=keyframe,
                                  duration=buf.duration if buf.duration != Gst.CLOCK_TIME_NONE else 0))
            return Gst.FlowReturn.OK

        sink.connect("new-sample", on_sample)

    def _to_running_time(self, track: str, pts: int) -> int:
        """Map a track's own timestamps onto the pipeline's running time.

        The branches do not agree on an epoch: pipewiresrc hands out the
        portal stream's clock, which starts around 3.6e15 ns (1000 hours),
        while pulsesrc starts near zero. Left alone, the two tracks never
        overlap — every cut finds frames on one and nothing on the other, so
        clips silently come out video-only or audio-only.

        The first buffer of each track defines its offset against the running
        time observed at that moment; everything after is shifted by the same
        amount, which preserves each track's internal timing and lines the
        tracks up with each other to within one buffer of arrival jitter.
        """
        if track not in self._pts_offset:
            running = pts
            if self.pipeline is not None and (clock := self.pipeline.get_clock()):
                running = clock.get_time() - self.pipeline.get_base_time()
            self._pts_offset[track] = pts - running
            if self._pts_offset[track]:
                log.debug("track %s: rebasing timestamps by %.3fs",
                          track, self._pts_offset[track] / NANOSECONDS)
        return max(pts - self._pts_offset[track], 0)

    def _with_measured_framerate(self, caps, frames):
        """Stamp the clip's real frame rate onto the video caps.

        The portal stream is variable-rate, so its caps carry framerate 0/1 with
        a max-framerate of whatever the compositor can manage — 239 on this
        display. Written through unchanged, the file claims 239 fps while
        holding a fraction of that many frames, and every player believes the
        header: playback stutters and looks frozen, and the clip reads as a
        broken low-frame-rate recording when the frames themselves are fine.

        Measuring the rate from the frames actually captured makes the header
        describe the file. Nothing is re-encoded; only what the container
        declares changes.
        """
        Gst = self._Gst
        if len(frames) < 2:
            return caps
        span_ns = frames[-1].pts - frames[0].pts
        if span_ns <= 0:
            return caps

        fps = (len(frames) - 1) * NANOSECONDS / span_ns
        # Keep it to a sane range: a wildly wrong measurement (a stalled
        # capture, a single burst) must not produce a header worse than the one
        # being replaced.
        if not (1.0 <= fps <= 240.0):
            log.debug("measured %.1f fps — leaving the caps alone", fps)
            return caps
        self.last_clip_fps = fps

        # Built through the caps string rather than Gst.Fraction(num, den):
        # PyGObject 3.56 (GStreamer 1.28) ships Gst.Fraction as a plain
        # introspected struct with no Python constructor, so the two-argument
        # form raises "Fraction() takes no arguments" — which aborted every
        # single save, by button and by shortcut alike. The serialised form is
        # understood by every version.
        out = Gst.Caps.from_string(
            f"{caps.to_string()}, framerate=(fraction){round(fps * 1000)}/1000")
        if out is None:
            log.debug("could not restamp the framerate — leaving the caps alone")
            return caps
        log.info("clip video: %.1f fps measured over %.1fs",
                 fps, span_ns / NANOSECONDS)
        return out

    def restart(self) -> None:
        """Tear the pipeline down and build it again on the next video path.

        Used when a branch fails to negotiate. start() opens a fresh session
        from the saved restore token, so the picker stays out of the user's way
        for a failure they did not cause — but the old session still has to be
        closed on the bus first. Leaving it open is what stacked a second and
        third recording indicator in the corner, each one a session whose
        pipeline had already been torn down.

        The buffer is cleared because its timestamps belong to the pipeline
        that produced them.
        """
        if self.pipeline is not None:
            self._release_pipeline()
        self.buffer.clear()
        self.caps.clear()
        self._pts_offset.clear()
        if self.portal is not None:
            self.portal.close()
        self.portal = None
        self.start()

    def _release_pipeline(self) -> None:
        """Take the pipeline down without hearing from it on the way.

        The bus watch comes off first. Tearing a pipeline down emits bus
        messages, and with the watch still attached those reached
        _on_bus_message *during* the teardown — an ERROR there calls
        restart(), which builds a new capture inside stop(), and at process
        exit the callback fired from GLib into Python objects already being
        finalised: a SIGSEGV in _gi on every Exit, which also left the tray
        icon registered with nobody behind it.
        """
        pipeline, self.pipeline = self.pipeline, None
        try:
            bus = pipeline.get_bus()
            if bus is not None:
                bus.remove_signal_watch()
        except Exception:  # noqa: BLE001 — a bus we cannot detach still gets NULL'd
            log.debug("could not detach the bus watch", exc_info=True)
        pipeline.set_state(self._Gst.State.NULL)

    def stop(self) -> None:
        if self.pipeline is not None:
            self._release_pipeline()
        if self.portal is not None:
            # Closed, not just dropped — otherwise the session outlives the
            # capture and the compositor keeps showing it as recording.
            self.portal.close()
        self.portal = None

    @property
    def ready_s(self) -> float:
        return self.buffer.ready_s()

    def audio_sources_changed(self) -> bool:
        """Whether any source this capture records from has been recreated.

        The Sonar channels are pw-loopback nodes the daemon tears down and
        builds again — on a device event, a settings change, and (as it
        turns out) whenever the GUI starts. A pulsesrc bound to the old
        monitor is not moved to the new one: it stays connected to nothing
        and records silence, and the clip comes out with the mic and
        nothing else. Compared by node id, which is what changes.
        """
        current = audio_source_ids([src for _, src in self.audio_tracks])
        return any(current.get(name) != node
                   for name, node in self._source_ids.items() if node is not None)

    @property
    def recording_without_sonar(self) -> bool:
        """True when no Sonar channel was there to record when this started.

        The page polls this: a capture autostarted at login is built before
        the daemon has its channels up, and the only way to get game/chat/
        media as separate tracks is to build it again once they exist.
        """
        sources = {source for _, source in self.audio_tracks}
        return not any(monitor in sources for _, monitor in SONAR_MONITORS)

    @property
    def fps(self) -> float:
        """Frames per second capture is managing *right now*.

        Surfaced because the recording rate is invisible until a clip is played
        back, and a capture quietly running at a third of the display rate looks
        like a broken clip rather than a slow pipeline.

        A few seconds wide on purpose, which is also why it reads higher than
        the rate a saved clip comes out at: the portal only sends a frame when
        the screen changes, so a live 20 fps during activity and a 12 fps clip
        average over thirty seconds that included idle moments are the same
        capture, honestly measured over different spans. :attr:`buffered_fps`
        is the one that predicts the file.
        """
        video = self.buffer.video
        return video.rate_hz() if video is not None else 0.0

    @property
    def buffered_fps(self) -> float:
        """Average rate across everything still buffered — what a clip will claim.

        The live rate above answers "is capture keeping up"; this answers "what
        will the file say", and on a damage-driven screencast the two differ by
        more than anyone expects. Showing only the first is what makes a status
        bar reading 20 fps produce a 12 fps clip with no explanation.
        """
        video = self.buffer.video
        if video is None or len(video.frames) < 2:
            return 0.0
        span_ns = video.span_ns
        if span_ns <= 0:
            return 0.0
        return (len(video.frames) - 1) * NANOSECONDS / span_ns

    @property
    def video_stalled_s(self) -> float:
        """Seconds since the last encoded video frame, or 0.0 before the first.

        The screencast can die under a running capture with nothing on the bus
        to say so: the audio branches carry on, the buffer still reports ninety
        seconds, and the fps read-out keeps showing the last rate it measured —
        so the first anyone hears of it is a clip with no picture in it. With
        keepalive-time on the source a still screen still yields a frame a
        second, so a long silence here is the stream, not the screen.
        """
        if self._last_video_at is None or self.pipeline is None:
            return 0.0
        return time.monotonic() - self._last_video_at

    @property
    def video_path_label(self) -> str:
        """Which conversion path is live — GPU or system memory."""
        if not self._convert_chain:
            return ""
        return ("GPU" if self._convert_chain[self._convert_index].startswith("glupload")
                else "CPU")

    # ── saving ────────────────────────────────────────────────────────────────

    def save_clip(self, seconds: float = 30.0, path: Path | None = None) -> Path | None:
        """Write the last *seconds* to an .mkv with one audio track per source.

        Returns the file written, or None when there is nothing buffered yet.
        """
        Gst = self._Gst
        frames, actual = self.buffer.take(seconds)
        if not frames:
            log.warning("nothing buffered yet — clip not saved")
            return None

        game = detect_game()
        if path is None:
            target_dir = clip_dir()
            target_dir.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y-%m-%d_%H-%M-%S")
            label = f"_{game.replace(' ', '_')}" if game else ""
            path = target_dir / f"clip_{stamp}{label}.mkv"

        order = [t for t in ("video", *(n for n, _ in self.audio_tracks)) if t in frames]

        # Built element by element rather than through parse_launch: the clip
        # directory is "ASM Clips", and a launch string cannot carry a path
        # with a space in it — the parser reads the second word as an element
        # and fails with `no element "Clips"`. Setting location as a property
        # sidesteps quoting entirely, for this and any other user-chosen path.
        writer = Gst.Pipeline.new("clip-writer")
        mux = Gst.ElementFactory.make("matroskamux", "mux")
        sink = Gst.ElementFactory.make("filesink", "sink")
        if mux is None or sink is None:
            log.error("matroskamux/filesink unavailable — cannot write the clip")
            return None
        sink.set_property("location", str(path))
        writer.add(mux)
        writer.add(sink)
        if not mux.link(sink):
            log.error("could not link muxer to file")
            return None

        sources: dict[str, object] = {}
        for track in order:
            src = Gst.ElementFactory.make("appsrc", f"src_{track}")
            queue = Gst.ElementFactory.make("queue", f"q_{track}")
            if src is None or queue is None:
                log.error("appsrc/queue unavailable — cannot write the clip")
                return None
            src.set_property("format", Gst.Format.TIME)
            src.set_property("is-live", False)
            if (caps := self.caps.get(track)) is not None:
                if track == "video":
                    caps = self._with_measured_framerate(caps, frames[track])
                src.set_property("caps", caps)
            writer.add(src)
            writer.add(queue)
            if not src.link(queue):
                log.error("could not link appsrc for track '%s'", track)
                return None

            # Ask the muxer for the pad this track actually needs. Letting
            # Element.link() choose picks a template by compatibility, and at
            # link time the queue has no caps yet — so an audio branch can be
            # handed a video_%u pad and only fail later, as a bare
            # "not-negotiated" on the appsrc with nothing pointing at the mixup.
            template = "video_%u" if track == "video" else "audio_%u"
            request = (mux.request_pad_simple(template)
                       if hasattr(mux, "request_pad_simple")
                       else mux.get_request_pad(template))
            if request is None:
                log.error("muxer refused a '%s' pad for track '%s'", template, track)
                return None
            if queue.get_static_pad("src").link(request) != Gst.PadLinkReturn.OK:
                log.error("could not link track '%s' into the muxer", track)
                return None
            sources[track] = src

        if writer.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            log.error("clip writer refused to start")
            writer.set_state(Gst.State.NULL)
            return None

        # Rebase every track onto a common zero so the muxer sees a clip that
        # starts at 0; keeping the capture-clock pts would leave minutes of
        # empty timeline at the front of the file.
        base = min(f[0].pts for f in frames.values())
        for track in order:
            src = sources[track]
            for frame in frames[track]:
                buf = Gst.Buffer.new_wrapped(frame.payload)
                buf.pts = max(frame.pts - base, 0)
                buf.duration = frame.duration
                if not frame.keyframe:
                    buf.set_flags(Gst.BufferFlags.DELTA_UNIT)
                if (ret := src.emit("push-buffer", buf)) != Gst.FlowReturn.OK:
                    log.error("track '%s': push rejected (%s) — clip truncated",
                              track, ret)
                    break
            src.emit("end-of-stream")

        bus = writer.get_bus()
        message = bus.timed_pop_filtered(
            30 * NANOSECONDS, Gst.MessageType.EOS | Gst.MessageType.ERROR)
        writer.set_state(Gst.State.NULL)

        # The muxer only commits the file on EOS; giving up early (or on an
        # error) leaves a zero-byte clip behind, which is worse than no clip
        # because it looks like a successful save.
        if message is None:
            log.error("clip writer timed out before EOS — %s is incomplete", path)
            return None
        if message.type == Gst.MessageType.ERROR:
            err, debug = message.parse_error()
            log.error("clip writer failed: %s", err.message)
            if debug:
                log.debug("%s", debug)
            path.unlink(missing_ok=True)
            return None

        size = path.stat().st_size if path.exists() else 0
        if size == 0:
            log.error("clip writer produced an empty file — %s", path)
            path.unlink(missing_ok=True)
            return None

        _finish_matroska(path, order, frames)

        log.info("clip saved: %s (%.1fs, %d tracks, %.1f MB%s)",
                 path, actual, len(order), size / (1024 * 1024),
                 f", {game}" if game else "")

        announce_clip(path, actual, game)
        return path
