"""Write parity.json.gz: what the Python Clips modules return for many
inputs. parity_test.go replays every case against the Go port.

Only pure logic is exercised: the rolling buffer, clip naming and sidecars,
the export/thumbnail argv, the capture's string helpers, the page's card
texts and the setup helpers. Nothing here touches D-Bus, a portal,
GStreamer, the real ~/.config or the real clips folder: HOME is a fixed
scratch directory (wiped first), the XDG variables are cleared, and the
only command that would run (the elevated package batch) is faked.

Run from the repo root:  python3 go/internal/clips/testdata/gen_parity.py
"""
import gzip
import json
import os
import random
import shutil
import subprocess
import sys
from pathlib import Path

HOME = "/tmp/asm-clips-parity-home"      # parity_test.go uses the same path
shutil.rmtree(HOME, ignore_errors=True)
os.makedirs(HOME)
os.environ["HOME"] = HOME
os.environ["TZ"] = "UTC"
for var in [v for v in os.environ if v.startswith("XDG_")]:
    del os.environ[var]

ROOT = Path(__file__).resolve().parents[4]
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

import logging  # noqa: E402
import time  # noqa: E402
time.tzset()
logging.disable(logging.CRITICAL)

from arctis_sound_manager import clip_buffer, clip_capture, clip_export, clip_library, clip_thumbs  # noqa: E402
from arctis_sound_manager.gui import clip_editor, clips_page, clips_setup  # noqa: E402

# English fallbacks everywhere, whatever the machine's language.
for mod in (clips_page, clip_editor, clips_setup):
    mod._tr = lambda key, fallback: fallback

rng = random.Random(20261207)
cases = []


def case(fn, args, want):
    cases.append({"fn": fn, "args": args, "want": want})


# ── buffer ──────────────────────────────────────────────────────────────────
NS = clip_buffer.NANOSECONDS
for n in range(60):
    window = rng.choice([5.0, 10.0, 30.0, 90.0])
    buf = clip_buffer.ClipBuffer(window_s=window)
    ops = []
    has_video = rng.random() < 0.85
    video = buf.add_video() if has_video else None
    names = ["Game", "Chat", "Mic"][:rng.randint(0, 3)]
    audio = [buf.add_audio(nm) for nm in names]
    t = rng.randint(0, 5) * NS
    gop = rng.choice([15, 30, 60, 120])
    k = 0
    for _ in range(rng.randint(0, 900)):
        t += rng.choice([16_666_666, 33_333_333, 20_000_000, 100_000_000, 2 * NS if rng.random() < 0.01 else 10_000_000])
        if video is not None and rng.random() < 0.6:
            kf = k % gop == 0
            k += 1
            pts = t - (rng.randint(1, 50_000_000) if rng.random() < 0.02 else 0)   # the odd late frame
            ops.append(["video", "video", pts, kf])
            video.push(clip_buffer.Frame(pts=pts, payload=b"", keyframe=kf))
        for tr in audio:
            if rng.random() < 0.7:
                ops.append(["audio", tr.name, t, True])
                tr.push(clip_buffer.Frame(pts=t, payload=b""))
    want = {"ready": buf.ready_s(), "now": buf.now_ns(), "tracks": {}}
    for tr in buf.tracks:
        want["tracks"][tr.name] = {
            "span": tr.span_ns, "latest": tr.latest_pts(), "rate": tr.rate_hz(), "rate1": tr.rate_hz(NS),
            "count": len(tr.frames)}
    takes = []
    for seconds in (0.5, 3.0, 10.0, 30.0, 120.0):
        got, actual = buf.take(seconds)
        takes.append({"seconds": seconds, "actual": actual,
                      "frames": {name: [f.pts for f in frames] for name, frames in got.items()}})
    want["takes"] = takes
    if video is not None:
        now = buf.now_ns()
        want["start_for"] = [[req, video.start_for(req, now)] for req in (NS, 5 * NS, 20 * NS, 200 * NS)]
    case("buffer", {"window": window, "video": has_video, "audio": names, "ops": ops}, want)

# ── library: naming ─────────────────────────────────────────────────────────
NAMES = ["clip_2026-01-02_03-04-05.mkv", "clip_2026-01-02_03-04-05_Counter-Strike_2.mkv",
         "my clip.mkv", "a.b.mkv", "clip_share.mp4", "clip_2026_share.mp4", "x_share_2.mp4",
         "foo.MKV", "noext", "trailing.", ".hidden.mkv", "clip_2026-01-02_03-04-05_share.mp4",
         "clip_2026-01-02_03-04-05_share_3.mp4", "ü game_share.mp4", "weird name_share (1).mp4"]
for name in NAMES:
    case("is_export", {"path": "/v/" + name}, clip_library.is_export(Path("/v/" + name)))
    case("clip_title", {"path": "/v/" + name}, clips_page.clip_title("/v/" + name))
for p in ["/v/clips/a.mkv", "/v/c l i p s/b.mkv", "/v/x/../y/c.mkv", "/v/clips/a.b.mkv", "/v/n"]:
    case("sidecars", {"path": p}, [str(s) for s in clip_library.sidecars(Path(p))])

# export_destination against a real folder, with collisions.
dest = Path(HOME) / "dest"
dest.mkdir()
for existing in ["a_share.mp4", "b_share.mp4", "b_share_2.mp4", "c d_share.mp4"]:
    (dest / existing).write_bytes(b"")
for src in ["/v/a.mkv", "/v/b.mkv", "/v/c d.mkv", "/v/e.mkv", "/v/a.b.mkv", "/v/n"]:
    for suffix in (".mp4", ".webm"):
        case("export_destination", {"source": src, "suffix": suffix, "dir": str(dest)},
             str(clip_library.export_destination(Path(src), suffix, dest)))

# list_clips: mtimes decide the order; exports and other files are left out.
lib = Path(HOME) / "lib"
lib.mkdir()
files = {"clip_1.mkv": 100, "clip_2.mkv": 300, "renamed.mkv": 200, "clip_1_share.mp4": 400,
         "notes.txt": 500, "UPPER.MKV": 250, "sub": None, "old.mkv": 50}
for name, mtime in files.items():
    p = lib / name
    if mtime is None:
        p.mkdir()
        continue
    p.write_bytes(b"x")
    os.utime(p, ns=(mtime * NS, mtime * NS))
case("list_clips", {"dir": str(lib), "files": files}, [p.name for p in clip_library.list_clips(lib)])

# trim / mix sidecars: the exact bytes written, and what is read back.
clipdir = Path(HOME) / "clips"
clipdir.mkdir()
for i in range(25):
    clip = clipdir / f"t{i}.mkv"
    s = round(rng.uniform(-2, 40), rng.choice([0, 1, 3, 6]))
    e = round(s + rng.uniform(-1, 30), rng.choice([0, 2, 5]))
    ok = clip_library.write_trim(clip, s, e)
    side = clip_library.trim_sidecar(clip)
    case("trim", {"clip": str(clip), "start": s, "end": e},
         {"ok": ok, "file": side.read_text() if side.exists() else None,
          "read": list(clip_library.read_trim(clip) or []) or None})
for raw in ['{"start": 1, "end": 2}', '{"start": "x", "end": 2}', '[]', 'nope', '{"start": 5, "end": 1}',
            '{"start": 1.5}', '{"start": -1, "end": 3.25}', '{"start": true, "end": 4}']:
    clip = clipdir / "raw.mkv"
    side = clip_library.trim_sidecar(clip)
    side.parent.mkdir(parents=True, exist_ok=True)
    side.write_text(raw)
    r = clip_library.read_trim(clip)
    case("read_trim", {"clip": str(clip), "raw": raw}, list(r) if r else None)
for i in range(20):
    clip = clipdir / f"m{i}.mkv"
    mix = {}
    for name in rng.sample(["Game", "Chat", "Mic", "Media", "Aux", "Ünï"], rng.randint(0, 5)):
        mix[name] = (round(rng.uniform(-0.5, 2.0), rng.choice([0, 2, 4])), rng.random() < 0.3)
    ok = clip_library.write_mix(clip, mix)
    side = clip_library.mix_sidecar(clip)
    read = clip_library.read_mix(clip)
    case("mix", {"clip": str(clip), "mix": [[k, v, m] for k, (v, m) in mix.items()]},
         {"ok": ok, "file": side.read_text() if side.exists() else None,
          "read": [[k, v, m] for k, (v, m) in read.items()]})

# ── export ──────────────────────────────────────────────────────────────────
for _ in range(80):
    target = rng.choice([5.0, 8.0, 10.0, 25.0, 50.0, 100.0, 1.0, 0.5])
    dur = rng.choice([0.0, 0.1, 1.0, 5.0, 10.0, 30.0, 60.0, 300.0, rng.uniform(0, 400)])
    tracks = rng.randint(0, 5)
    try:
        want = {"kbps": clip_export.video_bitrate_kbps(target, dur, tracks)}
    except ValueError as exc:
        want = {"error": str(exc)}
    case("bitrate", {"target": target, "duration": dur, "tracks": tracks}, want)
for _ in range(80):
    tracks = [clip_export.TrackMix(name=n, volume=round(rng.uniform(0, 1.5), rng.choice([1, 4])),
                                   muted=rng.random() < 0.25)
              for n in ["Game", "Chat", "Mic", "Media"][:rng.randint(0, 4)]]
    start = round(rng.uniform(0, 20), rng.choice([0, 1, 3]))
    plan = clip_export.ExportPlan(
        source=Path(rng.choice(["/v/a.mkv", "/v/c d.mkv"])), destination=Path("/v/out/x_share.mp4"),
        start_s=start, end_s=round(start + rng.uniform(-1, 40), 2),
        target_mb=rng.choice([None, None, 10.0, 25.0, 1.0]), tracks=tracks,
        fps=rng.choice([None, None, 15, 30, 60]))
    encoder = rng.choice(["libx264", "h264_nvenc"])
    try:
        want = {"argv": clip_export.build_command(plan, encoder)}
    except ValueError as exc:
        want = {"error": str(exc)}
    case("build_command", {"source": str(plan.source), "dest": str(plan.destination), "start": plan.start_s,
                           "end": plan.end_s, "target": plan.target_mb or 0, "fps": plan.fps or 0,
                           "encoder": encoder, "tracks": [[t.name, t.volume, t.muted] for t in tracks]}, want)

# ── thumbnails ──────────────────────────────────────────────────────────────
thumbdir = Path(HOME) / "thumbsrc"
thumbdir.mkdir()
for i, (name, mtime) in enumerate([("a.mkv", 1_700_000_000_123_456_789), ("b c.mkv", 5), ("é.mkv", 99)]):
    p = thumbdir / name
    p.write_bytes(b"")
    os.utime(p, ns=(mtime, mtime))
    for width in (320, 208, 1):
        case("thumb_cache", {"clip": str(p), "mtime_ns": mtime, "width": width},
             str(clip_thumbs.cache_path(p, width)))
for clip, dest_, width, off in [("/v/a.mkv", "/c/x.jpg", 320, 5.0), ("/v/b c.mkv", "/c/y.jpg", 208, 0.0),
                                ("/v/a.mkv", "/c/z.jpg", 99, 1.23456)]:
    case("thumb_command", {"clip": clip, "dest": dest_, "width": width, "offset": off},
         clip_thumbs.build_command(Path(clip), Path(dest_), width, off))

# ── capture helpers ─────────────────────────────────────────────────────────
APPS = ["Counter-Strike 2", "steam", "Steam", "firefox", "Firefox", "Discord", "WEBRTC VoiceEngine",
        "wine64-preloader", "cs2", "Chromium", "speech-dispatcher", "", "  ", "game_name", "hl2_linux",
        "ALSA plug-in [java]", "PulseAudio Volume Control", "obs", "Spotify", "mpv", "Cyberpunk 2077"]
for app in APPS:
    case("is_not_a_game", {"name": app}, clip_capture._is_not_a_game(app))
    case("track_label", {"app": app}, clip_capture._track_label(app))
for track in ["Game", "Chat", "Mic", "Media", "Aux", "game_audio", "my_mic_2", "x", "ÉTÉ_çà", "o'neil_x"]:
    case("capture_stream_properties", {"track": track}, clip_capture.capture_stream_properties(track))
    case("track_title", {"track": track}, clip_capture._track_title(track))
for _ in range(25):
    tracks = [(rng.choice(["Game", "Chat", "Mic", "Game", "Media"]), f"src{rng.randint(0, 4)}")
              for _ in range(rng.randint(0, 6))]
    case("unique_tracks", {"tracks": tracks}, [list(t) for t in clip_capture._unique_tracks(tracks)])
for gl in (False, True):
    for fps in (15, 30, 60, 144):
        case("convert_chain", {"gl": gl, "fps": fps}, clip_capture.convert_chain(gl, fps))
for src, conv, enc in [("pipewiresrc fd=3 path=42", "videoconvert", "x264enc"), ("ximagesrc", "a ! b", "nvh264enc gop-size=60")]:
    case("video_branch", {"source": src, "convert": conv, "encoder": enc}, clip_capture.video_branch(src, conv, enc))

# ── token file ──────────────────────────────────────────────────────────────
portal = clip_capture.ScreenCastPortal
steps = [("save", "tok1", False, None), ("load", None, False, None), ("load", None, True, None),
         ("save", "tok2", True, "Game A"), ("load", None, True, "Game A"), ("load", None, True, "Game B"),
         ("load", None, False, None), ("save", "tok3", True, "Game B"), ("save", "tok4", True, None),
         ("load", None, True, "Game B"), ("load", None, True, None), ("save", "tok5", False, "X"),
         ("load", None, False, "X"), ("load", None, True, "Game A")]
log = []
for op, tok, window, game in steps:
    if op == "save":
        portal._save_token(tok, window, game)
        log.append(clip_capture.TOKEN_FILE.read_text())
    else:
        log.append(portal._load_token(window, game))
case("tokens", {"steps": [list(s) for s in steps]}, log)

# ── page texts ──────────────────────────────────────────────────────────────
for size in [0, 1, 1023, 1024, 527_360, 1024 * 1024 - 1, 1024 * 1024, 5_500_000, 10 * 1024 * 1024 - 1,
             10 * 1024 * 1024, 123_456_789, 1536, 2560]:
    case("clip_size", {"size": size}, clips_page.clip_size(size))
for mtime in [0, 1_700_000_000.5, 1_800_000_000]:
    case("clip_caption", {"mtime": mtime, "size": 2_000_000}, clips_page.clip_caption(mtime, 2_000_000))
for rec in [None, 14.6, 15.0, 15.5, 16.5, 17.0, 29.5, 30.4, 45.0, 59.9, 60.0, 75.0, 2.5]:
    case("fps_options", {"recorded": rec}, [[label, value] for label, value in clip_editor.fps_options(rec)])
for pos in [0, 1, 25, 50, 67, 71, 99, 100, -5, 150]:
    case("slider_gain", {"position": pos}, clip_editor.slider_gain(pos))
for gain in [0.0, 0.0001, 0.25, 0.5, 0.5041, 1.0, 1.5, -1.0, 0.06]:
    case("slider_position", {"gain": gain}, clip_editor.slider_position(gain))
for n in [0, 1, 2, 7]:
    case("context_actions", {"n": n}, [list(a) for a in clips_page.ClipsPage.context_actions(n)])

# ── setup ───────────────────────────────────────────────────────────────────
ARGVS = [["pacman", "-S", "--needed", "--noconfirm", "ffmpeg", "gst-plugins-good"],
         ["apt-get", "install", "-y", "ffmpeg", "gstreamer1.0-plugins-good"],
         ["dnf", "install", "-y", "ffmpeg-free", "x y"], ["zypper", "--non-interactive", "install", "ffmpeg"],
         ["pacman", "-Rns", "--noconfirm", "ffmpeg"], []]
for argv in ARGVS:
    case("packages_in", {"argv": argv}, clips_setup.packages_in(argv))
for argvs in [[], ARGVS[:1], ARGVS[:2], [ARGVS[2]], [ARGVS[0], ARGVS[0]], [ARGVS[4], ARGVS[0]]]:
    case("manual_command", {"argvs": argvs}, clips_setup.manual_command(argvs))
OUTPUTS = ["", "error: failed to prepare transaction (could not satisfy dependencies)\n:: unable to satisfy dependency 'x'",
           "E: Unable to correct problems, you have held broken packages.\n", "ok\n\n  last line  \n\n",
           "error: target not found: foo", "Problem: conflicting requests\n - nothing provides libx",
           "warning: x\nerror: failed to commit transaction (conflicting files)", "one line"]
for out in OUTPUTS:
    case("last_line", {"output": out}, clips_setup.last_line(out))
    case("dependency_conflict", {"output": out}, clips_setup.looks_like_dependency_conflict(out))

real_run, real_which = subprocess.run, shutil.which
import arctis_sound_manager.container as container  # noqa: E402
for keep in (False, True):
    for argvs in [ARGVS[:2], [ARGVS[2]], [ARGVS[4], ARGVS[0]]]:
        seen = []
        subprocess.run = lambda argv, **kw: (seen.append(argv), subprocess.CompletedProcess(argv, 0, "", ""))[1]
        clips_setup.shutil.which = lambda name: "/usr/bin/" + name
        container.running_in_container = lambda: False
        clips_setup.run_batch(argvs, keep_going=keep)
        case("batch_argv", {"argvs": argvs, "keep": keep}, seen[0])
subprocess.run, shutil.which = real_run, real_which

out = {"home": HOME, "cases": cases}
(HERE / "parity.json.gz").write_bytes(gzip.compress(json.dumps(out, ensure_ascii=False, sort_keys=True).encode()))
shutil.rmtree(HOME, ignore_errors=True)
print(f"wrote {len(cases)} cases")
