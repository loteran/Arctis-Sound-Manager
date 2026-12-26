#!/usr/bin/env python3
"""Calls the endpoints of two GUIs and compares what they answer and do.

  compare.py <daemon> <gui a> <gui b> [reads|writes|sonar|bench]

Each GUI runs in a tools/sandbox.sh of its own: its own PipeWire, session bus
and HOME, no network, and stand-ins for the desktop's programs. All binaries
have to be in one directory below the repository or given by IN=<dir>.
"""
import base64, difflib, http.client, json, os, pathlib, re, subprocess, sys, threading, time

HERE = pathlib.Path(__file__).resolve()
REPO = HERE.parents[4]
HOME = pathlib.Path(os.environ["HOME"])
CONFIG = HOME / ".config/arctis_manager"
STUBS = pathlib.Path("/tmp/stubs")
ARGV = pathlib.Path("/tmp/argv.log")

STUB = """#!/bin/bash
printf '%s\\n' "${0##*/} $*" >> /tmp/argv.log
case "${0##*/} $*" in
  "systemctl --user restart"*filter-chain*|"systemctl --user start"*filter-chain*)
    kill $(cat /tmp/fc.pid 2>/dev/null) 2>/dev/null; sleep .1
    setsid pipewire -c filter-chain.conf >/tmp/fc.log 2>&1 </dev/null & echo $! > /tmp/fc.pid; sleep .3;;
  "systemctl --user stop"*filter-chain*) kill $(cat /tmp/fc.pid 2>/dev/null) 2>/dev/null;;
  "systemctl --user is-active"*) kill -0 $(cat /tmp/fc.pid 2>/dev/null) 2>/dev/null && echo active || { echo inactive; exit 3; };;
  "systemctl --user show"*) echo NRestarts=0; echo 0;;
  zenity*) echo /tmp/picked.json;;
  kdialog*) exit 1;;
  gh*) exit 1;;
  asm-cli*) echo "wrote rules"; exit 3;;
esac
exit 0
"""


def fixture():
    STUBS.mkdir()
    for name in ("systemctl xdg-open zenity kdialog notify-send gh pkexec wl-copy asm-cli asm-setup dbus-send "
                 "konsole gnome-terminal gio").split():
        (STUBS / name).write_text(STUB)
        (STUBS / name).chmod(0o755)
    files = {
        "settings/general_settings.yaml": "theme: dark\noled_brightness: 4\nhidden_channels: [chat]\naux_enabled: true\n"
                                          "external_output_device: ''\n",
        ".sonar_favorites_game.json": '["Flat", "Mine"]',
        ".sonar_preset_game": "Mine",
        "sonar_presets/Mine [Game].json": json.dumps({
            "parametricEQ": {"filter1": {"enabled": True, "qFactor": 1, "frequency": 90, "gain": 4, "type": "peakingEQ"},
                             "filter2": {"enabled": True, "qFactor": 0.7, "frequency": 8000, "gain": -2.5, "type": "highShelving"}},
            "settings": {"spatial": {"enabled": True, "immersion": 20}, "boost": {"enabled": True, "db": 2}}}),
        "sonar_presets_community/Theirs [Chat].json": json.dumps({
            "parametricEQ": {"filter1": {"enabled": True, "qFactor": 1, "frequency": 200, "gain": 1, "type": "peakingEQ"}},
            "virtualAudioDevice": {"channel": "x y", "device": "é"}}, ensure_ascii=False),
        "sonar_macro_game.json": '{"basses": 1.5, "voix": 0.0, "aigus": -1.0}',
        "eq_bands.json": "[20, 21, 22, 23, 24, 20, 20, 20, 20, 20]",
        "eq_presets.json": '{"Bass": [30, 28, 26, 20, 20, 20, 20, 20, 20, 20]}',
        "channel_output_devices.json": '{"chat": "alsa_output.tv"}',
        "routing_overrides.json": '{"other": "Arctis_Chat"}',
    }
    for name, text in files.items():
        p = CONFIG / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    clips = HOME / "Videos/ASM Clips"
    clips.mkdir(parents=True)
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=s=320x180:r=30:d=4", "-f", "lavfi", "-i",
                    "sine=d=4", "-c:v", "libx264", "-g", "30", "-c:a", "aac", "-fflags", "+bitexact", str(clips / "clip_20260101-120000_A.mkv")], check=False)
    for f in clips.iterdir():
        os.utime(f, (1767265200, 1767265200))


class Gui:
    def __init__(self, url):
        self.host, query = re.match(r"http://([^/]+)/\?(.*)", url).groups()
        self.token = query.removeprefix("t=")
        self.events, self.log = [], []
        self.files = self.snapshot()
        threading.Thread(target=self.listen, daemon=True).start()
        time.sleep(.2)

    def request(self, method, path, body=None, headers=None, timeout=100):
        c = http.client.HTTPConnection(self.host, timeout=timeout)
        c.request(method, path, body, {"Cookie": f"asm={self.token}", **(headers or {})})
        return c.getresponse()

    def listen(self):
        r = self.request("GET", "/events")
        name = ""
        while line := r.fp.readline().decode():
            if line.startswith("event: "):
                name = line[7:].strip()
            elif line.startswith("data: "):
                self.events.append((name, json.loads(line[6:])))

    def snapshot(self):
        out = {}
        for d in (CONFIG, HOME / ".config/pipewire", HOME / ".config/autostart", HOME / ".local/state", HOME / "Videos",
                  pathlib.Path("/tmp/out")):
            for f in d.rglob("*"):
                if f.is_file() and not {"pipx", "wireplumber"} & {*f.parts}:
                    data = f.read_bytes()
                    out[str(f)] = data.decode("utf8", "replace") if len(data) < 200_000 and f.suffix != ".mkv" else "<big>"
        return out

    def call(self, name, args=None, wait=0.0, only=None, raw=None):
        """`only` names the keys to compare where the rest differs by nature."""
        body = raw if raw is not None else ("" if args is None else json.dumps(args))
        start = time.time()
        r = self.request("POST", f"/api/{name}", body.encode())
        text = r.read().decode()
        took = time.time() - start
        time.sleep(wait)
        files = self.snapshot()
        changed = {k: files.get(k) for k in files.keys() | self.files.keys() if files.get(k) != self.files.get(k)}
        self.files = files
        argv = sorted(ARGV.read_text().splitlines()) if ARGV.exists() else []
        ARGV.write_text("")
        try:
            answer = json.loads(text)
        except ValueError:
            answer = {"not JSON": text}
        result = answer.get("result")
        if only is not None and isinstance(result, dict):
            answer["result"] = {"keys": sorted(result), **{k: result.get(k) for k in only}}
        self.log.append({"call": f"{name} {body[:300]}", "status": r.status, "type": r.getheader("Content-Type"),
                         "answer": answer, "files": changed, "argv": argv, "took": round(took, 2)})
        return result

    def fetch(self, path, method="GET", headers=None, show=None):
        r = self.request(method, path, None, headers)
        data = r.read()
        names = ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges", "Cache-Control", "Last-Modified",
                 "Location", "X-Content-Type-Options")
        self.log.append({"call": f"{method} {show or path} {headers or ''}", "status": r.status,
                         "headers": {n: r.getheader(n) for n in names}, "size": len(data), "sum": hash(data)})


def reads(g):
    for path in ["/", "/index.html", "/app.js", "/style.css", "/pages/home.js", "/pages/none.js", "/img/", "/img/../x", "/x",
                 "/favicon.ico"]:
        g.fetch(path)
    for img in sorted((REPO / "src/arctis_sound_manager/gui/images").rglob("*"))[:40]:
        if img.is_file():
            g.fetch("/img/" + str(img.relative_to(REPO / "src/arctis_sound_manager/gui/images")).replace(" ", "%20"))
    plain = """app.info app.pending_import general.get i18n.load i18n.languages theme.list theme.meta clips.state clips.page
        clips.folder clips.library clips.context_actions clips.sync clips.install.probe clips.remove.preview equalizer.custom.list
        equalizer.mode equalizer.safemode equalizer.sonar.init headset.settings headset.probe_power headset.cards headset.tiles
        home.profiles home.stream_state home.mic_options home.health report.crash settings.autostart.get settings.startup
        settings.telemetry.get settings.udev.status settings.update.plan settings.update.check sysdeps.should_show no.such""".split()
    for name in plain:
        g.call(name)
        g.call(name, {})
    g.call("headset.probe_holders", only=[])
    g.call("headset.probe", only=["hint", "error", "has_replies"])
    settings = g.call("headset.settings")
    status = g.call("dbus", {"iface": "Status", "method": "GetStatus", "args": []})
    status = json.loads(status) if isinstance(status, str) else status
    g.call("headset.cards", {"settings": settings})
    g.call("headset.tiles", {"status": status})
    for lang in ["tr", "de", "../en", "xx", ""]:
        g.call("i18n.load", {"lang": lang})
    for theme in ["dark", "light", "nothing", "", "../x"]:
        g.call("theme.get", {"id": theme})
    g.call("dbus", {"iface": "Other", "method": "X"})
    g.call("dbus", {"iface": "Settings", "method": "NoSuchMethod"})
    g.call("dbus", {"iface": "Settings", "method": "GetSettings", "args": []})
    g.call("dbus", {"iface": "Status", "method": "GetHealth", "args": [], "timeout": 3})
    for ch in ["game", "media", "aux", "chat", "micro", "output", "x"]:
        g.call("equalizer.sonar.channel", {"channel": ch})
        g.call("equalizer.sonar.presets", {"channel": ch})
        g.call("equalizer.sonar.export", {"channel": ch, "name": "Mine" if ch == "game" else "Theirs"})
        g.call("home.output_options", {"channel": ch})
        g.call("home.preset_entries", {"channel": ch, "items": ["Flat", "Mine", "Theirs", "x"]})
    g.call("equalizer.sonar.export", {"channel": "chat", "name": "Theirs"})
    for general in [{"external_output_device": "TV"}, {"external_output_device": ""}, None]:
        g.call("home.poll", {"general": general, "physical_out": ""})
        time.sleep(.6)
    g.call("equalizer.outputs.refresh", {"physical_out": ""})
    g.call("equalizer.spatial.menu", {"channel": "game", "sonar_channel": "game", "name": "Mine"})
    g.call("home.icon", {"hint": ["", "firefox", ""], "name": "Firefox"})
    g.call("home.icon", {"hint": ["", "", ""], "name": "nothing like it"})
    g.call("report.build", {"traceback": "", "live": False, "snapshot_id": ""}, only=["gh_ready", "snapshot_id"])
    g.call("sysdeps.check", {"open": True})
    g.call("sysdeps.install", {"name": "nothing"})
    g.call("sysdeps.install.poll", {"id": "9"})
    g.call("settings.job.poll", {"id": "9", "offset": 0})
    for raw in ["{", "[]", "7", '"x"', "null", '{"channel": 5}', '{"channel": "game"} trailing', "\xff"]:
        g.call("equalizer.sonar.presets", raw=raw)
    clip = next((HOME / "Videos/ASM Clips").glob("*.mkv"))
    q = str(clip).replace(" ", "%20")
    for headers in [{}, {"Range": "bytes=0-"}, {"Range": "bytes=5-9"}, {"Range": "bytes=-7"}, {"Range": "bytes=99999999-"},
                    {"Range": "bytes=x"}, {"If-Modified-Since": "Thu, 01 Jan 2026 11:00:00 GMT"}]:
        g.fetch(f"/clips/file?p={q}", headers=headers)
    g.fetch(f"/clips/file?p={q}", method="HEAD")
    for bad in ["/etc/passwd", str(clip.parent).replace(" ", "%20") + "/../../../../../etc/passwd", "", "x", q + "x"]:
        g.fetch(f"/clips/file?p={bad}")
        g.fetch(f"/clips/thumb?p={bad}")
    g.fetch(f"/clips/thumb?p={q}&w=200")
    g.call("clips.thumb_data", {"path": str(clip)})


BANDS = [{"freq": 100, "gain": 3, "q": 1, "type": "peakingEQ", "enabled": True},
         {"freq": 5000.5, "gain": -2, "q": 0.7071, "type": "highShelving", "enabled": False}]


def writes(g):
    w = lambda name, args=None, wait=.15, **k: g.call(name, args, wait, **k)
    pathlib.Path("/tmp/out").mkdir()
    for name, value in [("theme", "light"), ("oled_brightness", 7), ("oled_brightness", 7.0), ("nonsense", 1), ("aux_enabled", True)]:
        w("general.set", {"name": name, "value": value})
    w("i18n.set", {"lang": "de"})
    w("i18n.set", {"lang": "../../x"})
    colors = {"BG_MAIN": "#010203", "ACCENT": "#AABBCC"}
    w("theme.save", {"label": "My Thème", "colors": colors})
    w("theme.save", {"label": "My Thème", "colors": colors, "id": "my_theme"})
    link = w("theme.export", {"name": "My Thème", "colors": colors})
    w("theme.import_link", {"url": (link or {}).get("link", "")})
    w("theme.import_link", {"url": "https://x"})
    w("theme.import_file", {"text": (link or {}).get("ini", ""), "stem": "file"})
    w("theme.import_file", {"path": "/no/file.ini"})
    w("theme.import_file", {"text": "junk", "stem": "junk"})
    w("theme.write_file", {"path": "/tmp/out/a.ini", "text": "é"})
    w("theme.write_file", {"path": "/no/such/a.ini", "text": "é"})
    w("theme.list")
    w("theme.delete", {"id": "my_theme"})
    w("theme.delete", {"id": "none"})
    w("settings.telemetry.set", {"value": True}, only=[])
    w("settings.autostart.set", {"enabled": True})
    w("settings.autostart.set", {"enabled": False})
    w("settings.pick_file", {"mode": "save", "title": "T", "path": "~/x.ini", "filter": "Themes (*.ini)"})
    w("settings.update.open_terminal", {"cmd": "echo hi"})
    w("settings.udev.run", {"mode": "nothing"})
    job = (w("settings.firstrun.start") or {}).get("job")
    w("settings.job.poll", {"id": job, "offset": 0})
    w("settings.job.kill", {"id": job})
    # Presets.
    save = {"channel": "game", "name": "Nëw/One", "bands": BANDS, "macros": [1, 0.5, -2], "quick": False}
    w("equalizer.sonar.save", save)
    w("equalizer.sonar.save", {**save, "quick": True, "name": ""})
    w("equalizer.sonar.save", {**save, "quick": True, "name": "Mine"})
    w("equalizer.sonar.save", {**save, "channel": "micro", "name": "Voice"})
    w("equalizer.sonar.save", {**save, "macros": [1]})
    for ch, name in [("game", "Mine"), ("game", "Nëw/One"), ("aux", "Flat"), ("chat", "Theirs"), ("micro", "Voice"), ("game", "none")]:
        w("equalizer.sonar.load", {"channel": ch, "name": name})
    w("equalizer.sonar.star", {"channel": "game", "name": "Nëw/One"})
    w("equalizer.sonar.favorites", {"channel": "game", "favs": ["Mine", "Nëw/One", "Flat"]})
    w("equalizer.sonar.macro", {"channel": "chat", "basses": 1, "voix": 0, "aigus": -2.5})
    w("equalizer.sonar.delete_custom", {"channel": "game", "name": "Nëw/One"})
    w("equalizer.sonar.preset_delete", {"channel": "chat", "name": "Theirs"})
    w("equalizer.sonar.preset_delete", {"channel": "chat", "name": "Flat"})
    # What goes with them.
    for key, value in [("immersion", 70), ("distance", 30.6), ("mode", "speakers"), ("enabled", False), ("auto", True), ("bad", 1)]:
        w("equalizer.spatial.set", {"channel": "media", "key": key, "value": value})
    w("equalizer.spatial.set", {"channel": "game", "key": "gain", "speaker": "FL", "value": 3})
    w("equalizer.spatial.set", {"channel": "game", "key": "reset_gains"})
    for op in ["save_preset", "save_all", "forget", "x"]:
        w("equalizer.spatial.tuning", {"op": op, "channel": "game", "sonar_channel": "game", "name": "Mine"})
    w("equalizer.boost.set", {"enabled": True, "db": 6})
    w("equalizer.boost.set", {"db": 2.5})
    w("equalizer.smart.set", {"enabled": True, "level": 50, "loudness": "loud"})
    w("equalizer.micro.set", {"changes": [["noiseCanceling", "enabled", True], ["noiseGate", "value", -40], ["compressor", "value", 1]]})
    w("equalizer.micro.set", {"changes": [["noiseGate", "x", 1]]})
    w("equalizer.output.passthrough", {"enabled": True})
    w("equalizer.output.passthrough", {"enabled": False})
    w("equalizer.guard.set", {"enabled": True, "channels": ["media", "chat"]})
    w("equalizer.autogame.set", {"enabled": True})
    w("equalizer.custom.save", {"name": "Tën", "bands": list(range(10))})
    w("equalizer.custom.delete", {"name": "Bass"})
    w("equalizer.custom.list")
    # Sharing.
    preset = json.dumps({"parametricEQ": {"filter1": {"enabled": True, "qFactor": 1, "frequency": 90, "gain": 4, "type": "peakingEQ"}}})
    for name, text in [("Café.json", preset), ("Café.json", preset), ("a.json", '{"name": "W/x", "virtualAudioDevice": "mic", "data": %s}' % preset),
                       ("b.json", "{"), ("c.json", "[]"), ("d.json", "{}"), ("e.json", '{"parametricEQ": {"filter2": {}}}')]:
        w("equalizer.import.file", {"channel": "chat", "filename": name, "text": text}, only=["ok", "name", "tag", "error_key"])
    link = "arctis-asm://import?data=" + base64.urlsafe_b64encode(
        json.dumps({"name": "Lïnk", "virtualAudioDevice": "output", "data": json.loads(preset)}).encode()).decode().rstrip("=")
    for url in [link, "", "https://x", "arctis-asm://import", "arctis-asm://import?data=e30",
                "https://www.steelseries.com/deeplink?url=" + base64.b64encode(b"http://x").decode()]:
        w("equalizer.import.link", {"channel": "game", "url": url}, only=["ok", "name", "tag", "error_key"])
    w("equalizer.open_url", {"url": "https://example.com"})
    w("equalizer.open_url", {"url": "file:///etc/passwd"})
    # Home.
    w("home.chatmix_toggle", {"channel": "media", "enabled": False}, .4)
    w("home.set_setting", {"name": "aux_enabled", "value": True, "notify": False})
    w("home.set_setting", {"name": "theme", "value": "x", "notify": False})
    w("home.set_channel_visible", {"channel": "game", "visible": False})
    w("home.stream_set", {"channel": "game", "volume": 40, "muted": True}, .4)
    w("home.dismiss_app", {"key": "player"})
    w("home.poll", {"general": {}, "physical_out": ""})
    w("home.unhide_all")
    w("home.set_volume", {"card": "game", "value": 40}, .4)
    w("home.set_volume", {"card": "x", "value": 40})
    w("home.chatmix_apply", {"position": 30})
    poll = w("home.poll", {"general": {}, "physical_out": ""}) or {}
    for rows in list((poll.get("apps") or {}).values()) + [poll.get("unassigned") or []]:
        for row in rows[:1]:
            w("home.move_stream", {"si": row.get("si", row.get("si_index")), "app": "player", "pid": 0, "target": "Arctis_Chat"}, .4)
    w("home.output_pick", {"channel": "game", "id": "alsa_output.tv"}, .5)
    w("home.output_pick", {"channel": "game", "id": ""}, .5)
    w("home.output_pick", {"channel": "chat", "id": "none"})
    w("home.output_pick", {"channel": "output", "id": "alsa_output.dac"}, .5)
    w("home.mic_pick", {"id": "__manual__"}, .5)
    w("home.mic_options")
    w("equalizer.outputs.pick", {"id": "alsa_output.tv"}, .5)
    w("equalizer.outputs.pick", {"id": ""})
    w("equalizer.outputs.channel", {"channel": "media", "id": "alsa_output.dac"}, .5)
    parts = {"volumes": True, "spatial": True, "eq_mode": True, "output_devices": True}
    w("home.profile_save", {"name": " Nïght Mode ", **parts})
    w("home.profile_save", {"name": "Little"})
    w("home.profile_save", {"name": " "})
    w("home.profiles")
    w("home.profile_apply", {"name": "Nïght Mode"}, 1)
    w("home.profile_apply", {"name": "none"})
    w("home.profile_update")
    w("home.profile_delete", {"name": "Little"})
    # Clips.
    clip = str(next((HOME / "Videos/ASM Clips").glob("*.mkv")))
    g.call("clips.editor.open", {"path": clip}, .15)
    # Its number is the first one given.
    span = {"id": "1", "start": 0.5, "end": 2.5, "mix": [{"level": 80, "muted": False}]}
    w("clips.editor.split", {"id": "1"}, only=[])
    w("clips.editor.scan", {"id": "1"})
    w("clips.editor.scan", {"id": "9"})
    for target, length in [(10, 5), (0, 5), (0.1, 500), (8, 0)]:
        w("clips.editor.estimate", {"target": target, "length": length, "tracks": 1})
    w("clips.editor.remember", span)
    for target, fps in [(0, 0), (1, 15)]:
        out = w("clips.editor.export", {**span, "target": target, "fps": fps}) or {}
        w("clips.share.copy", {"path": out.get("path")})
        w("clips.share.folder", {"path": out.get("path")})
    w("clips.share.copy", {"path": "/etc/passwd"})
    w("clips.editor.close", {**span, "remember": True})
    w("clips.rename", {"path": clip, "stem": "a/b"})
    w("clips.rename", {"path": clip, "stem": "Bettër"})
    w("clips.rename", {"path": "/etc/passwd", "stem": "x"})
    w("clips.delete", {"paths": ["/etc/passwd"]})
    w("clips.folder.set", {"path": "/tmp/out"})
    w("clips.folder.set", {"path": "/no/such"})
    w("clips.folder.set", {"path": None})
    w("clips.toggle")
    w("sysdeps.skip")
    w("sysdeps.should_show")
    w("report.open_folder", {"path": "/etc/passwd"})
    w("report.clear_crash")
    w("report.open_github", {"description": "It broke", "traceback": "T", "is_crash": True, "snapshot_id": ""}, only=["too_long"])
    w("report.submit_gh", {"description": "It broke", "traceback": "T", "snapshot_id": ""}, only=["issue_url"])
    w("equalizer.mode.force_sonar")
    w("equalizer.export.save", {"name": "a/b", "text": "{}", "title": "T"})
    w("settings.udev.rewrite")
    w("settings.udev.run", {"mode": "write"})
    w("home.repair", only=["ok", "error"])
    w("dac.weather", {"enabled": False, "location": "", "units": "celsius"})
    w("clips.power_off")
    w("clips.page")


def sonar(g):
    """The parts that rebuild the audio graph."""
    w = lambda name, args=None, wait=.3, **k: g.call(name, args, wait, **k)
    def toggle():
        ends = lambda: sum(d.get("kind") == "toggle-done" for n, d in g.events if n == "equalizer")
        before, end = ends(), time.time() + 40
        w("equalizer.mode.toggle", wait=0)
        while time.time() < end and ends() == before:
            time.sleep(.1)
        w("equalizer.mode", wait=1)

    toggle()
    tone = {"basses": 1, "voix": 0, "aigus": 0}
    for ch in ["game", "chat", "output", "micro"]:
        w("equalizer.apply", {"channel": ch, "bands": BANDS, **tone})
        louder = [{**b, "gain": b["gain"] + 2} for b in BANDS]
        w("equalizer.apply", {"channel": ch, "bands": louder, **tone})
    w("equalizer.apply", {"channel": "x", "bands": BANDS, **tone})
    w("equalizer.apply_preset", {"channel": "game", "name": "Flat"})
    w("equalizer.apply_preset", {"channel": "game", "name": "none"})
    w("equalizer.apply_all")
    w("equalizer.apply_all_from_files")
    w("home.poll", {"general": {}, "physical_out": ""})
    w("home.output_pick", {"channel": "output", "id": "alsa_output.dac"}, 1)
    w("equalizer.sonar.init")
    w("equalizer.safemode.reset")
    time.sleep(3)
    toggle()
    w("home.poll", {"general": {}, "physical_out": ""})


def inside(daemon, gui, part):
    fixture()
    env = {**os.environ, "PATH": f"{STUBS}:{os.environ['PATH']}", "ASM_NO_CLIP_RECORDER": "1", "LANG": "en_US.UTF-8"}
    data = REPO / "src/arctis_sound_manager"
    for name, d in {"ASM_DEVICES_DIR": "devices", "ASM_GUI_IMAGES": "gui/images", "ASM_GUI_PRESETS": "gui/presets",
                    "ASM_HRIR_DIR": "hrir_assets", "ASM_LANG_DIR": "lang"}.items():
        env[name] = str(data / d)
    quiet = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    for name, nick in [("alsa_output.tv", "TV"), ("alsa_output.dac", "DAC"), ("Arctis_Game", "G"), ("Arctis_Chat", "C"),
                       ("Arctis_Media", "M")]:
        props = f"device.description={nick} node.nick={nick} device.api=alsa device.class=sound"
        subprocess.run(["pactl", "load-module", "module-null-sink", f"sink_name={name}", f"sink_properties={props}"], **quiet)
    subprocess.Popen(["pacat", "--playback", "--raw", "--client-name=player", "--device=Arctis_Game", "/dev/zero"], **quiet)
    subprocess.Popen([daemon], env=env, stdout=open("/tmp/daemon.log", "w"), stderr=subprocess.STDOUT)
    time.sleep(3)
    process = subprocess.Popen([gui, "--serve-only"], env=env, stdout=subprocess.PIPE, stderr=open("/tmp/gui.log", "w"), text=True)
    url = next(l for l in process.stdout if "http://" in l).strip()
    g = Gui(url[url.index("http"):])
    ARGV.write_text("")
    if part == "bench":
        return bench(g, process.pid)
    globals()[part](g)
    time.sleep(.5)
    print(json.dumps({"log": g.log, "events": g.events, "gui": pathlib.Path("/tmp/gui.log").read_text()[-4000:]}))


def bench(g, pid):
    """The cost of the open Channels page: two polls a second."""
    ticks = lambda: sum(map(int, pathlib.Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[11:15]))
    args = json.dumps({"general": {"external_output_device": "TV"}, "physical_out": ""}).encode()
    for _ in range(4):
        g.request("POST", "/api/home.poll", args).read()
    out = {}
    for name, poll in [("idle", False), ("polling", True)]:
        start, n = ticks(), 0
        end = time.time() + 15
        while time.time() < end:
            if poll:
                g.request("POST", "/api/home.poll", args).read()
                n += 1
            time.sleep(.5)
        out[name] = {"cpu %": round((ticks() - start) / 15, 2), "polls": n}
    status = pathlib.Path(f"/proc/{pid}/status").read_text()
    out["threads"] = int(re.search(r"Threads:\s+(\d+)", status)[1])
    out["rss MB"] = int(re.search(r"VmRSS:\s+(\d+)", status)[1]) // 1024
    print(json.dumps(out))


# ── outside ─────────────────────────────────────────────────────────────────

def start(daemon, gui, part):
    argv = [REPO / "rust/tools/sandbox.sh", "bwrap", "--dev-bind", "/", "/", "--unshare-net", "--die-with-parent",
            sys.executable, HERE, "--inside", daemon, gui, part]
    return subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            env={**os.environ, "PYTHONHASHSEED": "0", "PYTHONDONTWRITEBYTECODE": "1"})


def normal(v):
    """Without what no page can tell apart, or what differs from run to run."""
    if isinstance(v, dict):
        return {k: normal(x) for k, x in sorted(v.items()) if k not in ("took", "si", "si_index", "pid")}
    if isinstance(v, list):
        return [normal(x) for x in v]
    if isinstance(v, float) and v == int(v):
        return int(v)
    if isinstance(v, str):
        return re.sub(r"(/tmp/|file\?p=%2Ftmp%2F)[\w.-]*asm[\w.-]*", r"\1TMP", v)
    return v


def main():
    daemon, *guis = [str(pathlib.Path(p)) for p in sys.argv[1:4]]
    parts = sys.argv[4:] or ["reads", "writes", "sonar"]
    running = {(part, i): start(daemon, gui, part) for part in parts for i, gui in enumerate(guis)}
    done = {}
    for key, p in running.items():
        out, err = p.communicate()
        try:
            done[key] = json.loads(out)
        except ValueError:
            sys.exit(f"{key}: no result\n{out[-1000:]}\n{err[-3000:]}")
    differ = 0
    for part in parts:
        if part == "bench":
            print(done[part, 0], done[part, 1], sep="\n")
            continue
        a, b = done[part, 0], done[part, 1]
        if dump := os.environ.get("DUMP"):
            for i, d in enumerate((a, b)):
                pathlib.Path(dump, f"{part}-{i}.json").write_text(json.dumps(d, indent=1, ensure_ascii=False))
        show = lambda d: json.dumps(normal(d), indent=1, ensure_ascii=False).splitlines()
        for x, y in zip(a["log"], b["log"], strict=True):
            if normal(x) != normal(y):
                differ += 1
                print(f"── {part}: {x['call'][:200]}")
                print("\n".join(l[:300] for l in list(difflib.unified_diff(show(x), show(y), lineterm="", n=1))[2:40]))
        events = [sorted(json.dumps(normal(e), ensure_ascii=False) for e in d["events"]) for d in (a, b)]
        for line in list(difflib.unified_diff(*events, lineterm="", n=0))[2:]:
            print(f"── {part}: event {line[:300]}")
        slow = sorted(((y["took"], x["took"], x["call"][:60]) for x, y in zip(a["log"], b["log"]) if "took" in y), reverse=True)[:4]
        print(f"{part}: {len(a['log'])} requests, {differ} differ so far; slowest (b, a): {slow}")


if __name__ == "__main__":
    if sys.argv[1] == "--inside":
        inside(*sys.argv[2:])
    else:
        main()
