from __future__ import annotations

import os
import signal
import sys
import subprocess
import threading
import time
from typing import Callable, List, Optional, Sequence

from .cpu import cpu_count, govern, sample_group_cpu_seconds
from .memory import memory_limit_preexec


def _killpg(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        pass
    except PermissionError as exc:
        print(f"sysgov: warning: cannot signal process group {pgid}: {exc}", file=sys.stderr)


def _pid_alive(pid: int) -> bool:
    if os.path.isdir("/proc"):
        try:
            with open(f"/proc/{pid}/stat", "rb") as fh:
                data = fh.read()
            state = data[data.rindex(b")") + 2 :].split()[0]
            return state not in (b"Z", b"X", b"x")
        except (OSError, IndexError):
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _govern_group(
    pgid: int,
    target_percent: float,
    period: float,
    tick: float,
    is_alive: Callable[[], bool],
    stop_evt: threading.Event,
) -> None:
    warned = False

    def sample() -> float:
        nonlocal warned
        value = sample_group_cpu_seconds(pgid)
        if value is None:
            if not warned:
                print(
                    f"sysgov: warning: CPU sampling unavailable for process group {pgid}; throttling is disabled",
                    file=sys.stderr,
                )
                warned = True
            stop_evt.set()
            return 0.0
        return value

    govern(
        target_percent,
        ncpu=cpu_count(),
        period=period,
        tick=tick,
        is_alive=lambda: is_alive() and not stop_evt.is_set(),
        stop=lambda: _killpg(pgid, signal.SIGSTOP),
        resume=lambda: _killpg(pgid, signal.SIGCONT),
        sample=sample,
        sleep=time.sleep,
        clock=time.monotonic,
    )


def run_governed(
    command: Sequence[str],
    *,
    cpu_percent: Optional[float] = None,
    mem_bytes: Optional[int] = None,
    period: float = 0.2,
    tick: float = 0.05,
) -> int:
    """Run ``command`` in its own process group under CPU/memory governance.

    Returns the command's exit code.
    """
    if not command:
        raise ValueError("command must not be empty")
    preexec = memory_limit_preexec(mem_bytes) if mem_bytes is not None else None
    proc = subprocess.Popen(command, preexec_fn=preexec, start_new_session=True)
    pgid = proc.pid

    stop_evt = threading.Event()
    gov_thread: Optional[threading.Thread] = None
    if cpu_percent is not None and cpu_percent < 100.0:
        gov_thread = threading.Thread(
            target=_govern_group,
            args=(pgid, cpu_percent, period, tick, lambda: proc.poll() is None, stop_evt),
            daemon=True,
        )
        gov_thread.start()

    def forward(signum: int, _frame: object) -> None:
        _killpg(pgid, signum)

    previous = {}
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        try:
            previous[sig] = signal.signal(sig, forward)
        except (ValueError, OSError):
            pass
    try:
        rc = proc.wait()
    finally:
        stop_evt.set()
        if gov_thread is not None:
            gov_thread.join(timeout=2.0)
        for sig, handler in previous.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass
    # Popen returns -signum when the child was killed by a signal; map to
    # the shell convention 128 + signum so scripts see 143 for SIGTERM etc.
    return rc if rc >= 0 else 128 + (-rc)


def watch_pid(
    pid: int,
    *,
    cpu_percent: float = 100.0,
    period: float = 0.2,
    tick: float = 0.05,
) -> int:
    """Throttle an already-running process (and its group) until it exits.

    Memory limits cannot be applied retroactively; use ``run`` for that.
    """
    try:
        pgid = os.getpgid(pid)
    except ProcessLookupError:
        raise ValueError(f"no such process: {pid}") from None
    if pgid == os.getpgrp():
        raise ValueError("refusing to throttle the current process group")

    def is_alive() -> bool:
        return _pid_alive(pid)

    if cpu_percent < 100.0:
        stop_evt = threading.Event()
        gov_thread = threading.Thread(
            target=_govern_group,
            args=(pgid, cpu_percent, period, tick, is_alive, stop_evt),
            daemon=True,
        )
        gov_thread.start()
        try:
            while is_alive():
                time.sleep(0.1)
        finally:
            stop_evt.set()
            gov_thread.join(timeout=2.0)
    else:
        while is_alive():
            time.sleep(0.1)
    return 0
