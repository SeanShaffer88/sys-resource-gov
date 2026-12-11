from __future__ import annotations

import math
import os
import subprocess
import sys
from typing import Callable, List, Optional, Tuple

try:  # POSIX only. Guard the import so other platforms get a clear error.
    import resource
except ImportError:  # pragma: no cover - exercised on non-POSIX platforms
    resource = None  # type: ignore[assignment]

from .platform import UnsupportedPlatformError, memory_capability, unsupported_message


def _validate_limit(limit_bytes: int) -> None:
    if isinstance(limit_bytes, float) and not math.isfinite(limit_bytes):
        raise ValueError("limit_bytes must be finite")
    if limit_bytes <= 0:
        raise ValueError("limit_bytes must be positive")


def memory_limit_resources(platform: Optional[str] = None) -> List[Tuple[int, bool]]:
    """The rlimits the memory cap applies, as ``(constant, required)``.

    Linux: RLIMIT_AS (virtual address space), required.
    macOS: RLIMIT_DATA (data segment), required. RLIMIT_AS is not
    usable there: a normal framework process maps far more virtual
    space than a useful cap, so the set fails or the child cannot
    start. RLIMIT_RSS is added as not required: Darwin accepts it on
    some versions only, so it is applied where the system takes it.
    """
    plat = sys.platform if platform is None else platform
    if resource is None:
        raise UnsupportedPlatformError(unsupported_message(plat))
    if plat == "darwin":
        if not hasattr(resource, "RLIMIT_DATA"):
            raise UnsupportedPlatformError(unsupported_message(plat))
        limits = [(resource.RLIMIT_DATA, True)]
        if hasattr(resource, "RLIMIT_RSS"):
            limits.append((resource.RLIMIT_RSS, False))
        return limits
    if not hasattr(resource, "RLIMIT_AS"):
        raise UnsupportedPlatformError(unsupported_message(plat))
    return [(resource.RLIMIT_AS, True)]


def memory_limit_preexec(limit_bytes: int) -> Callable[[], None]:
    """Return a preexec function that caps the child's memory.

    The cap kind depends on the platform (see
    :func:`memory_limit_resources` and
    :func:`sysgov.platform.memory_capability`): virtual address
    space on Linux, data segment on macOS. Each descendant gets the
    same cap, because the limit is inherited at fork. It is not a
    cap on physical RAM. It is not one combined budget shared by
    all children.
    """
    _validate_limit(limit_bytes)
    limits = memory_limit_resources()

    def _apply() -> None:
        for constant, required in limits:
            try:
                resource.setrlimit(constant, (limit_bytes, limit_bytes))
            except (OSError, ValueError):
                if required:
                    raise
                # Not-required limits (RLIMIT_RSS on Darwin) are
                # applied only where the system accepts them.

    return _apply


def check_memory_limit(limit_bytes: int) -> Optional[str]:
    """Probe whether the memory cap can be applied on this platform.

    Runs a trivial child under the same preexec limit. Returns None
    when the cap applies. Returns a clear error text when it does
    not, so the caller can fail before the real workload starts.
    The workload never runs unlimited in silence.
    """
    _validate_limit(limit_bytes)
    try:
        preexec = memory_limit_preexec(limit_bytes)
    except (UnsupportedPlatformError, ValueError) as exc:
        return str(exc)
    try:
        proc = subprocess.run(
            [sys.executable, "-c", "pass"],
            preexec_fn=preexec,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
        )
    except Exception as exc:  # a failed preexec surfaces here, unnamed
        cap = memory_capability()
        return (
            f"memory limit of {limit_bytes} bytes could not be applied "
            f"on this platform ({cap['resource']}): {exc}"
        )
    if proc.returncode != 0:
        cap = memory_capability()
        return (
            f"memory limit of {limit_bytes} bytes could not be applied "
            f"on this platform ({cap['resource']}): a probe process "
            f"under the cap exited with status {proc.returncode}"
        )
    return None


def total_memory_bytes() -> Optional[int]:
    """Total physical memory in bytes, or None when it cannot be determined."""
    try:
        if os.path.isdir("/proc"):
            with open("/proc/meminfo", "r", encoding="ascii") as fh:
                for line in fh:
                    if line.startswith("MemTotal:"):
                        return int(line.split()[1]) * 1024
        if sys.platform == "darwin":
            out = subprocess.run(
                ["sysctl", "-n", "hw.memsize"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            return int(out)
    except (OSError, subprocess.CalledProcessError, ValueError):
        pass
    return None
