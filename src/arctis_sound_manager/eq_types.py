# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later

"""
eq_types.py — Shared EQ data types used by both the daemon and the GUI.

Kept free of any Qt / PySide6 imports so the daemon-side modules
(sonar_to_pipewire, dbus_service) can import EqBand and PW_LABEL without
pulling in the entire Qt stack.
"""
from __future__ import annotations

from dataclasses import dataclass

# ── PipeWire biquad filter label map ─────────────────────────────────────────

PW_LABEL: dict[str, str] = {
    "peakingEQ":    "bq_peaking",
    "lowPass":      "bq_lowpass",
    "highPass":     "bq_highpass",
    "lowShelving":  "bq_lowshelf",
    "highShelving": "bq_highshelf",
    # Sonar's other filter types (SoundStage.Models Filter.FilterType, the
    # RBJ cookbook set). PipeWire's bandpass is the constant 0 dB peak one;
    # bandPassPeakQ (peak gain = Q) is that plus a linear gain stage, see
    # sonar_to_pipewire._band_slot_rack. byPass is never emitted.
    "notchFilter":     "bq_notch",
    "allPass":         "bq_allpass",
    "bandPassPeak0dB": "bq_bandpass",
    "bandPassPeakQ":   "bq_bandpass",
}

# Where an unused pass filter lets everything through: the one frequency out of
# the 20-20000 Hz range it may have. Above half of any sample rate for the
# low-pass.
PARKED_FREQ: dict[str, float] = {"bq_highpass": 0.0, "bq_lowpass": 192000.0}

# ── EQ band dataclass ─────────────────────────────────────────────────────────


@dataclass
class EqBand:
    freq: float = 1000.0
    gain: float = 0.0
    q: float = 0.707
    type: str = "peakingEQ"
    enabled: bool = True
