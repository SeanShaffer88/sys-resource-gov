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
from .memory import MemoryLimitApplyError, check_memory_limit, spawn_with_memory_limit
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
    # No /proc (macOS): a zombie still answers kill(pid, 0), so the
    # signal probe alone would call a dead process alive forever and
    # the watch would never end. Ask ps for the process state and
    # treat zombie/dead states as dead.
    try:
        out = subprocess.run(
            ["ps", "-p", str(pid), "-o", "stat="],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except subprocess.CalledProcessError:
        return False  # ps names no such process
    except OSError:
        out = ""  # ps itself is unavailable; fall back to the signal probe
    if out:
        return not out.startswith(("Z", "X"))
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def normalize_start_token(text: Optional[str]) -> Optional[str]:
    """Normalize one raw start-time token. Pure.

    The Darwin token is the ``ps lstart`` string itself, compared by
    equality as an opaque string. It is never parsed into a number:
    a parsed value can collapse to 0 and then every recheck looks
    like a different process. Whitespace runs are collapsed to one
    space, because ``ps`` pads fields (a day of the month takes two
    columns) and the padding must not change the token. Empty text
    gives None, which means "no token", never a fake token.
    """
    if text is None:
        return None
    collapsed = " ".join(text.split())
    return collapsed or None


def process_start_token(pid: int) -> Optional[str]:
    """A start-time token for one PID, or None when the OS gives none.

    Linux reads the start time from ``/proc/<pid>/stat`` field 22.
    macOS reads the start time from ``ps`` and keeps it as a stable
    opaque string (see :func:`normalize_start_token`). The token
    changes when a PID is reused by a new process, so callers can
    detect PID reuse. A read failure gives None: the caller must
    treat that as "cannot verify", never as a token value.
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
        ).stdout
        return normalize_start_token(out)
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


def _identity_status(pid: int, pgid: int, token: Optional[str]) -> str:
    """Identity state for one watched PID. One of four values:

    - ``alive``: the process lives, sits in the recorded group, and
      its start token matches (or no token was ever available, so the
      group check is all that can be made).
    - ``gone``: the process has exited. This is the normal end.
    - ``changed``: the process lives but its group or start token
      differs. The PID was reused, or the process moved group.
    - ``unverifiable``: the process lives in the recorded group, but
      the start token cannot be read now. That is an honest "cannot
      verify", not a change and not a match. It is never folded into
      a fake token value.
    """
    if not _pid_alive(pid):
        return "gone"
    try:
        if os.getpgid(pid) != pgid:
            return "changed"
    except ProcessLookupError:
        return "gone"
    except PermissionError:
        return "unverifiable"
    if token is None:
        return "alive"
    current = process_start_token(pid)
    if current is None:
        # The token read can fail because the process just exited.
        # That is an exit, not a verification failure.
        return "unverifiable" if _pid_alive(pid) else "gone"
    return "alive" if current == token else "changed"


def _identity_alive(pid: int, pgid: int, token: Optional[str]) -> bool:
    return _identity_status(pid, pgid, token) == "alive"


def _signal_group_guarded(pid: int, pgid: int, sig: int) -> None:
    """Signal the watched group only while the target leads it.

    Watch mode must never signal a group the target does not lead:
    that group can hold other people's processes. While the target
    lives in the group, the group is signalled as usual. When the
    target is gone, only SIGCONT is still attempted, and only when
    the group itself still exists and answers a probe: a leftover
    member must not stay suspended, but a foreign or vanished group
    is left alone. The guarded path keeps signal faults out of the
    identity check: a group that cannot be signalled no longer
    prints EPERM warnings into the watch loop.
    """
    try:
        current_pgid = os.getpgid(pid)
    except ProcessLookupError:
        current_pgid = None
    except PermissionError:
        return  # cannot inspect the target; do not signal blind
    if current_pgid is not None:
        if current_pgid != pgid:
            return  # the target no longer leads the recorded group
        _killpg(pgid, sig)
        return
    if sig != signal.SIGCONT:
        return  # never stop a leaderless group
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):
        return  # group is gone, or it is not ours to signal
    _resume_group(pgid)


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
    *,
    stop_fn: Optional[Callable[[], None]] = None,
    resume_fn: Optional[Callable[[], None]] = None,
) -> None:
    """Governor thread body. A sampling failure is a hard failure.

    The error is stored in ``errors``. The owner thread then stops the
    workload and reports the failure. It never runs on unlimited.
    ``stop_fn``/``resume_fn`` override the signal path; watch mode
    passes group-guarded versions so it never signals a group its
    target does not lead.
    """
    if stop_fn is None:
        stop_fn = lambda: _killpg(pgid, signal.SIGSTOP)  # noqa: E731
    if resume_fn is None:
        resume_fn = lambda: _resume_group(pgid)  # noqa: E731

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
            stop=stop_fn,
            resume=resume_fn,
            sample=sample,
            sleep=time.sleep,
            clock=time.monotonic,
        )
    except BaseException as exc:  # stored for the owner thread
        errors.append(exc)
    finally:
        resume_fn()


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
    applied_out: Optional[dict] = None,
) -> int:
    """Run ``command`` in its own process group under CPU/memory governance.

    ``command`` is an argv sequence. It is passed to the OS as-is. No shell
    splits or joins it. Returns the command's exit code. A signal-killed
    command maps to the shell convention ``128 + signum``.

    When ``applied_out`` is a dict and a memory cap applies, the
    applied record (resource, requested bytes, effective bytes) is
    stored in it. The effective bytes can differ from the request
    when the platform clamped the cap. Callers use the record to
    report the cap that really applied.

    Raises GovernorError when a requested control cannot be applied or
    stops working. In that case the workload is stopped, not left running.
    """
    ensure_supported()
    if not command:
        raise ValueError("command must not be empty")
    validate_limits(cpu_percent, mem_bytes, period, tick)
    if mem_bytes is not None:
        # A limit that the platform rejects must fail here, with a
        # clear error, before the workload starts. The probe and the
        # launch both go through the exec wrapper, so the error text
        # carries the real child-side fault. A failure inside
        # preexec_fn alone would surface only as a vague subprocess
        # message, and the workload must never run unlimited instead.
        problem = check_memory_limit(mem_bytes)
        if problem is not None:
            raise GovernorError(problem)
        try:
            proc = spawn_with_memory_limit(
                list(command),
                mem_bytes,
                start_new_session=True,
                stdout=child_stdout,
                stderr=child_stderr,
            )
        except MemoryLimitApplyError as exc:
            raise GovernorError(str(exc)) from exc
        if applied_out is not None:
            record = getattr(proc, "memory_applied", None)
            if record is not None:
                applied_out.update(record)
    else:
        proc = subprocess.Popen(
            list(command),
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
    identity_unverifiable = threading.Event()

    def is_alive() -> bool:
        status = _identity_status(pid, pgid, token)
        if status == "changed":
            identity_lost.set()
        elif status == "unverifiable":
            identity_unverifiable.set()
        return status == "alive"

    def resume_watch_group() -> None:
        _signal_group_guarded(pid, pgid, signal.SIGCONT)

    try:
        if cpu_percent < 100.0:
            stop_evt = threading.Event()
            gov_errors: List[BaseException] = []
            gov_thread = threading.Thread(
                target=_govern_group,
                args=(pgid, cpu_percent, period, tick, is_alive, stop_evt, gov_errors),
                kwargs={
                    "stop_fn": lambda: _signal_group_guarded(pid, pgid, signal.SIGSTOP),
                    "resume_fn": resume_watch_group,
                },
                daemon=True,
            )
            gov_thread.start()
            try:
                while is_alive() and not gov_errors:
                    time.sleep(0.05)
            finally:
                stop_evt.set()
                gov_thread.join(timeout=2.0)
                resume_watch_group()
            if gov_errors:
                raise GovernorError(str(gov_errors[0])) from gov_errors[0]
        else:
            while is_alive():
                time.sleep(0.05)
    except KeyboardInterrupt:
        resume_watch_group()
        raise
    finally:
        resume_watch_group()
    if identity_lost.is_set():
        raise GovernorError(
            f"process {pid} identity changed while watching; "
            "watching stopped and the original group was resumed"
        )
    if identity_unverifiable.is_set():
        raise GovernorError(
            f"process {pid} identity could not be verified while watching; "
            "the start-time token could not be read, so watching stopped "
            "and the original group was resumed"
        )
    return 0
