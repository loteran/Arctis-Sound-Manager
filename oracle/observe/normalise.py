"""Normalisation of log lines, paths and names so repeats compare equal."""
from __future__ import annotations

import re

_TS = re.compile(
    r"^\s*(\[?\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}([.,]\d+)?(Z|[+-]\d{2}:?\d{2})?\]?"
    r"|\[?\d{2}:\d{2}:\d{2}([.,]\d+)?\]?"
    r"|[A-Z][a-z]{2} +\d+ \d{2}:\d{2}:\d{2}(\.\d+)?)\s*")
_UUID = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_HEX0X = re.compile(r"\b0x[0-9a-fA-F]+\b")
_HEXLONG = re.compile(r"\b(?=[0-9a-fA-F]*\d)[0-9a-fA-F]{8,}\b")
_NUM = re.compile(r"\d+")
_SPACE = re.compile(r"\s+")
_PW_PREFIX = re.compile(r"^\s*[A-Z] \[[^\]]*\]\s*")   # pipewire "E [time][ ...]" prefix


def normalise_line(line: str) -> str:
    """Replace timestamps, ids, hex and digits; collapse whitespace."""
    s = _PW_PREFIX.sub("", line.rstrip("\n"))
    s = _TS.sub("", s)
    s = _UUID.sub("U", s)
    s = _HEX0X.sub("H", s)
    s = _HEXLONG.sub("H", s)
    s = _NUM.sub("N", s)
    return _SPACE.sub(" ", s).strip()


def normalise_name(name: str) -> str:
    """Names of nodes/clients: digits and hex ids replaced."""
    return _NUM.sub("N", _HEX0X.sub("H", name))


def normalise_path(path: str) -> str:
    return _NUM.sub("N", _HEXLONG.sub("H", path))


def normalise_argv(argv: list[str], limit: int = 6) -> str:
    """argv as a stable key: digits replaced, long argv truncated."""
    parts = [normalise_name(a) for a in argv[:limit]]
    if len(argv) > limit:
        parts.append("...")
    return " ".join(parts)
