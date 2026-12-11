"""Round-6 regression tests: the final Darwin memory design.

The macOS kernel answers EINVAL to finite RLIMIT_DATA values, and
the other rlimit forms are refused too, or set but not held. The
Darwin apply step now tries the candidate resources in order —
RLIMIT_DATA, RLIMIT_RSS, RLIMIT_AS — through the libc backend. The
first candidate the kernel accepts wins and is reported by name.
When every candidate fails, the outcome is the honest unsupported
error, and capabilities report memory support as false on Darwin
with the reason.

These tests run on Linux with a mocked libc backend. The Darwin
kernel answers themselves stay Unverified until the macOS CI run.
"""
from __future__ import annotations

import pytest

from sysgov import memory
from sysgov.platform import memory_capability

MIB = 1024 * 1024
CAP = 64 * MIB


def _const(name: str) -> int:
    value = memory._constant(name, True)
    assert value is not None
    return value


def test_darwin_candidates_are_tried_in_order(monkeypatch) -> None:
    tried = []

    def fake_setrlimit(constant: int, soft: int, hard: int) -> None:
        tried.append(constant)
        raise OSError(22, "Invalid argument")

    monkeypatch.setattr(memory, "_libc_setrlimit", fake_setrlimit)
    with pytest.raises(memory.MemoryLimitApplyError):
        memory.apply_memory_limit(CAP, platform="darwin")
    order = []
    for constant in tried:
        if constant not in order:
            order.append(constant)
    expected = [
        _const(name)
        for name in ("RLIMIT_DATA", "RLIMIT_RSS", "RLIMIT_AS")
        if memory._constant(name, False) is not None
    ]
    assert order == expected


def test_darwin_second_candidate_wins_and_is_named(monkeypatch) -> None:
    data = _const("RLIMIT_DATA")

    def fake_setrlimit(constant: int, soft: int, hard: int) -> None:
        if constant == data:
            raise OSError(22, "Invalid argument")

    monkeypatch.setattr(memory, "_libc_setrlimit", fake_setrlimit)
    record = memory.apply_memory_limit(CAP, platform="darwin")
    assert record is not None
    assert record["resource"] == "RLIMIT_RSS"
    assert record["effective_bytes"] == CAP
    assert record["requested_bytes"] == CAP


def test_darwin_all_candidates_fail_lists_each_attempt(monkeypatch) -> None:
    def fake_setrlimit(constant: int, soft: int, hard: int) -> None:
        raise OSError(22, "Invalid argument")

    monkeypatch.setattr(memory, "_libc_setrlimit", fake_setrlimit)
    with pytest.raises(memory.MemoryLimitApplyError) as excinfo:
        memory.apply_memory_limit(CAP, platform="darwin")
    text = str(excinfo.value)
    assert "RLIMIT_DATA" in text
    assert "RLIMIT_RSS" in text
    assert "RLIMIT_AS" in text
    assert "Invalid argument" in text


def test_unsupported_message_names_macos_attempts_and_outcome() -> None:
    text = memory.memory_unsupported_message(
        CAP, "The kernel refused every rlimit form: RLIMIT_DATA: EINVAL."
    )
    assert "macOS" in text
    assert "not supported" in text
    assert "RLIMIT_DATA" in text
    assert "EINVAL" in text
    assert "did not run" in text
    assert "Linux" in text


def test_darwin_capability_reports_unsupported_with_reason() -> None:
    cap = memory_capability("darwin")
    assert cap["supported"] is False
    assert cap["kind"] == "unsupported"
    assert "EINVAL" in cap["reason"]
    assert cap["physical_ram"] is False
    assert cap["combined_child_budget"] is False


def test_linux_capability_still_reports_supported() -> None:
    cap = memory_capability("linux")
    assert cap["supported"] is True
    assert cap["resource"] == "RLIMIT_AS"
