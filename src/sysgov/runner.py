from __future__ import annotations

import math
import os
import signal
import subprocess
import sys
import threading
import time
from typing import Callable, List, Optional, Sequence, Tuple

from .cpu import cpu_count, govern, sample_group_cpu_seconds
from .memory import check_memory_limit, memory_limit_preexec
from .platform import ensure_supported


class GovernorError(RuntimeError):
    """Raised when governance cannot be applied or stops working.

    sysgov never keeps a workload running after its control has failed.
    The caller must report the failure. The workload is stopped first.
    """


def _killpg(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        pass
    except PermissionError as exc:
        print(f"sysgov: warning: cannot signal process group {pgid}: {exc}", file=sys.stderr)


def _resume_group(pgid: int) -> None:
    """Best-effort SIGCONT. A released group must never stay suspended."""
    _killpg(pgid, signal.SIGCONT)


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


def process_start_token(pid: int) -> Optional[str]:
    """A start-time token for one PID, or None when the OS gives none.

    Linux reads the start time from ``/proc/<pid>/stat`` field 22.
    macOS reads the start time from ``ps``. The token changes when a PID
    is reused by a new process, so callers can detect PID reuse.
    """
    if os.path.isdir("/proc"):
        try:
            with open(f"/proc/{pid}/stat", "rb") as fh:
                data = fh.read()
            fields = data[data.rindex(b")") + 2 :].split()
            # fields start at stat field 3. Start time is field 22 -> index 19.
            return fields[19].decode("ascii", "replace")
        except (OSError, IndexError):
            return None
    try:
        out = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart="],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        return out or None
    except (OSError, subprocess.CalledProcessError):
        return None


def process_identity(pid: int) -> Tuple[int, Optional[str]]:
    """Return ``(pgid, start_token)`` for a live process.

    Raises ValueError when the process does not exist.
    """
    try:
        pgid = os.getpgid(pid)
    except ProcessLookupError:
        raise ValueError(f"no such process: {pid}") from None
    except PermissionError as exc:
        raise ValueError(f"cannot inspect process {pid}: {exc}") from None
    return pgid, process_start_token(pid)


def _identity_alive(pid: int, pgid: int, token: Optional[str]) -> bool:
    if not _pid_alive(pid):
        return False
    try:
        if os.getpgid(pid) != pgid:
            return False
    except (ProcessLookupError, PermissionError):
        return False
    if token is not None and process_start_token(pid) != token:
        return False
    return True


def validate_limits(
    cpu_percent: Optional[float] = None,
    mem_bytes: Optional[int] = None,
    period: float = 0.2,
    tick: float = 0.05,
) -> None:
    """Reject invalid or non-finite limits before any launch or signal."""
    if cpu_percent is not None:
        if not isinstance(cpu_percent, (int, float)) or not math.isfinite(cpu_percent):
            raise ValueError("cpu_percent must be finite")
        if not 0.0 < cpu_percent <= 100.0:
            raise ValueError("cpu_percent must be in (0, 100]")
    if mem_bytes is not None:
        if isinstance(mem_bytes, float) and not math.isfinite(mem_bytes):
            raise ValueError("mem_bytes must be finite")
        if mem_bytes <= 0:
            raise ValueError("mem_bytes must be positive")
    for name, value in (("period", period), ("tick", tick)):
        if not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            raise ValueError(f"{name} must be finite and positive")
    if tick > period:
        raise ValueError("tick must not exceed period")


def _govern_group(
    pgid: int,
    target_percent: float,
    period: float,
    tick: float,
    is_alive: Callable[[], bool],
    stop_evt: threading.Event,
    errors: List[BaseException],
) -> None:
    """Governor thread body. A sampling failure is a hard failure.

    The error is stored in ``errors``. The owner thread then stops the
    workload and reports the failure. It never runs on unlimited.
    """

    def sample() -> float:
        value = sample_group_cpu_seconds(pgid)
        if value is None:
            raise GovernorError(
                f"CPU sampling failed for process group {pgid}; "
                "throttling stopped, so the workload was stopped too"
            )
        return value

    try:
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
    except BaseException as exc:  # stored for the owner thread
        errors.append(exc)
    finally:
        _resume_group(pgid)


def _stop_workload(proc: "subprocess.Popen[bytes]", pgid: int) -> None:
    """Resume, then terminate a launched workload. Resume comes first.

    A stopped group does not act on SIGTERM until it is resumed.
    """
    _resume_group(pgid)
    _killpg(pgid, signal.SIGTERM)
    try:
        proc.wait(timeout=3.0)
        return
    except subprocess.TimeoutExpired:
        pass
    _resume_group(pgid)
    _killpg(pgid, signal.SIGKILL)
    try:
        proc.wait(timeout=3.0)
    except subprocess.TimeoutExpired:
        pass


def run_governed(
    command: Sequence[str],
    *,
    cpu_percent: Optional[float] = None,
    mem_bytes: Optional[int] = None,
    period: float = 0.2,
    tick: float = 0.05,
    child_stdout: object = None,
    child_stderr: object = None,
) -> int:
    """Run ``command`` in its own process group under CPU/memory governance.

    ``command`` is an argv sequence. It is passed to the OS as-is. No shell
    splits or joins it. Returns the command's exit code. A signal-killed
    command maps to the shell convention ``128 + signum``.

    Raises GovernorError when a requested control cannot be applied or
    stops working. In that case the workload is stopped, not left running.
    """
    ensure_supported()
    if not command:
        raise ValueError("command must not be empty")
    validate_limits(cpu_percent, mem_bytes, period, tick)
    if mem_bytes is not None:
        # A limit that the platform rejects must fail here, with a
        # clear error, before the workload starts. A failure inside
        # preexec_fn alone would surface only as a vague subprocess
        # message, and the workload must never run unlimited instead.
        problem = check_memory_limit(mem_bytes)
        if problem is not None:
            raise GovernorError(problem)
    preexec = memory_limit_preexec(mem_bytes) if mem_bytes is not None else None
    proc = subprocess.Popen(
        list(command),
        preexec_fn=preexec,
        start_new_session=True,
        stdout=child_stdout,  # type: ignore[arg-type]
        stderr=child_stderr,  # type: ignore[arg-type]
    )
    pgid = proc.pid

    stop_evt = threading.Event()
    gov_errors: List[BaseException] = []
    gov_thread: Optional[threading.Thread] = None
    if cpu_percent is not None and cpu_percent < 100.0:
        gov_thread = threading.Thread(
            target=_govern_group,
            args=(pgid, cpu_percent, period, tick, lambda: proc.poll() is None, stop_evt, gov_errors),
            daemon=True,
        )
        gov_thread.start()

    def forward(signum: int, _frame: object) -> None:
        _killpg(pgid, signum)
        _resume_group(pgid)

    previous = {}
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        try:
            previous[sig] = signal.signal(sig, forward)
        except (ValueError, OSError):
            pass
    try:
        while True:
            try:
                rc = proc.wait(timeout=0.05)
                break
            except subprocess.TimeoutExpired:
                if gov_errors:
                    _stop_workload(proc, pgid)
                    raise GovernorError(str(gov_errors[0])) from gov_errors[0]
    except KeyboardInterrupt:
        _stop_workload(proc, pgid)
        raise
    finally:
        stop_evt.set()
        if gov_thread is not None:
            gov_thread.join(timeout=2.0)
        _resume_group(pgid)
        for sig, handler in previous.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass
    if gov_errors:
        raise GovernorError(str(gov_errors[0])) from gov_errors[0]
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
    The process identity is checked before any signal is sent, and again
    while watching. If the PID is reused, watching stops and the group is
    resumed. The caller's own process group is never governed.
    """
    ensure_supported()
    if not isinstance(pid, int) or pid <= 0:
        raise ValueError("pid must be a positive integer")
    validate_limits(cpu_percent, None, period, tick)
    pgid, token = process_identity(pid)
    if pgid == os.getpgrp():
        raise ValueError("refusing to throttle the current process group")
    if pid == os.getpid():
        raise ValueError("refusing to throttle the current process")

    identity_lost = threading.Event()

    def is_alive() -> bool:
        alive = _identity_alive(pid, pgid, token)
        if not alive and _pid_alive(pid):
            identity_lost.set()
        return alive

    try:
        if cpu_percent < 100.0:
            stop_evt = threading.Event()
            gov_errors: List[BaseException] = []
            gov_thread = threading.Thread(
                target=_govern_group,
                args=(pgid, cpu_percent, period, tick, is_alive, stop_evt, gov_errors),
                daemon=True,
            )
            gov_thread.start()
            try:
                while is_alive() and not gov_errors:
                    time.sleep(0.05)
            finally:
                stop_evt.set()
                gov_thread.join(timeout=2.0)
                _resume_group(pgid)
            if gov_errors:
                raise GovernorError(str(gov_errors[0])) from gov_errors[0]
        else:
            while is_alive():
                time.sleep(0.05)
    except KeyboardInterrupt:
        _resume_group(pgid)
        raise
    finally:
        _resume_group(pgid)
    if identity_lost.is_set():
        raise GovernorError(
            f"process {pid} identity changed while watching; "
            "watching stopped and the original group was resumed"
        )
    return 0
