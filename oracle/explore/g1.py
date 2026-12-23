"""G1, graph integrity, on a ``pw-dump`` document (pure: no I/O).

Model of ASM's topology (read from sonar_to_pipewire.py, loopback_manager.py,
core_loopbacks.py, pw_utils.py):

* Each enabled channel is a ``pw-loopback`` pair: a sink ``Arctis_<Ch>`` (what
  applications play into) and a stream ``Arctis_<Ch>_sink_out`` that feeds the
  next stage. The pair is one module: both nodes carry the same
  ``node.link-group``, and audio crosses from one to the other **inside** the
  module, with no PipeWire link. The same goes for every filter-chain
  (``effect_input.<name>`` -> ``effect_output.<name>``).
* Simple mode: ``Arctis_<Ch>_sink_out`` -> device sink.
  Sonar mode: ``Arctis_<Ch>_sink_out`` -> ``effect_input.sonar-<ch>-eq`` ->
  ``effect_output.sonar-<ch>-eq`` -> (HeSuVi spatial chain for game/media, when
  on) -> device sink.
* The device of a channel is ``channel_output_devices.json[channel]`` when that
  node exists, else the headset sink (``generic_output_device`` in the bench).

So the check works on a node-level graph whose edges are the PipeWire links
(not in state ``error``) plus the in-module crossings, and does not care which
intermediate stages exist: ``Arctis_<Ch>`` must reach the channel's device.

Checks:

``duplicate-node``     an ASM-owned node name present more than once
``missing-sink``       an enabled channel's ``Arctis_<Ch>`` is absent
``unexpected-node``    ``Arctis_Aux*`` present while aux is disabled
``dangling-link``      a link or loopback target pointing at a node/port that
                       is not in the graph
``no-path``            no chain from an enabled channel to its device
``wrong-device``       the chain also reaches a device that is not its own
``unreachable-device`` (info, not a violation) the device is absent: the
                       path check is skipped for that channel, as ASM waits
"""
from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass

from .model import OUT_OF, OWNED_PREFIXES, SINK_OF, Model

def _is_in(cls: str) -> bool:      # Audio/Sink, Audio/Sink/Internal (filter-chain stages), capture streams
    return cls.startswith("Audio/Sink") or cls.startswith("Stream/Input")


def _is_out(cls: str) -> bool:
    return cls.startswith("Stream/Output") or cls.startswith("Audio/Source")


@dataclass(frozen=True)
class Violation:
    rule: str          # "G1" | "G6"
    kind: str
    key: str           # stable identity (channel, node name...): dedup across actions
    detail: str = ""


class Graph:
    def __init__(self, dump: list[dict]):
        self.nodes: dict[int, dict] = {}
        self.ports: set[int] = set()
        self.links: list[dict] = []
        for o in dump or []:
            t = str(o.get("type", "")).split(":")[-1]
            info = o.get("info") or {}
            if t == "Node" and info:
                self.nodes[o["id"]] = {
                    "name": (info.get("props") or {}).get("node.name", ""),
                    "cls": (info.get("props") or {}).get("media.class", ""),
                    "group": (info.get("props") or {}).get("node.link-group", ""),
                    "props": info.get("props") or {},
                    "params": info.get("params") or {}}
            elif t == "Port":
                self.ports.add(o["id"])
            elif t == "Link" and info:
                self.links.append({"id": o["id"], "out": info.get("output-node-id"),
                                   "in": info.get("input-node-id"),
                                   "oport": info.get("output-port-id"),
                                   "iport": info.get("input-port-id"),
                                   "state": info.get("state", "")})

    def ids_named(self, name: str) -> list[int]:
        return [i for i, n in self.nodes.items() if n["name"] == name]

    def names(self) -> set[str]:
        return {n["name"] for n in self.nodes.values()}

    def edges(self) -> dict[int, set[int]]:
        adj: dict[int, set[int]] = defaultdict(set)
        for l in self.links:
            if l["state"] == "error" or l["out"] not in self.nodes or l["in"] not in self.nodes:
                continue
            adj[l["out"]].add(l["in"])
        groups: dict[str, list[int]] = defaultdict(list)
        for i, n in self.nodes.items():
            if n["group"]:
                groups[n["group"]].append(i)
        for members in groups.values():          # in-module crossing
            for a in members:
                if _is_in(self.nodes[a]["cls"]):
                    for b in members:
                        if b != a and _is_out(self.nodes[b]["cls"]):
                            adj[a].add(b)
        return adj

    def reachable(self, start_ids: list[int]) -> set[int]:
        adj = self.edges()
        seen = set(start_ids)
        todo = deque(start_ids)
        while todo:
            for nxt in adj.get(todo.popleft(), ()):
                if nxt not in seen:
                    seen.add(nxt)
                    todo.append(nxt)
        return seen

    def is_owned(self, name: str) -> bool:
        return name.startswith(OWNED_PREFIXES)

    def is_device(self, i: int) -> bool:
        n = self.nodes[i]
        return n["cls"] == "Audio/Sink" and not self.is_owned(n["name"])


def resolve_device(model: Model, channel: str, graph: Graph) -> str:
    """The device node name *channel* should end on right now."""
    chosen = model.channel_outputs.get(channel)
    if chosen and chosen in graph.names():
        return chosen
    return model.generic_output


def check_g7(dump: list[dict]) -> list[Violation]:
    """G7: an EQ chain fed with audio must expose every output port.

    For each ``effect_input.<x>-eq`` that has an incoming link, its
    ``effect_output.<x>-eq`` must have as many output ports as the input has
    playback ports (all of them linked onward). A pre-1.2.24 conf loaded as-is
    gives no ports at all, or only the first two of eight: the channel is
    silent (or loses its surround channels) while every node still looks fine.
    """
    nodes: dict[int, str] = {}
    ports_in: dict[int, int] = defaultdict(int)
    ports_out: dict[int, int] = defaultdict(int)
    fed: set[int] = set()
    out_linked: dict[int, int] = defaultdict(int)
    for o in dump or []:
        t = str(o.get("type", "")).split(":")[-1]
        info = o.get("info") or {}
        if t == "Node" and info:
            nodes[o["id"]] = (info.get("props") or {}).get("node.name", "")
        elif t == "Port" and info:
            nid = (info.get("props") or {}).get("node.id")
            if info.get("direction") == "input":
                ports_in[nid] += 1
            elif info.get("direction") == "output":
                ports_out[nid] += 1
        elif t == "Link" and info and info.get("state") != "error":
            fed.add(info.get("input-node-id"))
            out_linked[info.get("output-port-id")] += 1
    by_name = {n: i for i, n in nodes.items()}
    out: list[Violation] = []
    for name, nid in sorted(by_name.items()):
        if not (name.startswith("effect_input.sonar-") and name.endswith("-eq")):
            continue
        outname = "effect_output." + name[len("effect_input."):]
        oid = by_name.get(outname)
        if oid is None or nid not in fed:
            continue
        # playback ports of the capture sink (its monitor ports are outputs)
        want = ports_in.get(nid, 0)
        have = ports_out.get(oid, 0)
        if want == 0:      # no port information in this dump: nothing to compare
            continue
        if have == 0:
            out.append(Violation("G7", "no-ports", outname,
                                 f"{outname} has no output ports while {name} is fed: the channel is silent"))
        elif have < want:
            out.append(Violation("G7", "partial-ports", outname,
                                 f"{outname} has {have} output port(s) for {want} input ports of {name}: "
                                 "channels are dropped (outdated generated conf kept?)"))
    return out


def check_g7_files(conf_dir) -> list[Violation]:
    """G7, file half: a generated ``sonar-*-eq.conf`` without the format marker
    is a pre-1.2.24 file that ASM kept instead of rebuilding (the silent Media
    channel of the 16/12 user report). Never judged on a conf ASM did not write."""
    from pathlib import Path
    out: list[Violation] = []
    d = Path(conf_dir)
    if not d.is_dir():
        return out
    # not sonar-micro-eq.conf: its version marker is deliberately not a rebuild trigger
    for f in sorted(p for ch in ("game", "chat", "media") for p in d.glob(f"sonar-{ch}-eq.conf")):
        try:
            head = f.read_text(errors="replace")
        except OSError:
            continue
        if "Auto-generated by Arctis Sound Manager" in head and "ASM-CONF-VERSION" not in head:
            out.append(Violation("G7", "outdated-conf", f.name,
                                 f"{f.name} is still in the pre-1.2.24 format (no ASM-CONF-VERSION): "
                                 "ASM kept it instead of rebuilding it"))
    return out


def check_g1(dump: list[dict], model: Model) -> list[Violation]:
    g = Graph(dump)
    out: list[Violation] = []
    names = [n["name"] for n in g.nodes.values()]

    # duplicates
    for name in sorted(set(names)):
        if g.is_owned(name) and names.count(name) > 1:
            out.append(Violation("G1", "duplicate-node", name,
                                 f"node {name} exists {names.count(name)} times "
                                 f"(ids {g.ids_named(name)})"))
    # unexpected optional channel
    if not model.aux_enabled:
        for name in sorted(set(names)):
            if name.startswith("Arctis_Aux"):
                out.append(Violation("G1", "unexpected-node", name,
                                     f"{name} exists while the Aux channel is disabled"))
    # dangling links
    for l in g.links:
        bad = []
        if l["out"] not in g.nodes:
            bad.append(f"output node {l['out']}")
        if l["in"] not in g.nodes:
            bad.append(f"input node {l['in']}")
        if g.ports and l["oport"] not in g.ports:
            bad.append(f"output port {l['oport']}")
        if g.ports and l["iport"] not in g.ports:
            bad.append(f"input port {l['iport']}")
        if bad:
            out.append(Violation("G1", "dangling-link", f"link-{l['id']}",
                                 f"link {l['id']} ({l['out']}->{l['in']}, {l['state']}): "
                                 + ", ".join(bad) + " not in the graph"))
    # loopbacks / filters aimed at a node that does not exist
    present = g.names() | {str(i) for i in g.nodes} | \
        {str((n["props"]).get("object.serial", "")) for n in g.nodes.values()}
    wanted_missing = {resolve_device(model, ch, g) for ch in model.enabled_channels()} - g.names()
    for i, n in g.nodes.items():
        # Only the loopbacks (Arctis_*): ASM moves filter-chain outputs with live
        # links (ensure_spatial_eq_links), their static target.object is just a hint.
        if not n["name"].startswith("Arctis_"):
            continue
        target = n["props"].get("target.object") or n["props"].get("node.target") or ""
        if target and str(target) not in present and str(target) not in wanted_missing:
            out.append(Violation("G1", "dangling-link", f"target-{n['name']}",
                                 f"{n['name']} is aimed at {target!r}, which is not in the graph"))

    # per-channel chain
    for ch in model.enabled_channels():
        sink = SINK_OF[ch]
        ids = g.ids_named(sink)
        if not ids:
            out.append(Violation("G1", "missing-sink", ch,
                                 f"channel {ch} is enabled but {sink} is not in the graph"))
            continue
        dev = resolve_device(model, ch, g)
        dev_ids = [i for i in g.ids_named(dev) if g.nodes[i]["cls"] == "Audio/Sink"] if dev else []
        if not dev_ids:
            continue                      # device away: nothing to link to (ASM waits)
        reach = g.reachable(ids)
        if not (reach & set(dev_ids)):
            via = sorted({g.nodes[i]["name"] for i in reach if i not in ids})
            out.append(Violation("G1", "no-path", ch,
                                 f"no chain from {sink} to {dev}; reaches only "
                                 f"{via or 'nothing'}"))
            continue
        others = sorted({g.nodes[i]["name"] for i in reach
                         if g.is_device(i) and g.nodes[i]["name"] != dev})
        if others:
            out.append(Violation("G1", "wrong-device", ch,
                                 f"{sink} also reaches {others} besides its device {dev}"))
        if OUT_OF[ch] and not g.ids_named(OUT_OF[ch]):
            out.append(Violation("G1", "missing-sink", f"{ch}:out",
                                 f"{OUT_OF[ch]} (the loopback's output half) is not in the graph"))
    out += check_g7(dump)
    return out
