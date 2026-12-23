"""What ASM's own settings say the audio graph should look like.

Read from the files the daemon uses (bench HOME), never from the live graph:
the point of G1 is to compare the two.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

CHANNELS = ("game", "chat", "media", "aux")
SINK_OF = {"game": "Arctis_Game", "chat": "Arctis_Chat", "media": "Arctis_Media",
           "aux": "Arctis_Aux"}
OUT_OF = {ch: f"{sink}_sink_out" for ch, sink in SINK_OF.items()}
# Prefixes of the node names ASM creates (every one must exist at most once).
OWNED_PREFIXES = ("Arctis_", "effect_input.sonar-", "effect_output.sonar-")


@dataclass
class Model:
    aux_enabled: bool = False
    eq_mode: str = "custom"                  # "sonar" | "custom"
    generic_output: str = ""                 # the headset's sink (generic mode)
    channel_outputs: dict = field(default_factory=dict)   # channel -> node name
    spatial: dict = field(default_factory=dict)           # channel -> {"enabled","auto"}

    def enabled_channels(self) -> list[str]:
        return [c for c in CHANNELS if c != "aux" or self.aux_enabled]

    def wanted_device(self, channel: str) -> str:
        """The device *channel* is meant to end on (before checking it exists)."""
        return self.channel_outputs.get(channel) or self.generic_output

    def spatial_on(self, channel: str) -> bool:
        s = self.spatial.get(channel, {})
        return bool(s.get("enabled", True)) if self.eq_mode == "sonar" else False

    def processing_changed(self) -> bool:
        """True when the signal goes through more than the plain loopback:
        Sonar mode (EQ filter-chains, spatial convolver)."""
        return self.eq_mode == "sonar"


def _read_json(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def _read_yaml(path: Path) -> dict:
    try:
        from ruamel.yaml import YAML
        data = YAML(typ="safe").load(path.read_text())
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 - missing/garbled: treat as empty
        return {}


def read_model(config_dir: Path) -> Model:
    """``config_dir`` is ``$HOME/.config/arctis_manager``."""
    gs = _read_yaml(config_dir / "settings" / "general_settings.yaml")
    try:
        eq = (config_dir / ".eq_mode").read_text().strip()
    except OSError:
        eq = ""
    outputs = _read_json(config_dir / "channel_output_devices.json")
    spatial = {}
    for ch in ("game", "media"):
        suffix = "" if ch == "game" else f"_{ch}"
        data = _read_json(config_dir / f"sonar_spatial_audio{suffix}.json")
        spatial[ch] = data if isinstance(data, dict) else {}
    return Model(
        aux_enabled=bool(gs.get("aux_enabled", False)),
        eq_mode="sonar" if eq == "sonar" else "custom",
        generic_output=str(gs.get("generic_output_device") or ""),
        channel_outputs={k: v for k, v in (outputs or {}).items() if isinstance(v, str) and v}
        if isinstance(outputs, dict) else {},
        spatial=spatial)
