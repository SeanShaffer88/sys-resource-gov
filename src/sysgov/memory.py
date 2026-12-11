from __future__ import annotations

import math
import os
import subprocess
import sys
from typing import Callable, Optional

try:  # POSIX only. Guard the import so other platforms get a clear error.
    import resource
except ImportError:  # pragma: no cover - exercised on non-POSIX platforms
    resource = None  # type: ignore[assignment]

from .platform import UnsupportedPlatformError, unsupported_message


def memory_limit_preexec(limit_bytes: int) -> Callable[[], None]:
    """Return a preexec function that caps the child's address space (RLIMIT_AS).

    The cap is a per-process virtual address-space cap. Each descendant gets
    the same cap, because the limit is inherited at fork. It is not a cap on
    physical RAM. It is not one combined budget shared by all children.
    """
    if resource is None or not hasattr(resource, "RLIMIT_AS"):
        raise UnsupportedPlatformError(unsupported_message())
    if isinstance(limit_bytes, float) and not math.isfinite(limit_bytes):
        raise ValueError("limit_bytes must be finite")
    if limit_bytes <= 0:
        raise ValueError("limit_bytes must be positive")

    def _apply() -> None:
        resource.setrlimit(resource.RLIMIT_AS, (limit_bytes, limit_bytes))

    return _apply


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
