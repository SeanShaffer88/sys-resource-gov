"""Round 5 regression tests: the Darwin libc setrlimit backend.

On macOS, CPython's ``resource.setrlimit`` refuses every pair the
CI tried before the kernel call is reached. The Darwin backend
therefore calls libc ``setrlimit`` directly through ctypes. These
tests run on Linux. They cover the pure parts: the C struct layout,
the unsigned value mapping, the backend selection, and the errno
surfacing through a mocked libc backend. The Darwin syscall itself
stays Unverified until the macOS CI run.
"""
from __future__ import annotations

import ctypes
import struct

import pytest

from sysgov import memory

MIB = 1024 * 1024


def test_rlimit_struct_layout_is_two_uint64() -> None:
    assert ctypes.sizeof(memory._RlimitStruct) == 16
    pair = memory._make_rlimit(64 * MIB, 128 * MIB)
    assert pair.rlim_cur == 64 * MIB
    assert pair.rlim_max == 128 * MIB
    raw = ctypes.string_at(ctypes.addressof(pair), ctypes.sizeof(pair))
    assert struct.unpack("<QQ", raw) == (64 * MIB, 128 * MIB)


def test_rlim_uint_maps_infinity_to_all_ones() -> None:
    assert memory._rlim_uint(-1) == (1 << 64) - 1
    assert memory._rlim_uint(5) == 5
    assert memory._rlim_uint((1 << 64) - 1) == (1 << 64) - 1


def test_backend_selection_routes_darwin_to_libc() -> None:
    assert memory._setrlimit_for("darwin") is memory._libc_setrlimit
    assert memory._setrlimit_for("linux") is memory._resource_setrlimit


def test_darwin_apply_uses_libc_backend_with_cap_pair_first(monkeypatch) -> None:
    calls = []

    def fake_setrlimit(constant: int, soft: int, hard: int) -> None:
        calls.append((constant, soft, hard))

    monkeypatch.setattr(memory, "_libc_setrlimit", fake_setrlimit)
    record = memory.apply_memory_limit(64 * MIB, platform="darwin")
    assert record is not None
    assert record["resource"] == "RLIMIT_DATA"
    assert record["effective_bytes"] == 64 * MIB
    data = memory._constant("RLIMIT_DATA", True)
    assert calls[0] == (data, 64 * MIB, 64 * MIB)


def test_darwin_apply_surfaces_the_libc_errno(monkeypatch) -> None:
    def failing_setrlimit(constant: int, soft: int, hard: int) -> None:
        raise OSError(22, "Invalid argument")

    monkeypatch.setattr(memory, "_libc_setrlimit", failing_setrlimit)
    with pytest.raises(memory.MemoryLimitApplyError) as excinfo:
        memory.apply_memory_limit(64 * MIB, platform="darwin")
    text = str(excinfo.value)
    assert "RLIMIT_DATA" in text
    assert "OSError" in text
    assert "Invalid argument" in text


def test_linux_apply_keeps_the_resource_backend(monkeypatch) -> None:
    calls = []

    def fake_setrlimit(constant: int, soft: int, hard: int) -> None:
        calls.append((constant, soft, hard))

    monkeypatch.setattr(memory, "_resource_setrlimit", fake_setrlimit)
    record = memory.apply_memory_limit(64 * MIB, platform="linux")
    assert record is not None
    assert record["resource"] == "RLIMIT_AS"
    assert calls[0][1:] == (64 * MIB, 64 * MIB)
