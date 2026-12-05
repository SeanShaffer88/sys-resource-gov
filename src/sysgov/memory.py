from __future__ import annotations

import os
import resource
import subprocess
import sys
from typing import Callable, Optional


def memory_limit_preexec(limit_bytes: int) -> Callable[[], None]:
    """Return a preexec function that caps the child's address space (RLIMIT_AS).

    The limit is inherited by all descendants of the spawned command, which
    covers compilers, test runners and other build subprocesses.
    """
    if not hasattr(resource, "RLIMIT_AS"):
        raise RuntimeError("RLIMIT_AS is not supported on this platform")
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
