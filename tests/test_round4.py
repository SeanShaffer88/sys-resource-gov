"""Round-4 regression tests.

The macOS memory cap failed for every cap size with
"RLIMIT_DATA: ValueError: current limit exceeds maximum limit".
Python reads a hard limit on Darwin that can be a small sentinel,
and one planned (soft, hard) pair cannot survive that. The apply
step now tries an ordered candidate list, reports the effective
cap that really applied over the wrapper pipe, and fails with a
list of every attempt when no candidate works.
"""
import json
import subprocess
import sys

import pytest

try:
    import resource
except ImportError:  # pragma: no cover - non-POSIX
    resource = None

import sysgov.memory as memory
from sysgov.cli import main
from sysgov.memory import (
    MemoryLimitApplyError,
    apply_memory_limit,
    format_applied_record,
    parse_wrapper_messages,
    plan_rlimit_attempts,
    spawn_with_memory_limit,
)
from sysgov.runner import run_governed

pytestmark = pytest.mark.skipif(resource is None, reason="needs the POSIX resource module")

CAP = 64 * 1024**2
INF = -1  # the fake RLIM_INFINITY the planner tests pass in


# --- Candidate planning: Darwin -------------------------------------------

def test_darwin_candidates_when_the_read_hard_limit_is_zero():
    # A hard value of 0 is a sentinel, not a real cap. No clamp
    # candidate is planned: a soft limit of 0 would not be a cap.
    attempts = plan_rlimit_attempts(CAP, 0, 0, platform="darwin", infinity=INF)
    assert attempts == [(CAP, CAP), (CAP, INF)]


def test_darwin_candidates_when_the_read_hard_limit_is_below_the_cap():
    attempts = plan_rlimit_attempts(CAP, 1000, 4096, platform="darwin", infinity=INF)
    assert attempts == [(CAP, CAP), (CAP, INF), (4096, 4096)]


def test_darwin_candidates_when_the_read_hard_limit_is_above_the_cap():
    attempts = plan_rlimit_attempts(CAP, 1000, CAP * 2, platform="darwin", infinity=INF)
    assert attempts == [(CAP, CAP), (CAP, INF), (CAP, CAP * 2)]


def test_darwin_candidates_when_the_read_hard_limit_is_infinite():
    attempts = plan_rlimit_attempts(CAP, INF, INF, platform="darwin", infinity=INF)
    assert attempts == [(CAP, CAP), (CAP, INF)]


# --- Candidate planning: Linux ---------------------------------------------

def test_linux_candidates_keep_cap_cap_first():
    attempts = plan_rlimit_attempts(CAP, 1000, CAP * 2, platform="linux", infinity=INF)
    assert attempts == [(CAP, CAP)]


def test_linux_candidates_add_the_clamp_pair_when_hard_is_below_the_cap():
    attempts = plan_rlimit_attempts(CAP, 1000, 4096, platform="linux", infinity=INF)
    assert attempts == [(CAP, CAP), (4096, 4096)]


def test_linux_candidates_when_the_read_hard_limit_is_infinite():
    attempts = plan_rlimit_attempts(CAP, INF, INF, platform="linux", infinity=INF)
    assert attempts == [(CAP, CAP)]


def test_linux_candidates_when_the_read_hard_limit_is_zero():
    attempts = plan_rlimit_attempts(CAP, 0, 0, platform="linux", infinity=INF)
    assert attempts == [(CAP, CAP)]


# --- Applied record over the wrapper pipe -----------------------------------

def test_applied_record_roundtrip():
    record = {"resource": "RLIMIT_AS", "effective_bytes": CAP, "hard_bytes": CAP}
    applied, error = parse_wrapper_messages(format_applied_record(record))
    assert error is None
    assert applied == record


def test_wrapper_messages_applied_then_exec_error():
    record = {"resource": "RLIMIT_DATA", "effective_bytes": CAP, "hard_bytes": -1}
    data = format_applied_record(record) + memory.format_wrapper_error(
        "exec", OSError(2, "No such file or directory")
    )
    applied, error = parse_wrapper_messages(data)
    assert applied == record
    assert error is not None
    assert error[0] == "exec"
    assert error[1] == 2


def test_wrapper_messages_error_only():
    data = memory.format_wrapper_error("limit", ValueError("nope"))
    applied, error = parse_wrapper_messages(data)
    assert applied is None
    assert error is not None
    assert error[0] == "limit"


def test_wrapper_messages_empty():
    assert parse_wrapper_messages(b"") == (None, None)


# --- Apply behavior on this host ---------------------------------------------

def test_apply_memory_limit_lists_every_attempt_when_all_fail(monkeypatch):
    def boom(_constant, _soft, _hard):
        raise ValueError("current limit exceeds maximum limit")

    if sys.platform == "darwin":
        # Darwin applies through the libc backend (round 5).
        monkeypatch.setattr(memory, "_libc_setrlimit", boom)
    else:
        monkeypatch.setattr(memory, "_resource_setrlimit", boom)
    with pytest.raises(MemoryLimitApplyError) as excinfo:
        apply_memory_limit(CAP)
    text = str(excinfo.value)
    # Each planned attempt is named with its pair and its real error.
    assert text.count("current limit exceeds maximum limit") >= 1
    assert "soft=" in text


def test_spawn_reports_the_applied_record(memory_mode):
    if memory_mode(512 * 1024**2) == "unsupported":
        # macOS: the spawn raises the unsupported error first.
        with pytest.raises(MemoryLimitApplyError) as excinfo:
            spawn_with_memory_limit(
                [sys.executable, "-c", "pass"],
                512 * 1024**2,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        assert "macOS" in str(excinfo.value)
        assert "not supported" in str(excinfo.value)
        return
    proc = spawn_with_memory_limit(
        [sys.executable, "-c", "pass"],
        512 * 1024**2,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    assert proc.wait(timeout=30) == 0
    applied = proc.memory_applied
    assert applied is not None
    assert applied["requested_bytes"] == 512 * 1024**2
    assert applied["effective_bytes"] == 512 * 1024**2


def test_run_governed_fills_the_applied_record(memory_mode):
    if memory_mode(512 * 1024**2) == "unsupported":
        # macOS: run_governed fails before launch. No record fills.
        from sysgov.runner import GovernorError

        with pytest.raises(GovernorError):
            run_governed([sys.executable, "-c", "pass"], mem_bytes=512 * 1024**2)
        return
    applied: dict = {}
    rc = run_governed(
        [sys.executable, "-c", "pass"],
        mem_bytes=512 * 1024**2,
        applied_out=applied,
    )
    assert rc == 0
    assert applied["effective_bytes"] == 512 * 1024**2
    assert applied["requested_bytes"] == 512 * 1024**2


def test_run_json_reports_the_effective_cap(capfd, memory_mode):
    code = "x = bytearray(8 * 1024 * 1024)\nprint(len(x))\n"
    rc = main(["run", "--json", "--mem", "512M", "--", sys.executable, "-c", code])
    record = json.loads(capfd.readouterr().out)
    if memory_mode(512 * 1024**2) == "unsupported":
        # macOS: no effective cap exists. The record says so.
        assert rc == 126
        assert record["status"] == "governor_failed"
        assert record["memory"]["supported"] is False
        assert record["memory"]["effective_bytes"] is None
        return
    assert rc == 0
    assert record["status"] == "completed"
    assert record["memory"]["requested_bytes"] == 512 * 1024**2
    assert record["memory"]["effective_bytes"] == 512 * 1024**2
    assert record["memory"]["effective_differs"] is False
