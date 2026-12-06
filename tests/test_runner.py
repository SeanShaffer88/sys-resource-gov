import os
import subprocess
import sys
import time

import pytest

from sysgov.cpu import cpu_count, sample_group_cpu_seconds
from sysgov.runner import run_governed, watch_pid


def test_run_governed_exit_code_zero():
    assert run_governed(["/bin/true"]) == 0


def test_run_governed_exit_code_propagates():
    assert run_governed(["/bin/false"]) == 1
    assert run_governed(["/bin/sh", "-c", "exit 42"]) == 42


def test_run_governed_rejects_empty_command():
    with pytest.raises(ValueError):
        run_governed([])


def test_run_governed_signal_killed_child_maps_to_128_plus_signum():
    assert run_governed(["/bin/sh", "-c", "kill -TERM $$"]) == 143
    assert run_governed(["/bin/sh", "-c", "kill -KILL $$"]) == 137


def test_cpu_limit_slows_busy_loop():
    # fixed amount of CPU-bound work, not wall-clock-bound
    burner = "x = 0\nfor i in range(4 * 10**6):\n    x += i\n"
    if 0.10 * cpu_count() >= 1.0:
        pytest.skip("machine has too few cores for a meaningful throttle test")
    start = time.monotonic()
    assert run_governed([sys.executable, "-c", burner]) == 0
    unthrottled = time.monotonic() - start
    start = time.monotonic()
    rc = run_governed([sys.executable, "-c", burner], cpu_percent=10.0, period=0.2, tick=0.05)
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


def test_memory_limit_kills_hungry_child():
    hog = "x = bytearray(256 * 1024 * 1024)\nprint(len(x))\n"
    rc = run_governed([sys.executable, "-c", hog], mem_bytes=64 * 1024**2)
    assert rc != 0


def test_memory_limit_allows_small_child():
    ok = "x = bytearray(8 * 1024 * 1024)\nprint(len(x))\n"
    rc = run_governed([sys.executable, "-c", ok], mem_bytes=512 * 1024**2)
    assert rc == 0


def test_watch_pid_returns_after_process_exits():
    proc = subprocess.Popen(["/bin/sleep", "0.3"], start_new_session=True)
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


def test_sample_group_cpu_seconds_reads_procfs():
    proc = subprocess.Popen(["/bin/sleep", "5"], start_new_session=True)
    try:
        before = sample_group_cpu_seconds(proc.pid)
        assert before is not None
        assert before >= 0.0
    finally:
        proc.terminate()
        proc.wait()
