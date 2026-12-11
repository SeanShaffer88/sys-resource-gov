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


#: Why memory caps are reported unsupported on macOS (round 6).
#: The kernel answers EINVAL to finite RLIMIT_DATA values, and the
#: other rlimit forms are refused too, or set but not held. The
#: record states the outcome in plain words.
DARWIN_MEMORY_UNSUPPORTED_REASON = (
    "macOS refuses every rlimit form for a memory cap: RLIMIT_DATA, "
    "RLIMIT_RSS, and RLIMIT_AS are refused with EINVAL, or set but "
    "not held. sysgov fails --mem runs on macOS before launch "
    "instead of running the workload with no cap."
)

_KIND_BY_RESOURCE = {
    "RLIMIT_AS": "per_process_virtual_address_space",
    "RLIMIT_DATA": "per_process_data_segment",
    "RLIMIT_RSS": "per_process_resident_set",
}


def memory_capability(platform: Optional[str] = None) -> dict:
    """The memory cap this platform really applies.

    Linux caps virtual address space (RLIMIT_AS), and the record
    says so. It is never a physical RAM cap and never one combined
    budget shared by all children.

    macOS (round 6): the record reports the measured truth for the
    current host. When called for this host (no platform argument),
    it probes the cap once: if a candidate rlimit applies and
    holds, the record names that resource and marks support true.
    If every form is refused or does not hold, the record marks
    support false and gives the reason. A static query for a
    Darwin host that is not this one reports the documented
    outcome: unsupported, with the reason.
    """
    plat = current_platform(platform)
    if plat == "darwin":
        record = {
            "kind": "unsupported",
            "resource": None,
            "supported": False,
            "reason": DARWIN_MEMORY_UNSUPPORTED_REASON,
            "scope": "no memory cap is applied on macOS",
            "physical_ram": False,
            "combined_child_budget": False,
        }
        if platform is None:
            # This host: measure it. The probe is cached in
            # sysgov.memory, so this costs one probe per process.
            from .memory import probe_memory_cap

            applied, problem = probe_memory_cap(512 * 1024**2)
            if applied is not None and problem is None:
                resource = applied["resource"]
                record.update(
                    {
                        "kind": _KIND_BY_RESOURCE.get(resource, "unsupported"),
                        "resource": resource,
                        "supported": True,
                        "scope": "each process in the launched tree gets the same cap",
                    }
                )
                record.pop("reason", None)
            elif problem is not None:
                record["reason"] = problem
        return record
    return {
        "kind": "per_process_virtual_address_space",
        "resource": "RLIMIT_AS",
        "supported": True,
        "scope": "each process in the launched tree gets the same cap",
        "physical_ram": False,
        "combined_child_budget": False,
    }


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
        "memory": memory_capability(plat),
    }
