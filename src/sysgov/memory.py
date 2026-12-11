from __future__ import annotations

import math
import os
import subprocess
import sys
from typing import Callable, List, Optional, Sequence, Tuple

try:  # POSIX only. Guard the import so other platforms get a clear error.
    import resource
except ImportError:  # pragma: no cover - exercised on non-POSIX platforms
    resource = None  # type: ignore[assignment]

from .platform import UnsupportedPlatformError, memory_capability, unsupported_message


class MemoryLimitApplyError(RuntimeError):
    """Raised when a memory cap cannot be applied.

    The message always carries the real child-side error: the exception
    type and its text. It never hides the fault behind the opaque
    subprocess message "Exception occurred in preexec_fn".
    """


def _validate_limit(limit_bytes: int) -> None:
    if isinstance(limit_bytes, float) and not math.isfinite(limit_bytes):
        raise ValueError("limit_bytes must be finite")
    if limit_bytes <= 0:
        raise ValueError("limit_bytes must be positive")


def _constant(name: str, required: bool, module: object = None) -> Optional[int]:
    """Resolve one rlimit constant by name through ``getattr``.

    Returns None when the platform lacks the constant and the constant
    is not required. Raises UnsupportedPlatformError when a required
    constant is missing. No constant is ever referenced as a bare
    attribute, so a platform that lacks it cannot raise AttributeError
    inside a child-side apply step.
    """
    mod = resource if module is None else module
    if mod is None:
        raise UnsupportedPlatformError(unsupported_message())
    value = getattr(mod, name, None)
    if value is None:
        if required:
            raise UnsupportedPlatformError(
                f"this platform has no {name}; " + unsupported_message()
            )
        return None
    return int(value)


def memory_limit_specs(
    platform: Optional[str] = None,
) -> List[Tuple[str, int, bool]]:
    """The rlimits the memory cap applies, as ``(name, constant, required)``.

    Linux: RLIMIT_AS (virtual address space), required.
    macOS: RLIMIT_DATA (data segment), required. RLIMIT_AS is not
    usable there: a normal framework process maps far more virtual
    space than a useful cap, so the set fails or the child cannot
    start. RLIMIT_RSS is added as not required: Darwin accepts it on
    some versions only, so it is applied where the system takes it.
    Every constant is resolved with ``getattr`` and skipped cleanly
    when the platform lacks it.
    """
    plat = sys.platform if platform is None else platform
    if resource is None:
        raise UnsupportedPlatformError(unsupported_message(plat))
    if plat == "darwin":
        specs: List[Tuple[str, int, bool]] = []
        data = _constant("RLIMIT_DATA", True)
        assert data is not None  # required: _constant raises when missing
        specs.append(("RLIMIT_DATA", data, True))
        rss = _constant("RLIMIT_RSS", False)
        if rss is not None:
            specs.append(("RLIMIT_RSS", rss, False))
        return specs
    aspace = _constant("RLIMIT_AS", True)
    assert aspace is not None  # required: _constant raises when missing
    return [("RLIMIT_AS", aspace, True)]


def memory_limit_resources(platform: Optional[str] = None) -> List[Tuple[int, bool]]:
    """The rlimits the memory cap applies, as ``(constant, required)``."""
    return [(constant, required) for _name, constant, required in memory_limit_specs(platform)]


def plan_rlimit_values(
    limit_bytes: int,
    current_soft: int,
    current_hard: int,
    *,
    lower_hard: bool,
) -> Tuple[int, int]:
    """Plan the ``(soft, hard)`` pair for one rlimit set. Pure.

    The soft limit is the value the kernel enforces, so the soft limit
    is always the requested cap. The hard limit differs by platform:

    - ``lower_hard=True`` (Linux): set the hard limit to the cap too.
      Linux accepts this for RLIMIT_AS.
    - ``lower_hard=False`` (Darwin): keep the current hard limit.
      Darwin refuses to lower the hard limit of RLIMIT_DATA below the
      address space the process already holds and answers EINVAL,
      which Python raises as ValueError. That refusal is what killed
      every macOS apply in the child. Keeping the hard limit still
      enforces the cap, because enforcement reads the soft limit.
      When the current hard limit is finite and below the cap, the
      hard limit must rise to the cap, or the soft limit could not
      be set at all.
    """
    infinity = resource.RLIM_INFINITY if resource is not None else -1
    soft = limit_bytes
    if lower_hard:
        hard = limit_bytes
    elif current_hard == infinity or current_hard >= limit_bytes:
        hard = current_hard
    else:
        hard = limit_bytes
    if hard != infinity and soft > hard:
        soft = hard
    return soft, hard


def apply_memory_limit(limit_bytes: int, platform: Optional[str] = None) -> None:
    """Apply the memory cap to the calling process. Normal code.

    This runs in the exec-wrapper process, not in a ``preexec_fn``.
    Raises MemoryLimitApplyError with the real exception type and
    message when a required limit cannot be applied.
    """
    _validate_limit(limit_bytes)
    plat = sys.platform if platform is None else platform
    lower_hard = plat != "darwin"
    for name, constant, required in memory_limit_specs(plat):
        try:
            current_soft, current_hard = resource.getrlimit(constant)
            soft, hard = plan_rlimit_values(
                limit_bytes, current_soft, current_hard, lower_hard=lower_hard
            )
            resource.setrlimit(constant, (soft, hard))
        except (OSError, ValueError) as exc:
            if required:
                raise MemoryLimitApplyError(
                    f"{name}: {type(exc).__name__}: {exc}"
                ) from exc
            # Not-required limits (RLIMIT_RSS on Darwin) are applied
            # only where the system accepts them.


def memory_limit_preexec(limit_bytes: int) -> Callable[[], None]:
    """Return a preexec function that caps the child's memory.

    Kept for API compatibility. New launches use the exec wrapper
    (see :func:`spawn_with_memory_limit`), because a ``preexec_fn``
    hides the real child-side error. The cap kind depends on the
    platform: virtual address space on Linux, data segment on macOS.
    Each descendant gets the same cap, because the limit is inherited
    at fork. It is not a cap on physical RAM. It is not one combined
    budget shared by all children.
    """
    _validate_limit(limit_bytes)
    # Resolve the specs now, in the parent, so a platform fault is
    # raised here and not inside the forked child.
    memory_limit_specs()

    def _apply() -> None:
        apply_memory_limit(limit_bytes)

    return _apply


# --- exec-wrapper spawn ---------------------------------------------------
#
# The wrapper is a small intermediate Python process. It applies the
# rlimits in normal code, reports any failure back over a pipe with
# the exact error, then execs the target. The target keeps the
# wrapper's PID, its process group, and its exit status.

_WRAPPER_EXIT_APPLY_FAILED = 70
_WRAPPER_EXIT_EXEC_FAILED = 127


def format_wrapper_error(kind: str, exc: BaseException) -> bytes:
    """Encode one wrapper error report. Pure.

    Format: ``kind<TAB>errno<TAB>TypeName: message``. ``kind`` is
    ``limit`` for an apply failure and ``exec`` for an exec failure.
    """
    err_no = exc.errno if isinstance(exc, OSError) and exc.errno else 0
    text = f"{kind}\t{err_no}\t{type(exc).__name__}: {exc}"
    return text.encode("utf-8", "replace")


def wrapper_exec_exception(err_no: int, text: str) -> OSError:
    """Rebuild the OSError a wrapper exec failure stands for. Pure.

    ``text`` is ``TypeName: [Errno N] message``. The type prefix and
    the errno prefix are stripped, so the rebuilt error reads once,
    like the error a plain Popen launch raises.
    """
    message = text
    if ": " in message:
        message = message.split(": ", 1)[1]
    if err_no:
        prefix = f"[Errno {err_no}] "
        if message.startswith(prefix):
            message = message[len(prefix):]
        return OSError(err_no, message)
    return OSError(message)


def parse_wrapper_error(data: bytes) -> Tuple[str, int, str]:
    """Decode one wrapper error report. Pure.

    Returns ``(kind, errno, text)``. Bad data decodes to kind
    ``unknown`` with the raw text, so the fault still surfaces.
    """
    text = data.decode("utf-8", "replace").strip()
    parts = text.split("\t", 2)
    if len(parts) == 3 and parts[0] in ("limit", "exec"):
        try:
            return parts[0], int(parts[1]), parts[2]
        except ValueError:
            pass
    return "unknown", 0, text


def spawn_with_memory_limit(
    command: Sequence[str],
    limit_bytes: int,
    **popen_kwargs: object,
) -> "subprocess.Popen[bytes]":
    """Spawn ``command`` under the memory cap through the exec wrapper.

    The wrapper reports an apply failure before it execs. This
    function reads that report: an apply failure raises
    MemoryLimitApplyError with the real error text, and an exec
    failure raises the matching OSError (FileNotFoundError for a
    missing program), so callers keep the same error contract as a
    plain Popen launch. On success the returned Popen is the target
    process itself: the wrapper exec'd into it.
    """
    _validate_limit(limit_bytes)
    if not command:
        raise ValueError("command must not be empty")
    # Resolve the specs in the parent first. A platform that lacks a
    # required constant fails here, in the open, not in the child.
    memory_limit_specs()
    err_r, err_w = os.pipe()
    argv = [
        sys.executable,
        "-m",
        "sysgov._execwrap",
        str(limit_bytes),
        str(err_w),
        "--",
        *[str(part) for part in command],
    ]
    try:
        proc: "subprocess.Popen[bytes]" = subprocess.Popen(
            argv,
            pass_fds=(err_w,),
            **popen_kwargs,  # type: ignore[arg-type]
        )
    except BaseException:
        os.close(err_r)
        os.close(err_w)
        raise
    os.close(err_w)
    chunks: List[bytes] = []
    try:
        while True:
            chunk = os.read(err_r, 4096)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        os.close(err_r)
    if chunks:
        # The wrapper reports a failure, then exits. The target never
        # ran. Surface the real error; never run unlimited instead.
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        kind, err_no, text = parse_wrapper_error(b"".join(chunks))
        if kind == "exec":
            raise wrapper_exec_exception(err_no, text)
        cap = memory_capability()
        raise MemoryLimitApplyError(
            f"memory limit of {limit_bytes} bytes could not be applied "
            f"on this platform ({cap['resource']}): {text}"
        )
    return proc


def check_memory_limit(limit_bytes: int) -> Optional[str]:
    """Probe whether the memory cap can be applied on this platform.

    Runs a trivial child under the same cap, through the same exec
    wrapper as a real launch. Returns None when the cap applies.
    Returns a clear error text when it does not. The text carries the
    real child-side error. The caller can then fail before the real
    workload starts. The workload never runs unlimited in silence.
    """
    _validate_limit(limit_bytes)
    try:
        memory_limit_specs()
    except (UnsupportedPlatformError, ValueError) as exc:
        return str(exc)
    try:
        proc = spawn_with_memory_limit(
            [sys.executable, "-c", "pass"],
            limit_bytes,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except MemoryLimitApplyError as exc:
        return str(exc)
    except OSError as exc:
        cap = memory_capability()
        return (
            f"memory limit of {limit_bytes} bytes could not be applied "
            f"on this platform ({cap['resource']}): {type(exc).__name__}: {exc}"
        )
    try:
        returncode = proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        cap = memory_capability()
        return (
            f"memory limit of {limit_bytes} bytes could not be applied "
            f"on this platform ({cap['resource']}): a probe process "
            "under the cap did not exit in time"
        )
    if returncode != 0:
        cap = memory_capability()
        return (
            f"memory limit of {limit_bytes} bytes could not be applied "
            f"on this platform ({cap['resource']}): a probe process "
            f"under the cap exited with status {returncode}"
        )
    return None


def total_memory_bytes() -> Optional[int]:
    """Total physical memory in bytes, or None when it cannot be determined."""
    try:
        if os.path.isdir("/proc"):
            with open("/proc/meminfo", "r", encoding="ascii") as fh:
                for line in fh:
                    if line.startswith("MemTotal:"):
                        return int(line.split()[1]) * 1024
        if sys.platform == "darwin":
            out = subprocess.run(
                ["sysctl", "-n", "hw.memsize"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            return int(out)
    except (OSError, subprocess.CalledProcessError, ValueError):
        pass
    return None
