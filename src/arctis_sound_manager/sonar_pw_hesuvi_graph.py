# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""
sonar_pw_hesuvi_graph.py — HeSuVi / downmix / levels filter-chain graph fragments and stream-mix layout constants.

Split out of sonar_to_pipewire.py (pure code move, no behaviour change). Names
are re-exported by sonar_to_pipewire so existing imports keep working. Nothing
here may depend on a name that tests monkeypatch on sonar_to_pipewire.
"""
from __future__ import annotations




def _downmix_input_node(channel: str) -> str:
    """The 7.1 → stereo downmix *channel*'s EQ links into with Spatial off."""
    return f"effect_input.sonar-{channel}-downmix"

def _downmix_output_node(channel: str) -> str:
    return f"effect_output.sonar-{channel}-downmix"

def _levels_input_node(channel: str) -> str:
    """8ch stage applying the speaker levels on the way to a 5.1/7.1 output."""
    return f"effect_input.sonar-{channel}-surround-levels"

def _levels_output_node(channel: str) -> str:
    return f"effect_output.sonar-{channel}-surround-levels"

# ITU-R BS.775 stereo downmix: centre and surrounds at -3 dB into their side,
# LFE left out. A stereo source only ever fills FL/FR, so it comes out
# untouched — this only changes anything for real multichannel content.
_DOWNMIX_GAINS = {
    "L": (("FL", 1.0), ("FC", 0.7071), ("SL", 0.7071), ("RL", 0.7071)),
    "R": (("FR", 1.0), ("FC", 0.7071), ("SR", 0.7071), ("RR", 0.7071)),
}

_HESUVI_CHANNELS = ("FL", "FR", "FC", "LFE", "RL", "RR", "SL", "SR")

# Convolver definitions: (name, hrir channel index)
# Order matches the static config exactly.
_HESUVI_CONVOLVERS = [
    ("convFL_L",  0), ("convFL_R",  1),
    ("convSL_L",  2), ("convSL_R",  3),
    ("convRL_L",  4), ("convRL_R",  5),
    ("convFC_L",  6), ("convFR_R",  7),
    ("convFR_L",  8), ("convSR_R",  9),
    ("convSR_L", 10), ("convRR_R", 11),
    ("convRR_L", 12), ("convFC_R", 13),
    # LFE treated as FC
    ("convLFE_L", 6), ("convLFE_R", 13),
]

# copy→convolver feed mapping: gain node → list of convolver inputs
# (matches the static config link order)
_HESUVI_COPY_CONV_LINKS = [
    ("FL",  ["convFL_L",  "convFL_R"]),
    ("SL",  ["convSL_L",  "convSL_R"]),
    ("RL",  ["convRL_L",  "convRL_R"]),
    ("FC",  ["convFC_L"]),
    ("FR",  ["convFR_R",  "convFR_L"]),
    ("SR",  ["convSR_R",  "convSR_L"]),
    ("RR",  ["convRR_R",  "convRR_L"]),
    ("FC",  ["convFC_R"]),
    ("LFE", ["convLFE_L", "convLFE_R"]),
]

# convolver→mixer feed mapping (matches the static config link order)
_HESUVI_CONV_MIX_LINKS = [
    ("convFL_L",  "mixL", 1), ("convFL_R",  "mixR", 1),
    ("convSL_L",  "mixL", 2), ("convSL_R",  "mixR", 2),
    ("convRL_L",  "mixL", 3), ("convRL_R",  "mixR", 3),
    ("convFC_L",  "mixL", 4), ("convFC_R",  "mixR", 4),
    ("convFR_R",  "mixR", 5), ("convFR_L",  "mixL", 5),
    ("convSR_R",  "mixR", 6), ("convSR_L",  "mixL", 6),
    ("convRR_R",  "mixR", 7), ("convRR_L",  "mixL", 7),
    ("convLFE_R", "mixR", 8), ("convLFE_L", "mixL", 8),
]

def _downmix_module(channel: str, destination: str,
                    gains: dict[str, float] | None = None) -> str:
    """A filter-chain module folding *channel*'s 7.1 into stereo.

    Lives in the channel's HeSuVi conf so it is created, restarted and kept
    current with the chain it stands in for. ensure_spatial_eq_links sends the
    EQ here when Spatial Audio is off and the destination is stereo; a
    multichannel destination gets the 7.1 as it is.
    """
    I = "                    "  # noqa: E741 — indentation constant
    nodes = [f'{I}{{ type = builtin  label = copy  name = dm{ch} }}' for ch in _HESUVI_CHANNELS]
    links = []
    for side, sources in _DOWNMIX_GAINS.items():
        coeffs = []
        for ch, g in sources:
            if gains and abs(gains.get(ch, 0.0)) >= 0.05:
                # Speakers mode: the speaker level scales its fold coefficient.
                g = round(g * 10 ** (gains[ch] / 20.0), 4)
            coeffs.append(g)
        ctl = "  ".join(f'"Gain {i}" = {g}' for i, g in enumerate(coeffs, start=1))
        nodes.append(f'{I}{{ type = builtin  label = mixer  name = dmix{side}  control = {{ {ctl} }} }}')
        links += [f'{I}{{ output = "dm{ch}:Out"  input = "dmix{side}:In {i}" }}'
                  for i, (ch, _) in enumerate(sources, start=1)]
    inputs = " ".join(f'"dm{ch}:In"' for ch in _HESUVI_CHANNELS)
    nodes_text = "\n".join(nodes)
    links_text = "\n".join(links)
    return f"""\
  {{ name = libpipewire-module-filter-chain
    flags = [ nofail ]
    args = {{
      node.description = "Stereo downmix ({channel.capitalize()})"
      media.name       = "Stereo downmix ({channel.capitalize()})"
      filter.graph = {{
        nodes = [
{nodes_text}
        ]
        links = [
{links_text}
        ]
        inputs  = [ {inputs} ]
        outputs = [ "dmixL:Out" "dmixR:Out" ]
      }}
      capture.props = {{
        node.name      = "{_downmix_input_node(channel)}"
        media.class    = Audio/Sink/Internal
        audio.channels = 8
        audio.position = [ FL FR FC LFE RL RR SL SR ]
      }}
      playback.props = {{
        node.name          = "{_downmix_output_node(channel)}"
        node.target        = "{destination}"
        target.object      = "{destination}"
        node.dont-fallback = true
        node.linger        = true
        node.autoconnect   = false
        node.pause-on-idle = false
        audio.channels     = 2
        audio.position     = [ FL FR ]
      }}
    }}
  }}
"""

def _levels_module(channel: str, destination: str,
                   gains: dict[str, float] | None = None) -> str:
    """An 8ch filter-chain applying the speaker levels to a 7.1 headed for a
    5.1/7.1 output. Always present in the channel's conf, so a level change is
    only a value change (set live); _spatial_eq_target routes through it only
    while some level is not 0 dB, otherwise the EQ links straight out."""
    I = "                    "  # noqa: E741 — indentation constant
    gains = gains or {}
    nodes = [
        f'{I}{{ type = builtin  name = lvl{ch}  label = bq_highshelf'
        f'  control = {{ Freq = 10  Q = 0.7071  Gain = {gains.get(ch, 0.0):.1f} }} }}'
        for ch in _HESUVI_CHANNELS
    ]
    inputs = " ".join(f'"lvl{ch}:In"' for ch in _HESUVI_CHANNELS)
    outputs = " ".join(f'"lvl{ch}:Out"' for ch in _HESUVI_CHANNELS)
    nodes_text = "\n".join(nodes)
    return f"""\
  {{ name = libpipewire-module-filter-chain
    flags = [ nofail ]
    args = {{
      node.description = "Surround levels ({channel.capitalize()})"
      media.name       = "Surround levels ({channel.capitalize()})"
      filter.graph = {{
        nodes = [
{nodes_text}
        ]
        inputs  = [ {inputs} ]
        outputs = [ {outputs} ]
      }}
      capture.props = {{
        node.name      = "{_levels_input_node(channel)}"
        media.class    = Audio/Sink/Internal
        audio.channels = 8
        audio.position = [ FL FR FC LFE RL RR SL SR ]
      }}
      playback.props = {{
        node.name          = "{_levels_output_node(channel)}"
        node.target        = "{destination}"
        target.object      = "{destination}"
        node.dont-fallback = true
        node.linger        = true
        node.autoconnect   = false
        node.pause-on-idle = false
        audio.channels     = 8
        audio.position     = [ FL FR FC LFE RL RR SL SR ]
      }}
    }}
  }}
"""

_STREAM_MIX_CONF_NAME = "sonar-stream-mix.conf"

# Which AUX slot of the stream-mix input each source feeds, in the order of the
# source's own channels: Game/Media/Aux are 7.1 (FL FR FC LFE RL RR SL SR),
# Chat is stereo, the processed Mic is mono. 27 inputs in all, whatever the
# mode: a 2ch simple-mode channel simply leaves its FC..SR slots unlinked and
# silent, so the graph never has to be regenerated when the Sonar toggle flips.
_STREAM_MIX_LAYOUT = (
    ("game",  0, _HESUVI_CHANNELS),
    ("chat",  8, ("FL", "FR")),
    ("media", 10, _HESUVI_CHANNELS),
    ("aux",   18, _HESUVI_CHANNELS),
    ("mic",   26, ("MONO",)),
)

_STREAM_MIX_INPUTS = 27
