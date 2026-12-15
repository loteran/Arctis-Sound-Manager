# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later
"""Where Sonar presets live on disk, readable without Qt.

The Sonar page owns presets, but the processes that run without a window
(asm-router's automatic game preset) only need their names and which one is
active. Importing the Sonar page for that costs ~40 MB of Qt; this does not.
"""
from __future__ import annotations

from pathlib import Path

CFG = Path.home() / ".config" / "arctis_manager"
PRESETS_DIR = CFG / "sonar_presets"                       # the user's own
SYNCED_DIR = CFG / "sonar_presets_synced"                 # SteelSeries catalogue
COMMUNITY_DIR = CFG / "sonar_presets_community"           # asm-presets site
RAW_DIR = Path(__file__).parent / "gui" / "presets"       # bundled

CHANNEL_TAG = {"game": "[Game]", "media": "[Game]", "aux": "[Game]",
               "chat": "[Chat]", "micro": "[Mic]", "output": "[Game]"}


def list_preset_files(channel: str, dirs: tuple[Path, ...] | None = None) -> dict[str, Path]:
    """``{preset_name: path}`` for every preset of *channel*'s tag.

    *dirs* in priority order — the first folder holding a name wins: bundled,
    then the user's own (a sync must never shadow them), community, synced.
    """
    if dirs is None:
        dirs = (RAW_DIR, PRESETS_DIR, COMMUNITY_DIR, SYNCED_DIR)
    tag = CHANNEL_TAG.get(channel, "[Game]")
    suffix = f" {tag}.json"
    result: dict[str, Path] = {}
    for folder in dirs:
        if not folder.exists():
            continue
        for p in sorted(folder.glob("*.json")):
            if p.name.endswith(suffix):
                name = p.stem[: -len(tag) - 1].strip()
                result.setdefault(name, p)
    return result


def active_preset_name(channel: str, cfg: Path | None = None) -> str:
    f = (cfg or CFG) / f".sonar_preset_{channel}"
    try:
        return f.read_text().strip()
    except OSError:
        return "Flat"
