# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""
sonar_pw_diff.py — Pure diff helpers for generated filter-chain / HeSuVi configs.

Split out of sonar_to_pipewire.py (pure code move, no behaviour change). Names
are re-exported by sonar_to_pipewire so existing imports keep working. Nothing
here may depend on a name that tests monkeypatch on sonar_to_pipewire.
"""
from __future__ import annotations

import re


_BQ_HEADER_RE = re.compile(
    r'^\s*\{\s*type\s*=\s*builtin\s+name\s*=\s*(\S+)\s+label\s*=\s*(\S+)\s*$'
)

_BQ_CONTROL_RE = re.compile(
    r'^\s*control\s*=\s*\{\s*Freq\s*=\s*([-\d.eE]+)\s+Q\s*=\s*([-\d.eE]+)'
    r'\s+Gain\s*=\s*([-\d.eE]+)\s*\}\s*\}\s*$'
)

_LADSPA_HEADER_RE = re.compile(r'^\s*\{\s*type\s*=\s*ladspa\s+name\s*=\s*(\S+)(?:\s|$)')

_LADSPA_INLINE_RE = re.compile(
    r'^(\s*\{\s*type\s*=\s*ladspa\s+name\s*=\s*(\S+)\s.*?control\s*=\s*\{)(.*)(\}\s*\}\s*)$'
)

_LADSPA_CONTROL_RE = re.compile(r'^(\s*control\s*=\s*\{)(.*)(\}\s*\}\s*)$')

_LADSPA_KV_RE = re.compile(r'"([^"]+)"\s*=\s*([-\d.eE]+)')

def _ladspa_control_diff(old_body: str, new_body: str) -> dict[str, float] | None:
    """Changed values between two LADSPA ``control = { … }`` bodies, or None
    when anything but a number differs (a port added, removed or renamed)."""
    old_kv = _LADSPA_KV_RE.findall(old_body)
    new_kv = _LADSPA_KV_RE.findall(new_body)
    if [k for k, _ in old_kv] != [k for k, _ in new_kv]:
        return None
    if _LADSPA_KV_RE.sub('', old_body).split() != _LADSPA_KV_RE.sub('', new_body).split():
        return None
    return {k: float(nv) for (k, ov), (_, nv) in zip(old_kv, new_kv) if float(ov) != float(nv)}

def diff_filter_conf(old_text: str, new_text: str, *, ladspa: bool = False,
                     ) -> dict[str, dict[str, float]] | None:
    """Compare two generated filter-chain conf texts.

    Returns ``{internal_node_name: {"Freq": f, "Q": q, "Gain": g}}`` — only
    the fields that actually changed — for every builtin bq_* node whose
    control literals differ between *old_text* and *new_text*, when the two
    texts are otherwise byte-identical (same nodes, in the same order, same
    links/targets/channels/LADSPA params).

    Returns ``None`` when any other difference is found: a node was added,
    removed, reordered, or retyped; a LADSPA node's params changed; a target,
    channel count, or link changed; etc. — the caller must fall back to a
    full filter-chain restart in that case, since the graph shape itself
    changed and a simple ``pw-cli set-param`` cannot express that.
    """
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    if len(old_lines) != len(new_lines):
        return None

    changed: dict[str, dict[str, float]] = {}
    pending_name: str | None = None
    pending_ladspa: str | None = None

    for old_line, new_line in zip(old_lines, new_lines):
        header = _BQ_HEADER_RE.match(old_line)
        if old_line == new_line:
            if header:
                pending_name = header.group(1)
            if ladspa:
                # Held across the node's other unchanged lines (plugin = …,
                # label = … written on lines of their own) until its control
                # line or the next node's header.
                lheader = _LADSPA_HEADER_RE.match(old_line)
                if lheader:
                    pending_ladspa = lheader.group(1) if 'control' not in old_line else None
                elif (header or _LADSPA_CONTROL_RE.match(old_line)
                      or _BQ_CONTROL_RE.match(old_line)):
                    pending_ladspa = None
            continue

        if ladspa:
            # Opt-in (Apply-All, for Volume Boost / Smart Volume): a comment
            # (the "|  Boost: N dB" header) changes nothing in the graph, and
            # a LADSPA control value is a live Props param like a biquad's
            # ("limiter:Input gain (dB)"). Ports added, removed or renamed
            # still return None.
            if old_line.lstrip().startswith('#') and new_line.lstrip().startswith('#'):
                continue
            old_i, new_i = _LADSPA_INLINE_RE.match(old_line), _LADSPA_INLINE_RE.match(new_line)
            if old_i and new_i:
                if (old_i.group(1), old_i.group(4)) != (new_i.group(1), new_i.group(4)):
                    return None
                fields = _ladspa_control_diff(old_i.group(3), new_i.group(3))
                if fields is None:
                    return None
                if fields:
                    changed.setdefault(old_i.group(2), {}).update(fields)
                continue
            old_c, new_c = _LADSPA_CONTROL_RE.match(old_line), _LADSPA_CONTROL_RE.match(new_line)
            if pending_ladspa and old_c and new_c and not _BQ_CONTROL_RE.match(old_line):
                fields = _ladspa_control_diff(old_c.group(2), new_c.group(2))
                if fields is None:
                    return None
                if fields:
                    changed.setdefault(pending_ladspa, {}).update(fields)
                pending_ladspa = None
                continue

        # Lines differ. The only acceptable difference is a bq_* control
        # block (Freq/Q/Gain literals) belonging to the node named on the
        # immediately preceding (identical) header line. A header line itself
        # is never expected to differ (that would mean a node was renamed or
        # retyped) — if _BQ_HEADER_RE matched old_line here, new_line must be
        # a different header, i.e. a structural change.
        if header is not None:
            return None
        old_m = _BQ_CONTROL_RE.match(old_line)
        new_m = _BQ_CONTROL_RE.match(new_line)
        if not old_m or not new_m or pending_name is None:
            return None

        fields: dict[str, float] = {}
        for key, old_val, new_val in (
            ("Freq", float(old_m.group(1)), float(new_m.group(1))),
            ("Q",    float(old_m.group(2)), float(new_m.group(2))),
            ("Gain", float(old_m.group(3)), float(new_m.group(3))),
        ):
            if old_val != new_val:
                fields[key] = new_val
        if fields:
            changed[pending_name] = fields
        pending_name = None

    return changed

# One-line HeSuVi nodes whose control values can change without the graph
# changing shape (see generate_hesuvi_conf): the per-channel gain stages
# (Immersion + speaker level) and the Distance plate reverb's wet mix.
_HESUVI_GAIN_LINE_RE = re.compile(
    r'^(\s*\{ type = builtin  name = ((?:gain|lvl)\w+)  label = bq_highshelf'
    r'  control = \{ Freq = \S+  Q = \S+  Gain = )([-\d.]+)( \} \})$'
)

_HESUVI_PLATE_LINE_RE = re.compile(
    r'^(\s*\{ type = ladspa  name = (plate_[LR])  .*"Dry/wet mix" = )([-\d.]+)( \} \})$'
)

_HESUVI_HEADER_LINE_PREFIX = "# HeSuVi 7.1 Virtual Surround  |"

_DOWNMIX_MIXER_LINE_RE = re.compile(
    r'^(\s*\{ type = builtin  label = mixer  name = (dmix[LR])  control = \{ )(.*)( \} \})$'
)

_MIXER_GAIN_RE = re.compile(r'"Gain (\d+)" = ([-\d.]+)')

def diff_hesuvi_controls(old_text: str, new_text: str) -> dict[str, float] | None:
    """Controls to live-apply to turn the *old_text* HeSuVi chain into *new_text*.

    Returns ``{"gainFC:Gain": 9.0, "plate_L:Dry/wet mix": 0.4, …}`` when the two
    confs differ only by gain-stage gains, the plate reverb's wet mix and the
    summary header line — i.e. every change ``pw-cli set-param`` can make on
    the running chain. Returns ``None`` on any other difference (a node added
    or removed, as when Distance goes to or from 0, a new boost make-up, an
    HRIR or target change…), which needs the filter-chain restarted.
    """
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    if len(old_lines) != len(new_lines):
        return None
    controls: dict[str, float] = {}
    for old_line, new_line in zip(old_lines, new_lines):
        if old_line == new_line:
            continue
        if old_line.startswith(_HESUVI_HEADER_LINE_PREFIX) and new_line.startswith(_HESUVI_HEADER_LINE_PREFIX):
            continue
        old_dm, new_dm = _DOWNMIX_MIXER_LINE_RE.match(old_line), _DOWNMIX_MIXER_LINE_RE.match(new_line)
        if old_dm and new_dm:
            if old_dm.group(2) != new_dm.group(2):
                return None
            old_g = dict(_MIXER_GAIN_RE.findall(old_dm.group(3)))
            new_g = dict(_MIXER_GAIN_RE.findall(new_dm.group(3)))
            if old_g.keys() != new_g.keys():
                return None
            for idx, val in new_g.items():
                if float(val) != float(old_g[idx]):
                    controls[f"{new_dm.group(2)}:Gain {idx}"] = float(val)
            continue
        for regex, control in ((_HESUVI_GAIN_LINE_RE, "Gain"), (_HESUVI_PLATE_LINE_RE, "Dry/wet mix")):
            old_m, new_m = regex.match(old_line), regex.match(new_line)
            if old_m and new_m:
                break
        else:
            return None
        # Everything but the value itself must be the same node, same params.
        if (old_m.group(1), old_m.group(4)) != (new_m.group(1), new_m.group(4)):
            return None
        controls[f"{new_m.group(2)}:{control}"] = float(new_m.group(3))
    return controls
