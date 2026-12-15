"""Description of the system under observation, and process classification."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Callable

# Roles of ASM's own processes. Their children are what S1 judges.
ASM_ROLES = ("daemon", "router", "guard", "gui", "clipd")
# The audio stack ASM runs on: observed (resources, logs, graph ownership), but
# the processes they spawn are not ASM's.
INFRA_ROLES = ("pipewire", "wireplumber", "pipewire-pulse", "filter-chain")

_ASM_NAMES = {
    "asm-daemon": "daemon", "arctis_sound_manager.scripts.daemon": "daemon",
    "asm-router": "router", "arctis_sound_manager.scripts.video_router": "router",
    "asm-stream-guard": "guard", "arctis_sound_manager.scripts.stream_guard": "guard",
    "asm-gui": "gui", "arctis_sound_manager.scripts.gui": "gui",
    "asm-clipd": "clipd", "arctis_sound_manager.scripts.clipd": "clipd",
}


def classify_cmdline(argv: list[str]) -> str | None:
    """Role of a process from its argv, or None if it is not one we know.

    Matching is by command line, never by "everything in the namespace", so the
    same logic works in the bench and on a full system /proc.
    """
    if not argv or not argv[0]:
        return None
    exe = os.path.basename(argv[0])
    args = argv[1:]
    if exe.startswith("python") or exe in ("env",):
        # python [-flags] script|-m module ...
        i = 0
        while i < len(args) and args[i].startswith("-") and args[i] not in ("-m", "-c"):
            i += 1
        if i < len(args) and args[i] == "-m" and i + 1 < len(args):
            return _ASM_NAMES.get(args[i + 1])
        if i < len(args) and args[i] != "-c":
            return _ASM_NAMES.get(os.path.basename(args[i]))
        return None
    if exe in _ASM_NAMES:
        return _ASM_NAMES[exe]
    if exe == "wireplumber":
        return "wireplumber"
    if exe == "pipewire-pulse":
        return "pipewire-pulse"
    if exe == "pipewire":
        joined = " ".join(args)
        if "pipewire-pulse" in joined:
            return "pipewire-pulse"
        if "filter-chain" in joined:
            return "filter-chain"
        return "pipewire" if not args else None
    return None


@dataclass
class LogSource:
    """Where a role's log comes from: a file tail (bench) or the journal."""
    role: str
    kind: str          # "file" | "journal"
    ref: str           # file path, or systemd user unit name


@dataclass
class Target:
    """Everything an observer needs to know about the system it watches."""
    # Environment used to reach PipeWire / Pulse / D-Bus (passed to the read-only
    # tools the observers spawn).
    env: dict[str, str] = field(default_factory=lambda: dict(os.environ))
    # Directories inspected for file churn, and paths to ignore (regexes).
    watch_dirs: list[str] = field(default_factory=list)
    ignore_paths: list[str] = field(default_factory=list)
    log_sources: list[LogSource] = field(default_factory=list)
    # Pids that belong to the observing tool itself (never attributed to ASM).
    ignore_pids: set[int] = field(default_factory=set)
    # Whether churn from objects that cannot be tied to a process is a
    # violation: yes in the bench (nothing else lives there), no on a real
    # session where other applications come and go.
    judge_unattributed: bool = False
    # Roles whose objects and children are judged by S1.
    judged_roles: tuple[str, ...] = ASM_ROLES + INFRA_ROLES
    proc_interval: float = 0.005
    # Path prefixes shown under a stable name in findings ({"/tmp/x/home": "$HOME"}).
    path_aliases: dict[str, str] = field(default_factory=dict)
    # Optional hook for roles known by other means than the command line.
    extra_classifier: Callable[[int, list[str]], str | None] | None = None

    def alias(self, text: str) -> str:
        for prefix, name in sorted(self.path_aliases.items(), key=lambda kv: -len(kv[0])):
            text = text.replace(prefix, name)
        return text

    def classify(self, pid: int, argv: list[str]) -> str | None:
        role = classify_cmdline(argv)
        if role is None and self.extra_classifier is not None:
            role = self.extra_classifier(pid, argv)
        return role
