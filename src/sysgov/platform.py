"""Platform support checks and capability reporting.

sysgov uses POSIX process groups, POSIX signals, and POSIX resource
limits. It supports Linux and macOS. It has no native Windows backend.
"""
from __future__ import annotations

import sys
from typing import Optional

SUPPORTED_PLATFORMS = ("linux", "darwin")


class UnsupportedPlatformError(RuntimeError):
    """Raised when sysgov runs on a platform it cannot govern."""


def current_platform(platform: Optional[str] = None) -> str:
    return sys.platform if platform is None else platform


def is_supported(platform: Optional[str] = None) -> bool:
    plat = current_platform(platform)
    return plat == "darwin" or plat.startswith("linux")


def unsupported_message(platform: Optional[str] = None) -> str:
    plat = current_platform(platform)
    return (
        f"unsupported platform: {plat!r}. "
        "sysgov supports Linux and macOS only. "
        "It uses POSIX signals, POSIX process groups, and POSIX resource limits. "
        "Native Windows is not supported. "
        "On Windows, install WSL2. Run sysgov inside the Linux distribution. "
        "WSL governs Linux workloads only. It does not govern native Windows processes."
    )


def ensure_supported(platform: Optional[str] = None) -> None:
    if not is_supported(platform):
        raise UnsupportedPlatformError(unsupported_message(platform))


def capabilities(platform: Optional[str] = None) -> dict:
    """Machine-readable capability record. It is stable for scripts."""
    plat = current_platform(platform)
    return {
        "platform": plat,
        "supported": is_supported(plat),
        "cpu": {
            "kind": "average_throttle",
            "hard_cap": False,
            "method": "SIGSTOP/SIGCONT duty cycle over a control period",
            "unit": "percent_of_total_machine_capacity",
        },
        "memory": {
            "kind": "per_process_virtual_address_space",
            "resource": "RLIMIT_AS",
            "scope": "each process in the launched tree gets the same cap",
            "physical_ram": False,
            "combined_child_budget": False,
        },
    }
