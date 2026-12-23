"""Findings, the baseline of tracked findings, and the report."""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path


@dataclass
class Finding:
    rule: str                   # S1 | S2 | S3
    role: str
    kind: str
    key: str                    # the object: client name, argv, path, log line...
    count: int = 1
    rate: float = 0.0           # per minute
    examples: list[str] = field(default_factory=list)
    tracked: bool = False
    reason: str = ""
    issue: str = ""
    # explorer findings: seed, action index, the actions that led there
    reproducer: dict | None = None

    @property
    def subject(self) -> str:
        """The string a baseline ``match`` regex is searched in."""
        return f"{self.role} {self.kind} {self.key}"


@dataclass
class BaselineEntry:
    rule: str
    match: str
    reason: str = ""
    issue: str = ""
    # Only in this scenario ("idle", "streams"); empty = every scenario. What
    # is expected while an app plays (the xrun watch) is a bug at rest.
    scenario: str = ""

    def applies(self, f: Finding, scenario: str = "") -> bool:
        if self.scenario and self.scenario != scenario:
            return False
        return self.rule == f.rule and re.search(self.match, f.subject) is not None


def load_baseline(path: Path) -> list[BaselineEntry]:
    """``oracle/known.yaml``: a list of ``{rule, match, reason, issue[, scenario]}``."""
    try:
        text = path.read_text()
    except OSError:
        return []
    from ruamel.yaml import YAML          # an ASM runtime dependency
    data = YAML(typ="safe").load(text) or []
    entries = data.get("known", []) if isinstance(data, dict) else data
    return [BaselineEntry(str(e["rule"]), str(e["match"]), str(e.get("reason", "")),
                          str(e.get("issue", "")), str(e.get("scenario", "") or ""))
            for e in entries]


def apply_baseline(findings: list[Finding], baseline: list[BaselineEntry],
                   scenario: str = "") -> None:
    for f in findings:
        for entry in baseline:
            if entry.applies(f, scenario):
                f.tracked, f.reason, f.issue = True, entry.reason, entry.issue
                break


def untracked(findings: list[Finding]) -> list[Finding]:
    return [f for f in findings if not f.tracked]


_RULE_TITLES = {
    "S1": "S1  at rest nothing churns",
    "S2": "S2  bounded resources",
    "S3": "S3  no log flood",
    "G1": "G1  graph integrity (explorer)",
    "G6": "G6  real sound (explorer)",
    "G7": "G7  EQ chains keep their ports (explorer)",
    "Y3": "Y3  no crash under hostile timings (explorer)",
}


def build_report(findings: list[Finding], meta: dict | None = None,
                 info: dict | None = None) -> str:
    lines: list[str] = []
    meta = meta or {}
    for k, v in meta.items():
        if k == "seeded_from" and isinstance(v, dict):
            lines.append(f"seeded from: {v.get('source')} ({len(v.get('files written', []))} file(s), "
                         f"{len(v.get('keys dropped', []))} key(s) dropped, "
                         f"{len(v.get('targets rewritten', []))} target(s) rewritten, "
                         f"{len(v.get('sections skipped', []))} section(s) skipped; details in --json)")
            continue
        lines.append(f"{k}: {v}")
    if meta:
        lines.append("")
    bad = untracked(findings)
    lines.append(f"{len(bad)} untracked violation(s), {len(findings) - len(bad)} tracked")
    extra = [r for r in ("G1", "G6", "G7", "Y3") if meta.get("explore") or any(f.rule == r for f in findings)]
    for rule in ("S1", "S2", "S3", *extra):
        group = [f for f in findings if f.rule == rule]
        lines += ["", "=" * 72, _RULE_TITLES[rule] + f"  ({len(group)})", "=" * 72]
        if not group:
            lines.append("  no finding")
            continue
        for role in sorted({f.role for f in group}):
            lines.append(f"  [{role}]")
            for f in sorted((g for g in group if g.role == role),
                            key=lambda g: (-g.count, g.kind, g.key)):
                tag = "TRACKED " if f.tracked else ""
                rate = f", {f.rate:.1f}/min" if f.rate else ""
                lines.append(f"    {tag}{f.kind}: {f.key}  x{f.count}{rate}")
                for ex in f.examples[:2]:
                    lines.append(f"        e.g. {ex}")
                if f.reproducer:
                    r = f.reproducer
                    lines.append(f"        reproduce: seed={r.get('seed')} action #{r.get('action_index')}"
                                 f" after: {' ; '.join(r.get('preceding') or ['(no action: baseline)'])}")
                if f.tracked:
                    issue = f" ({f.issue})" if f.issue else ""
                    lines.append(f"        known: {f.reason}{issue}")
    for title, rows in (info or {}).items():
        lines += ["", "-" * 72, f"INFO  {title}", "-" * 72]
        lines += [f"  {r}" for r in rows] or ["  (none)"]
    return "\n".join(lines) + "\n"


def to_json(findings: list[Finding], meta: dict | None = None, info: dict | None = None,
            explore: dict | None = None) -> str:
    data = {"meta": meta or {}, "findings": [asdict(f) for f in findings], "info": info or {}}
    if explore is not None:
        data["explore"] = explore
    return json.dumps(data, indent=1)
