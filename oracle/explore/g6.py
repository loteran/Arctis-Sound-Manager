"""G6, real sound: reference tone, level analysis and expectation (pure).

Method: a 1 kHz sine, 1 s, -20 dBFS peak (so -23.0 dBFS RMS), stereo, is played
into a channel sink while the monitor of the channel's device is recorded.
Levels are computed over the loud part of the recording only (the recording
starts before and ends after the tone).

Expectation, per channel: the level measured right after the first settle with
neutral settings (the baseline), moved only by the *known* gain changes since:
the channel sink's own volume (read from the live node: ``volume`` x mean of
``channelVolumes``). Everything else that changes the level (any EQ, the
spatial convolver, Sonar mode) gets a wide tolerance in v1: +-12 dB, because
the bench has no per-preset gain model. Neutral: +-3 dB.

Violations: ``silence`` (below -60 dBFS on a channel that should be audible),
``clipping`` (peak >= -0.1 dBFS: ASM's own processing, the tone is at -20),
``level`` (further from the expectation than the tolerance).
"""
from __future__ import annotations

import array
import math
import struct
import sys

from .g1 import Violation

RATE = 48000
TONE_HZ = 1000.0
TONE_PEAK_DB = -20.0
TONE_RMS_DB = TONE_PEAK_DB - 3.0103
SILENCE_DB = -60.0
CLIP_DB = -0.1
INAUDIBLE_DB = -55.0        # an expectation below this: silence is not a finding
NARROW_TOL_DB = 3.0
WIDE_TOL_DB = 12.0
BLOCK_S = 0.1


def db(x: float) -> float:
    return 20.0 * math.log10(x) if x > 1e-12 else -240.0


def tone_samples(seconds: float = 1.0, rate: int = RATE, hz: float = TONE_HZ,
                 peak_db: float = TONE_PEAK_DB, fade_s: float = 0.01) -> array.array:
    """Interleaved stereo float32 sine with short fades (no click)."""
    amp = 10 ** (peak_db / 20.0)
    n = int(seconds * rate)
    fade = max(1, int(fade_s * rate))
    out = array.array("f", bytes(8 * n))
    for i in range(n):
        env = min(1.0, i / fade, (n - 1 - i) / fade)
        v = amp * env * math.sin(2.0 * math.pi * hz * i / rate)
        out[2 * i] = v
        out[2 * i + 1] = v
    return out


def tone_bytes(**kw) -> bytes:
    a = tone_samples(**kw)
    if sys.byteorder != "little":
        a.byteswap()
    return a.tobytes()


def samples_from_bytes(raw: bytes) -> array.array:
    raw = raw[: len(raw) - len(raw) % 8]            # whole stereo float32 frames
    a = array.array("f")
    a.frombytes(raw)
    if sys.byteorder != "little":
        a.byteswap()
    return a


def analyse(samples, rate: int = RATE, channels: int = 2) -> dict:
    """``{"rms_db", "peak_db", "active_s"}`` of an interleaved float buffer.

    RMS is taken over the blocks that are within 6 dB of the loudest block
    (the tone itself, not the silence around it); ``active_s`` is their total
    length. An empty or silent buffer gives -240 dBFS.
    """
    n = len(samples) // channels
    if n == 0:
        return {"rms_db": -240.0, "peak_db": -240.0, "active_s": 0.0}
    peak = max(abs(min(samples)), abs(max(samples)))
    block = max(1, int(BLOCK_S * rate))
    powers = []
    for start in range(0, n - block + 1 if n >= block else 1, block):
        seg = samples[start * channels:(start + block) * channels]
        powers.append(sum(v * v for v in seg) / max(1, len(seg)))
    loudest = max(powers) if powers else 0.0
    if loudest <= 1e-24:
        return {"rms_db": -240.0, "peak_db": db(peak), "active_s": 0.0}
    active = [p for p in powers if p >= loudest / 4.0]          # within 6 dB
    mean_power = sum(active) / len(active)
    return {"rms_db": 10.0 * math.log10(mean_power), "peak_db": db(peak),
            "active_s": len(active) * block / rate}


def node_volume(params: dict) -> tuple[float, bool]:
    """(linear gain, muted) from a pw-dump node's ``Props`` params."""
    gain, muted = 1.0, False
    for props in (params or {}).get("Props", []) or []:
        if not isinstance(props, dict):
            continue
        if "volume" in props:
            gain = float(props["volume"])
        cv = props.get("channelVolumes")
        if cv:
            gain *= sum(float(x) for x in cv) / len(cv)
        if "mute" in props:
            muted = bool(props["mute"])
    return gain, muted


def expected_rms(baseline_rms: float | None, vol_now: float, vol_base: float) -> float:
    base = baseline_rms if baseline_rms is not None and baseline_rms > SILENCE_DB else TONE_RMS_DB
    if vol_base <= 1e-6:
        return base
    return base + db(max(vol_now, 1e-9) / vol_base)


def judge_tone(channel: str, device: str, measured: dict, *, baseline_rms: float | None,
               vol_now: float, vol_base: float, muted: bool, wide: bool) -> list[Violation]:
    """Compare one measurement with its expectation."""
    if muted or vol_now <= 1e-4:
        return []                                    # silence is the right answer
    exp = expected_rms(baseline_rms, vol_now, vol_base)
    tol = WIDE_TOL_DB if wide else NARROW_TOL_DB
    where = f"{channel} -> {device}"
    out: list[Violation] = []
    rms, peak = measured["rms_db"], measured["peak_db"]
    if rms < SILENCE_DB:
        if exp > INAUDIBLE_DB:
            out.append(Violation(
                "G6", "silence", channel,
                f"{where}: tone not heard (rms {rms:.1f} dBFS, peak {peak:.1f}); "
                f"volume {vol_now:.2f}, expected about {exp:.1f} dBFS"))
        return out
    if peak >= CLIP_DB:
        out.append(Violation("G6", "clipping", channel,
                             f"{where}: peak {peak:.2f} dBFS from a -20 dBFS tone"))
    if abs(rms - exp) > tol:
        out.append(Violation(
            "G6", "level", channel,
            f"{where}: rms {rms:.1f} dBFS, expected {exp:.1f} +-{tol:.0f} dB "
            f"({rms - exp:+.1f} dB; volume {vol_now:.2f}, "
            f"baseline {baseline_rms if baseline_rms is not None else float('nan'):.1f})"))
    return out


def pack_float32(values) -> bytes:        # test helper
    return struct.pack(f"<{len(values)}f", *values)
