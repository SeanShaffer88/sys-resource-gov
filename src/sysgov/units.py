from __future__ import annotations

import math

_SUFFIXES = {
    "": 1,
    "B": 1,
    "K": 1024,
    "KB": 1024,
    "M": 1024**2,
    "MB": 1024**2,
    "G": 1024**3,
    "GB": 1024**3,
    "T": 1024**4,
    "TB": 1024**4,
}


def parse_size(text: str) -> int:
    """Parse a byte size like ``512M``, ``2G``, ``1.5GiB``-style or raw bytes into int bytes."""
    if not isinstance(text, str):
        raise ValueError(f"size must be a string, got {type(text).__name__}")
    cleaned = text.strip().upper().replace("IB", "B").replace("I", "")
    if not cleaned:
        raise ValueError("empty size string")
    for suffix in sorted(_SUFFIXES, key=len, reverse=True):
        if suffix and cleaned.endswith(suffix):
            number = cleaned[: -len(suffix)]
            break
    else:
        suffix, number = "", cleaned
    try:
        value = float(number)
    except ValueError:
        raise ValueError(f"invalid size: {text!r}") from None
    if not math.isfinite(value):
        raise ValueError(f"size must be finite: {text!r}")
    if value <= 0:
        raise ValueError(f"size must be positive: {text!r}")
    result = value * _SUFFIXES[suffix]
    if not math.isfinite(result) or result < 1:
        raise ValueError(f"size is out of range: {text!r}")
    return int(result)


def parse_percent(text: str) -> float:
    """Parse a CPU percentage of total machine capacity, in the range (0, 100]."""
    try:
        value = float(text)
    except (TypeError, ValueError):
        raise ValueError(f"invalid percent: {text!r}") from None
    if not math.isfinite(value):
        raise ValueError(f"percent must be finite: {text!r}")
    if not 0.0 < value <= 100.0:
        raise ValueError(f"percent must be in (0, 100], got {text!r}")
    return value


def format_bytes(num_bytes: int) -> str:
    value = float(num_bytes)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024.0 or unit == "TiB":
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} TiB"
