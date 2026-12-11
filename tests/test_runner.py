import os
import shutil
import subprocess
import sys
import time

import pytest

from sysgov.cpu import cpu_count, sample_group_cpu_seconds
from sysgov.runner import GovernorError, run_governed, watch_pid

# Portable command paths: true/false live in /usr/bin on macOS and in
# /bin or /usr/bin on Linux, so resolve them instead of hard-coding.
TRUE = shutil.which("true") or "/usr/bin/true"
FALSE = shutil.which("false") or "/usr/bin/false"
SH = shutil.which("sh") or "/bin/sh"
SLEEP = shutil.which("sleep") or "/bin/sleep"


def test_run_governed_exit_code_zero():
    assert run_governed([TRUE]) == 0


def test_run_governed_exit_code_propagates():
    assert run_governed([FALSE]) == 1
    assert run_governed([SH, "-c", "exit 42"]) == 42


def test_run_governed_rejects_empty_command():
    with pytest.raises(ValueError):
        run_governed([])


def test_run_governed_signal_killed_child_maps_to_128_plus_signum():
    assert run_governed([SH, "-c", "kill -TERM $$"]) == 143
    assert run_governed([SH, "-c", "kill -KILL $$"]) == 137


def test_cpu_limit_slows_busy_loop():
    # Fixed amount of CPU-bound work, not wall-clock-bound. The work
    # is large and the governor period is long on purpose: on a loaded
    # CI runner a small burner and a short period make the wall-time
    # ratio swing with scheduler noise (a ratio of about 1.34 was seen
    # on Ubuntu against the 1.4 bound, with the throttle itself
    # working). A bigger sample of governed periods keeps the ratio
    # stable without weakening the slowdown claim.
    burner = "x = 0\nfor i in range(12 * 10**6):\n    x += i\n"
    if 0.10 * cpu_count() >= 1.0:
        pytest.skip("machine has too few cores for a meaningful throttle test")
    start = time.monotonic()
    assert run_governed([sys.executable, "-c", burner]) == 0
    unthrottled = time.monotonic() - start
    start = time.monotonic()
    rc = run_governed([sys.executable, "-c", burner], cpu_percent=10.0, period=0.5, tick=0.05)
    throttled = time.monotonic() - start
    assert rc == 0
    assert throttled >= unthrottled * 1.4


def test_no_cpu_limit_runs_at_full_speed():
    burner = "x = 0\nfor i in range(4 * 10**6):\n    x += i\n"
    start = time.monotonic()
    rc = run_governed([sys.executable, "-c", burner], cpu_percent=100.0)
    wall = time.monotonic() - start
    assert rc == 0
    assert wall < 2.0


def test_memory_limit_kills_hungry_child(memory_mode):
    hog = "x = bytearray(256 * 1024 * 1024)\nprint(len(x))\n"
    if memory_mode(64 * 1024**2) == "unsupported":
        # macOS: the run fails before launch with the clear
        # unsupported error. The workload never runs.
        with pytest.raises(GovernorError) as excinfo:
            run_governed([sys.executable, "-c", hog], mem_bytes=64 * 1024**2)
        assert "macOS" in str(excinfo.value)
        assert "not supported" in str(excinfo.value)
        return
    rc = run_governed([sys.executable, "-c", hog], mem_bytes=64 * 1024**2)
    assert rc != 0


def test_memory_limit_allows_small_child(memory_mode):
    ok = "x = bytearray(8 * 1024 * 1024)\nprint(len(x))\n"
    if memory_mode(512 * 1024**2) == "unsupported":
        with pytest.raises(GovernorError) as excinfo:
            run_governed([sys.executable, "-c", ok], mem_bytes=512 * 1024**2)
        assert "macOS" in str(excinfo.value)
        assert "not supported" in str(excinfo.value)
        return
    rc = run_governed([sys.executable, "-c", ok], mem_bytes=512 * 1024**2)
    assert rc == 0


def test_watch_pid_returns_after_process_exits():
    proc = subprocess.Popen([SLEEP, "0.3"], start_new_session=True)
    try:
        assert watch_pid(proc.pid, cpu_percent=50.0) == 0
    finally:
        proc.wait()
    assert proc.returncode == 0


def test_watch_pid_rejects_missing_process():
    with pytest.raises(ValueError):
        watch_pid(2**22 + 12345)


def test_watch_pid_rejects_current_process_group():
    with pytest.raises(ValueError, match="current process group"):
        watch_pid(os.getpid(), cpu_percent=50.0)


def test_sample_group_cpu_seconds_returns_a_value():
    # Linux reads /proc. macOS has no /proc, so the sampler there reads
    # ps output. Both paths must return a real value, never None, for a
    # live process group.
    proc = subprocess.Popen([SLEEP, "5"], start_new_session=True)
    try:
        before = sample_group_cpu_seconds(proc.pid)
        assert before is not None
        assert before >= 0.0
    finally:
        proc.terminate()
        proc.wait()
