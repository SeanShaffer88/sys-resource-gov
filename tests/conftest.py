"""Shared test helpers.

Round 6: the memory-cap truth differs by platform, and on macOS it
is a runtime fact, not a constant. The macOS kernel refuses every
rlimit form for a memory cap (EINVAL), or sets one that does not
hold, so the honest macOS outcome is the clear unsupported error.
On a host where a candidate does apply and hold, the outcome is
enforcement. This fixture is the ONE place that decides which
outcome a memory test must expect. It asks the product itself, per
cap size, through the same probe a real run uses.
"""
from __future__ import annotations

import pytest

from sysgov.memory import check_memory_limit

_cache: dict = {}


@pytest.fixture(scope="session")
def memory_mode():
    """Return ``mode(cap_bytes) -> "enforced" | "unsupported"``.

    "enforced" means a cap of that size applies and holds on this
    host, so memory tests assert enforcement. "unsupported" means
    the platform refuses the cap, so memory tests assert the clear
    unsupported error and that the workload never ran. Linux is
    "enforced" for every workable cap size.
    """

    def mode(cap_bytes: int) -> str:
        if cap_bytes not in _cache:
            _cache[cap_bytes] = (
                "enforced"
                if check_memory_limit(cap_bytes) is None
                else "unsupported"
            )
        return _cache[cap_bytes]

    return mode
