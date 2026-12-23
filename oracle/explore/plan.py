"""Deterministic action generator: ``plan(seed, n)`` -> list of actions.

The generator keeps a small simulation of the state the actions change (apps
running, Aux on, Sonar mode, devices plugged...) so it only proposes actions
that make sense, and the same seed always gives the same list whatever the
bench does. Values that depend on the environment (which preset name, which
app is running) are stored as plain fractions/ids and resolved at run time.

An action is ``{"idx": int, "kind": str, "params": {...}}``.

Action set (done): volume, mute, aux, eq_mode, spatial, preset, channel_output,
generic_output, streamer, app_start, app_stop, route, restart, repair,
device_unplug, device_replug.
TODO (not feasible/meaningful in the bench yet): ChatMix and dial (no USB),
per-output profile (needs saved profiles), output balance and ducking (need an
expected-gain model), PipeWire restart (kills the observers' connection),
GUI-driven actions.
"""
from __future__ import annotations

import json
import random
from dataclasses import dataclass, field
from pathlib import Path

CHANNELS = ("game", "chat", "media")
APP_KINDS = ("game", "browser", "voice", "music")
DEVICES = ("bench_headset", "bench_hdmi")
RESTARTABLE = ("filter-chain", "wireplumber", "pipewire-pulse")
VOLUMES = (0, 5, 20, 40, 60, 80, 100)


@dataclass
class SimState:
    aux: bool = False
    sonar: bool = False
    streamer: bool = False
    apps: dict = field(default_factory=dict)          # id -> kind
    plugged: dict = field(default_factory=lambda: {d: True for d in DEVICES})
    channel_out: dict = field(default_factory=dict)   # channel -> device
    generic_out: str = "bench_headset"
    next_app: int = 1


def _pick(rng: random.Random, weighted: list[tuple[str, int]]) -> str:
    total = sum(w for _, w in weighted)
    x = rng.uniform(0, total)
    for kind, w in weighted:
        x -= w
        if x <= 0:
            return kind
    return weighted[-1][0]


def next_action(rng: random.Random, st: SimState) -> tuple[str, dict]:
    chans = list(CHANNELS) + (["aux"] if st.aux else [])
    unplugged = [d for d, ok in st.plugged.items() if not ok]
    weighted = [
        ("volume", 14), ("mute", 6), ("aux", 5), ("eq_mode", 4),
        ("app_start", 10), ("restart", 6), ("repair", 3), ("streamer", 2),
    ]
    if st.sonar:
        weighted += [("spatial", 8), ("preset", 6)]
    if st.apps:
        weighted += [("app_stop", 6), ("route", 4)]
    if st.plugged["bench_hdmi"]:
        weighted += [("channel_output", 8), ("generic_output", 2)]
    if all(st.plugged.values()):
        weighted += [("device_unplug", 4)]
    if unplugged:
        weighted += [("device_replug", 25)]
    kind = _pick(rng, weighted)

    if kind == "volume":
        return kind, {"channel": rng.choice(chans), "pct": rng.choice(VOLUMES)}
    if kind == "mute":
        return kind, {"channel": rng.choice(chans), "on": rng.random() < 0.6}
    if kind == "aux":
        st.aux = not st.aux
        return kind, {"on": st.aux}
    if kind == "eq_mode":
        st.sonar = not st.sonar
        return kind, {"mode": "sonar" if st.sonar else "custom"}
    if kind == "streamer":
        st.streamer = not st.streamer
        return kind, {"on": st.streamer}
    if kind == "spatial":
        return kind, {"channel": rng.choice(("game", "media")),
                      "mode": rng.choice(("on", "off", "auto"))}
    if kind == "preset":
        return kind, {"channel": rng.choice(("game", "chat", "media")),
                      "pick": round(rng.random(), 4)}
    if kind == "channel_output":
        ch = rng.choice(chans)
        dev = rng.choice(("", "bench_hdmi"))
        st.channel_out[ch] = dev
        return kind, {"channel": ch, "device": dev}
    if kind == "generic_output":
        dev = rng.choice([d for d in DEVICES if st.plugged[d]])
        st.generic_out = dev
        return kind, {"device": dev}
    if kind == "app_start":
        app_id = f"app{st.next_app}"
        st.next_app += 1
        app_kind = rng.choice(APP_KINDS)
        st.apps[app_id] = app_kind
        return kind, {"id": app_id, "app": app_kind}
    if kind == "app_stop":
        app_id = rng.choice(sorted(st.apps))
        st.apps.pop(app_id)
        return kind, {"id": app_id}
    if kind == "route":
        return kind, {"id": rng.choice(sorted(st.apps)), "channel": rng.choice(chans)}
    if kind == "restart":
        return kind, {"unit": rng.choice(RESTARTABLE)}
    if kind == "repair":
        return kind, {}
    if kind == "device_unplug":
        dev = rng.choice(DEVICES)
        st.plugged[dev] = False
        return kind, {"device": dev}
    if kind == "device_replug":
        dev = rng.choice(unplugged)
        st.plugged[dev] = True
        return kind, {"device": dev}
    raise AssertionError(kind)


def plan(seed: int, n: int) -> list[dict]:
    rng = random.Random(seed)
    st = SimState()
    out = []
    for i in range(n):
        kind, params = next_action(rng, st)
        out.append({"idx": i, "kind": kind, "params": params})
    return out


def describe(a: dict) -> str:
    p = a.get("params") or {}
    return f"#{a['idx']} {a['kind']}" + (" " + " ".join(f"{k}={v}" for k, v in p.items())
                                          if p else "")


def load_replay(path: str | Path) -> tuple[int | None, list[dict]]:
    """(seed or None, actions) from a previous ``--json`` file or a bare list."""
    data = json.loads(Path(path).read_text())
    seed = None
    if isinstance(data, dict):
        ex = data.get("explore", data)
        seed = ex.get("seed") if isinstance(ex, dict) else None
        data = ex.get("actions") if isinstance(ex, dict) else None
    if not isinstance(data, list):
        raise ValueError("replay file: no action list found")
    actions = []
    for i, a in enumerate(data):
        if not isinstance(a, dict) or "kind" not in a:
            raise ValueError(f"replay file: action {i} is not an action")
        actions.append({"idx": i, "kind": a["kind"], "params": dict(a.get("params") or {})})
    return seed, actions
