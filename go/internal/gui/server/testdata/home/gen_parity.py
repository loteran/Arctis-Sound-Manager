"""Records the Python Channels page's pure logic for api_home_test.go.

Run from the repo root with a throwaway HOME (nothing here writes, but the
modules resolve paths under it at import time):

    HOME=$(mktemp -d) QT_QPA_PLATFORM=offscreen PYTHONPATH=src \
        python3 go/internal/gui/server/testdata/home/gen_parity.py
"""
import json
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path
from types import SimpleNamespace as NS

from arctis_sound_manager.gui import home_page as hp
from arctis_sound_manager.gui.health_strip import health_view
from arctis_sound_manager.gui.output_selector import _short
from arctis_sound_manager import output_balance as ob
from arctis_sound_manager.output_memory import OutputMemory
from arctis_sound_manager.profile_manager import Profile

out = {}

out["to_pct"] = [[p, *hp.chatmix_bar_to_percentages(p)] for p in range(-5, 106)]
out["to_pos"] = [[a, b, hp.chatmix_percentages_to_bar_position(a, b)]
                 for a in range(-10, 111, 7) for b in range(-10, 111, 9)]
pos_cases = [
    ({"game": 80, "media": 60, "aux": None}, 100, ["game", "media"]),
    ({"game": 81, "media": 60}, 30, ["game", "media"]),
    ({"game": None}, 50, ["game"]),
    ({"game": 70}, None, ["game"]),
    ({"game": 100, "media": 25, "aux": 0}, 100, ["game", "media", "aux"]),
    ({"game": 33, "media": 34}, 100, ["game", "media"]),
]
out["bar_pos"] = [{"levels": l, "chat": c, "channels": ch, "pos": hp.chatmix_bar_position(l, c, ch)}
                  for l, c, ch in pos_cases]
out["card_min_width"] = [[n, hp.card_min_width(n)] for n in range(0, 12)]

props_cases = [
    {"application.name": "Firefox"},
    {"application.name": "  Chromium ", "application.process.binary": "/usr/lib/chromium/chromium"},
    {"application.name": "WEBRTC VoiceEngine", "application.process.binary": "discord"},
    {"application.name": "Playback", "node.name": "x"},
    {"node.name": " mpv-node "},
    {},
    {"application.name": "AudioStream", "application.process.binary": "élan"},
]
out["friendly"] = [[p, hp.HomePage._friendly_app_name(p)] for p in props_cases]

# _update_apps / _collect_unassigned on fake pulsectl objects.
fake = NS(_friendly_app_name=hp.HomePage._friendly_app_name,
          _INTERNAL_BINARIES=hp.HomePage._INTERNAL_BINARIES,
          _INTERNAL_MEDIA_HINTS=hp.HomePage._INTERNAL_MEDIA_HINTS,
          _hidden_apps={"spotify"})
fake._channel_sink_indices = lambda sinks, ext: hp.HomePage._channel_sink_indices(fake, sinks, ext)
sinks = [
    NS(index=1, name="Arctis_Game", description="Game"),
    NS(index=2, name="Arctis_Chat", description=""),
    NS(index=3, name="alsa_output.usb-headset", description="Arctis Nova Pro"),
    NS(index=4, name="alsa_output.hdmi", description="HDMI Monitor"),
    NS(index=5, name="effect_input.sonar-output-eq", description="EQ"),
    NS(index=6, name="effect_input.sonar-game-eq", description=""),
    NS(index=7, name="bluez_output.x", description=""),
]
inputs = [
    NS(index=10, sink=1, proplist={"application.name": "Firefox", "application.process.id": "123"}),
    NS(index=11, sink=1, proplist={"application.name": "Firefox", "application.process.id": "124"}),
    NS(index=12, sink=1, proplist={"node.name": "native"}),
    NS(index=13, sink=3, proplist={"application.name": "Spotify", "application.process.binary": "spotify"}),
    NS(index=14, sink=3, proplist={"application.name": "mpv", "application.process.binary": "mpv", "application.process.id": "77"}),
    NS(index=15, sink=3, proplist={"application.process.binary": "pw-loopback", "application.name": "x"}),
    NS(index=16, sink=3, proplist={"application.name": "y", "media.name": "Sonar loopback"}),
    NS(index=17, sink=7, proplist={"node.name": "StardewValley"}),
    NS(index=18, sink=99, proplist={"application.name": "Arctis_Game loop"}),
    NS(index=19, sink=99, proplist={"application.name": "Ghost", "application.process.id": ""}),
    NS(index=20, sink=4, proplist={"application.name": "OnExt"}),
    NS(index=21, sink=5, proplist={"application.name": "OnEQ"}),
    NS(index=22, sink=6, proplist={"application.name": "OnSonar"}),
    NS(index=23, sink=3, proplist={"application.name": "mpv", "application.process.binary": "mpv"}),
    NS(index=24, sink=3, proplist={"node.name": "effect_output.x"}),
]
out["sinks"] = [vars(s) for s in sinks]
out["inputs"] = [{"index": s.index, "sink": s.sink, "proplist": s.proplist} for s in inputs]
out["hidden"] = sorted(fake._hidden_apps)
out["update_apps"] = {
    str(sel): hp.HomePage._update_apps(fake, inputs, [s for s in sinks if s.index in sel], None)
    for sel in [(1,), (1, 2), (3,), ()]
}
out["unassigned"] = {
    "noext": hp.HomePage._collect_unassigned(fake, inputs, sinks, None),
    "ext4": hp.HomePage._collect_unassigned(fake, inputs, sinks, sinks[3]),
}

# Health view: naive timestamps against a naive now, aware against aware.
now_naive = datetime(2026, 12, 7, 12, 0, 0)
now_aware = datetime(2026, 12, 7, 12, 0, 0, tzinfo=timezone.utc)
health_cases = [
    ({"pipewire": "ok", "filter_chain": "ok", "transport": "libusb", "headset": "online"}, False),
    ({"pipewire": "stalled", "filter_chain": "down", "transport": "hidraw", "consecutive_failures": 3,
      "headset": "offline", "settings_findings": ["a", "", None, "b"]}, False),
    ({"pipewire": "repairing", "transport": "none"}, False),
    ({}, False),
    ({"pipewire": "ok", "last_repair": {"auto": True, "ok": True, "at": "2026-12-07T11:55:30"}}, False),
    ({"pipewire": "ok", "last_repair": {"auto": True, "ok": True, "at": "2026-12-07T11:40:00"}}, False),
    ({"pipewire": "ok", "last_repair": {"auto": True, "ok": True, "at": "2026-12-07T12:05:00"}}, False),
    ({"pipewire": "ok", "last_repair": {"auto": False, "ok": True, "at": "2026-12-07T11:59:00"}}, False),
    ({"pipewire": "ok", "last_repair": {"auto": True, "ok": True, "at": "garbage"}}, False),
    ({"pipewire": "ok", "last_repair": {"auto": True, "ok": True, "at": "2026-12-07T13:58:00+02:00"}}, True),
    ({"pipewire": "ok", "last_repair": {"auto": True, "ok": True, "at": "2026-12-07T11:51:00.123456+00:00"}}, True),
]
hv = []
for h, aware in health_cases:
    v = health_view(h, now_aware if aware else now_naive)
    hv.append({"health": h, "aware": aware, "view": {
        "items": [vars(i) for i in v.items], "stalled": v.stalled, "repairing": v.repairing,
        "auto_repaired_at": v.auto_repaired_at, "findings": v.findings}})
out["health"] = hv

# Output balance.
gens = [
    {},
    {"output_balance_enabled": True, "output_volume_left": 50, "output_volume_right": 100},
    {"output_balance_enabled": True, "output_volume_left": 80, "output_volume_right": 60},
    {"output_balance_enabled": True, "output_volume_left": 0, "output_volume_right": 0},
    {"output_balance_enabled": True, "output_volume_left": 150, "output_volume_right": -3},
    {"output_balance_enabled": True, "output_volume_left": "40", "output_volume_right": "x"},
    {"output_balance_enabled": True, "output_volume_left": 33.9},
]
bal = []
sink_vols = [
    (["front-left", "front-right"], [0.5, 0.25]),
    (["front-left", "front-right", "lfe"], [0.4, 0.32, 0.4]),
    (["mono"], [0.7]),
    ([], [0.3, 0.6]),
]
for g in gens:
    f = ob.levels(NS(**g))
    rows = []
    for names, vals in sink_vols:
        sink = NS(volume=NS(values=vals, value_flat=sum(vals) / len(vals)), channel_list=names)
        rows.append({"names": names, "values": vals, "main": ob.main_volume(sink, f),
                     "channels": ob.channel_values(names or ["mono"] * len(vals), 0.6, f)})
    bal.append({"general": g, "factors": list(f), "rows": rows})
out["balance"] = bal

# OutputMemory.
mem = OutputMemory()
steps = []
for op in [("remember", "a"), ("remember", "b"), ("remember", "a"), ("remember", ""),
           *[("remember", f"d{i}") for i in range(14)], ("remember", "b")]:
    mem.remember(op[1])
    steps.append({"id": op[1], "order": list(mem.order)})
out["memory_steps"] = steps
mem = OutputMemory(["x", "y", "z"])
out["memory_order"] = mem.order
out["memory_resolve"] = [
    {"available": av, "fallback": fb, "resolved": (r := mem.resolve(av, fb)), "is_fallback": mem.is_fallback(r)}
    for av, fb in [(["y", "z"], "h"), (["q", "h"], "h"), (["q", "w"], "h"), ([], "h"), (["x"], None), (["q"], None)]
]

out["short"] = [[s, _short(s)] for s in ["short", "x" * 28, "y" * 29, "Ünïcödé device with a long name here"]]
out["slug"] = [[n, Profile(name=n, presets={}, macros={}, spatial_audio={}, volumes={}).slug()] for n in
               ["Gaming", " Late Night ", "a/b\\c", "Çalışma Müzik", "x-y_z.1", "日本 語", "🎮 Game"]]

Path(__file__).with_name("parity.json").write_text(json.dumps(out, indent=1, ensure_ascii=False))
print("ok", file=sys.stderr)
