"""Seed the bench HOME with the files a user's bug report contains.

A report written by ``bug_reporter.py`` carries the user's settings, the
filter-chain fragments ASM generated for them (possibly years ago) and their
saved app routing. Bugs that come from those old or odd files do not show on a
clean bench; with ``--from-report`` they do.

This module is pure: it parses text (or reads a directory) into a
:class:`SeedPlan` and writes it under a given HOME. Nothing here is fatal: a
section that does not parse (reports are truncated) is skipped and listed.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

SETTINGS_REL = ".config/arctis_manager/settings/general_settings.yaml"
EQ_MODE_REL = ".config/arctis_manager/.eq_mode"
ROUTING_REL = ".config/arctis_manager/routing_overrides.json"
FILTER_CHAIN_REL = ".config/pipewire/filter-chain.conf.d"

#: Settings that name hardware the bench does not have. The bench owns them:
#: the bench value wins when it has one, otherwise the key is dropped.
HARDWARE_KEYS = (
    "preferred_device", "external_output_device",
    "generic_device_mode", "generic_output_device", "generic_input_device",
    "redirect_audio_on_disconnect_device", "redirect_audio_on_disconnect_node",
    "redirect_audio_on_disconnect_node_for",
)
#: Source selections: "__auto__" is portable, anything else names a real device.
PORTABLE_VALUES = ("__auto__",)
SOURCE_KEYS = ("micro_input_source", "micro_alt_source")

_REDACTED = "<redacted>"
_SKIP_SUFFIXES = (".bak", ".old", ".orig", ".disabled")


@dataclass
class SeedPlan:
    source: str
    files: dict[str, str] = field(default_factory=dict)    # path under HOME -> text
    settings: dict = field(default_factory=dict)           # merged over the bench defaults
    dropped_keys: list[str] = field(default_factory=list)
    rewritten: list[str] = field(default_factory=list)     # "file: old -> new"
    skipped: list[str] = field(default_factory=list)       # "section: why"
    written: list[str] = field(default_factory=list)
    inferred: list[str] = field(default_factory=list)      # files the report implies but lacks

    def meta(self) -> dict:
        return {"source": self.source, "files written": self.written,
                "settings keys applied": sorted(self.settings),
                "keys dropped": self.dropped_keys,
                "targets rewritten": self.rewritten,
                "inferred": self.inferred, "sections skipped": self.skipped}


# --- report parsing ---------------------------------------------------------

def _sections(text: str, level: str = "## ") -> list[tuple[str, list[str]]]:
    """(title, body lines) per heading of *level*, ignoring headings in fences."""
    out: list[tuple[str, list[str]]] = []
    fenced = False
    for line in text.splitlines():
        if line.startswith("```"):
            fenced = not fenced
        elif not fenced and line.startswith(level) and not line.startswith(level + "#"):
            out.append((line[len(level):].strip(), []))
            continue
        if out:
            out[-1][1].append(line)
    return out


def _first_block(lines: list[str]) -> tuple[str | None, bool]:
    """Body of the first fenced block and whether it was closed."""
    body: list[str] = []
    inside = False
    for line in lines:
        if line.startswith("```"):
            if inside:
                return "\n".join(body), True
            inside = True
        elif inside:
            body.append(line)
    return ("\n".join(body), False) if inside else (None, False)


def rewrite_target(name: str) -> str | None:
    """The bench node standing in for a physical one, None when it is not physical."""
    if name.startswith("alsa_output."):
        return "bench_headset" if "SteelSeries" in name else "bench_hdmi"
    if name.startswith("alsa_input."):
        return "bench_mic"
    if name.startswith(("bluez_output.", "bluez_card.")):
        return "bench_hdmi"
    return None


_NODE_RE = re.compile(r'(?<![\w.-])((?:alsa_output|alsa_input|bluez_output|bluez_card)\.[^\s"\',\]\}]+)')


def rewrite_targets(text: str, label: str, plan: SeedPlan) -> str:
    def sub(m: re.Match) -> str:
        new = rewrite_target(m.group(1))
        if new is None:
            return m.group(0)
        note = f"{label}: {m.group(1)} -> {new}"
        if note not in plan.rewritten:
            plan.rewritten.append(note)
        return new
    return _NODE_RE.sub(sub, text)


def sanitize_settings(data: dict, plan: SeedPlan) -> dict:
    kept: dict = {}
    for key, value in data.items():
        if value == _REDACTED:
            plan.dropped_keys.append(f"{key} (redacted)")
        elif key in HARDWARE_KEYS:
            plan.dropped_keys.append(f"{key} (names the user's hardware)")
        elif key in SOURCE_KEYS and value not in PORTABLE_VALUES:
            plan.dropped_keys.append(f"{key} (names a real device)")
        else:
            kept[key] = value
    return kept


def _parse_json_settings(block: str) -> dict:
    data = json.loads(block)
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    return data


def _salvage_routing(block: str) -> dict | None:
    """Reports keep the last 3000 characters: the head of the file may be cut."""
    text = block.strip()
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else None
    except ValueError:
        pass
    m = re.search(r'",\s*"', text)
    if not m:
        return None
    tail = '{"' + text[m.end():]
    if not tail.rstrip().endswith("}"):
        tail = tail.rstrip().rstrip(",") + "}"
    try:
        data = json.loads(tail)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def parse_report(text: str, source: str = "report") -> SeedPlan:
    plan = SeedPlan(source=source)
    seen = set()
    for title, lines in _sections(text):
        seen.add(title)
        if title.startswith("ASM settings"):
            block, closed = _first_block(lines)
            if block is None or not closed:
                plan.skipped.append("ASM settings: no complete block")
                continue
            try:
                raw = _parse_json_settings(block)
            except ValueError as exc:
                plan.skipped.append(f"ASM settings: not JSON ({exc})")
                continue
            plan.settings = sanitize_settings(raw, plan)
        elif title.startswith("ASM filter-chain configs"):
            _parse_confs(lines, plan)
        elif title.startswith("Saved app routing"):
            block, closed = _first_block(lines)
            if not block or block.strip().startswith("("):
                plan.skipped.append("routing_overrides.json: none saved")
                continue
            data = _salvage_routing(block)
            if data is None:
                plan.skipped.append("routing_overrides.json: unparseable (truncated?)")
                continue
            partial = not block.strip().startswith("{")
            clean = {}
            for app, sink in data.items():
                if isinstance(sink, str):
                    sink = rewrite_targets(sink, "routing_overrides.json", plan)
                clean[str(app)] = sink
            plan.files[ROUTING_REL] = json.dumps(clean, indent=1, ensure_ascii=False)
            if partial:
                plan.skipped.append(
                    f"routing_overrides.json: head cut in the report, {len(clean)} entries recovered")
        elif title.startswith("User device YAML overrides"):
            block, _ = _first_block(lines)
            if block and any(not ln.startswith(("Devices folder:", "  -", "  (")) and ln.strip()
                             for ln in block.splitlines()):
                plan.skipped.append("User device YAML overrides: listing only, no file content")
            else:
                plan.skipped.append("User device YAML overrides: listing only (names and sizes)")
    infer_eq_mode(plan)
    for want in ("ASM settings", "ASM filter-chain configs", "Saved app routing"):
        if not any(t.startswith(want) for t in seen):
            plan.skipped.append(f"{want}: section absent from the report")
    return plan


def infer_eq_mode(plan: SeedPlan) -> None:
    """The report does not carry ``.eq_mode``, but Sonar EQ fragments mean Sonar mode:
    without it ASM would never route through the seeded EQ files."""
    if EQ_MODE_REL in plan.files:
        return
    if any(re.fullmatch(rf"{FILTER_CHAIN_REL}/sonar-(game|chat|media|micro)-eq\.conf", p)
           for p in plan.files):
        plan.files[EQ_MODE_REL] = "sonar"
        plan.inferred.append(f"{EQ_MODE_REL}=sonar (sonar-*-eq.conf fragments present)")


def _parse_confs(lines: list[str], plan: SeedPlan) -> None:
    subs = _sections("\n".join(lines), "### ")
    if not subs:
        plan.skipped.append("ASM filter-chain configs: no ### file block")
    for name, body in subs:
        name = name.strip("` ")
        if not re.fullmatch(r"[\w.+-]+\.conf", name):
            plan.skipped.append(f"filter-chain {name}: not a .conf fragment (backup or other)")
            continue
        block, closed = _first_block(body)
        if block is None or not closed:
            plan.skipped.append(f"filter-chain {name}: truncated, not restored")
            continue
        if block.count("{") != block.count("}") or block.count("[") != block.count("]"):
            plan.skipped.append(f"filter-chain {name}: unbalanced brackets (truncated?)")
            continue
        plan.files[f"{FILTER_CHAIN_REL}/{name}"] = rewrite_targets(block, name, plan) + "\n"


# --- directory seed ----------------------------------------------------------

def load_dir(root: Path) -> SeedPlan:
    """A directory laid out like a HOME (.config/arctis_manager, .config/pipewire/...)."""
    plan = SeedPlan(source=f"dir:{root.name}")
    if not root.is_dir():
        plan.skipped.append(f"{root}: not a directory")
        return plan
    for path in sorted(p for p in root.rglob("*") if p.is_file() and not p.is_symlink()):
        rel = path.relative_to(root).as_posix()
        if rel.endswith(_SKIP_SUFFIXES):
            plan.skipped.append(f"{rel}: backup file")
            continue
        try:
            text = path.read_text()
        except (OSError, UnicodeDecodeError):
            plan.skipped.append(f"{rel}: unreadable or binary")
            continue
        if rel == SETTINGS_REL:
            try:
                from ruamel.yaml import YAML
                data = YAML(typ="safe").load(text) or {}
                if not isinstance(data, dict):
                    raise ValueError("not a mapping")
            except Exception as exc:  # noqa: BLE001
                plan.skipped.append(f"{rel}: not YAML ({exc})")
                continue
            plan.settings = sanitize_settings(data, plan)
        elif rel.startswith(FILTER_CHAIN_REL + "/") and rel.endswith(".conf"):
            plan.files[rel] = rewrite_targets(text, rel.rsplit("/", 1)[-1], plan)
        else:
            plan.files[rel] = text
    infer_eq_mode(plan)
    return plan


# --- writing -----------------------------------------------------------------

_HOME_RE = re.compile(r"(?<![\w.-])(?:/home/[^/\s\"',]+|/root)(?=/)")


def _rehome(text: str, rel: str, home: Path, plan: SeedPlan) -> str:
    """The user's absolute home (the HRIR path in a convolver, say) becomes the bench HOME."""
    def sub(m: re.Match) -> str:
        note = f"{rel.rsplit('/', 1)[-1]}: home path {m.group(0)} -> bench HOME"
        if note not in plan.rewritten:
            plan.rewritten.append(note)
        return str(home)
    return _HOME_RE.sub(sub, text)


def safe_rel(rel: str) -> bool:
    p = Path(rel)
    return not p.is_absolute() and ".." not in p.parts


def apply(plan: SeedPlan, home: Path, defaults: dict) -> dict:
    """Write the plan under *home* (the bench HOME, never the real one).

    Returns the settings to write: the bench defaults with the user's on top,
    the bench keeping every hardware key.
    """
    for rel, text in sorted(plan.files.items()):
        if not safe_rel(rel):
            plan.skipped.append(f"{rel}: path escapes the home")
            continue
        dest = home / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        text = _rehome(text, rel, home, plan)
        dest.write_text(text)
        plan.written.append(rel)
    merged = dict(plan.settings)
    merged.update(defaults)
    if plan.settings:
        plan.written.append(SETTINGS_REL + " (merged over the bench defaults)")
    return merged
