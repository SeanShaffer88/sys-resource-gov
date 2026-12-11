from __future__ import annotations

import ctypes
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


#: The Darwin candidate resources, in the order the apply step tries
#: them (round 6). DATA goes first: it is the real data-segment cap.
#: RSS and AS follow. No single candidate is required on Darwin; the
#: candidate set is. The first candidate the kernel accepts, and that
#: a probe process can run and be held under, is the cap.
DARWIN_MEMORY_CANDIDATES = ("RLIMIT_DATA", "RLIMIT_RSS", "RLIMIT_AS")


def memory_limit_specs(
    platform: Optional[str] = None,
) -> List[Tuple[str, int, bool]]:
    """The rlimits the memory cap applies, as ``(name, constant, required)``.

    Linux: RLIMIT_AS (virtual address space), required.
    macOS: an ordered candidate list — RLIMIT_DATA, then RLIMIT_RSS,
    then RLIMIT_AS — with no single candidate required. Round 6: the
    macOS kernel answers EINVAL to finite RLIMIT_DATA values, so the
    apply step tries each candidate in order and the first one the
    system accepts wins. When every candidate fails, the cap is
    unsupported on macOS and the run fails before launch (see
    :func:`memory_unsupported_message`). Every constant is resolved
    with ``getattr`` and skipped cleanly when the platform lacks it.
    """
    plat = sys.platform if platform is None else platform
    if resource is None:
        raise UnsupportedPlatformError(unsupported_message(plat))
    if plat == "darwin":
        specs: List[Tuple[str, int, bool]] = []
        for name in DARWIN_MEMORY_CANDIDATES:
            value = _constant(name, False)
            if value is not None:
                specs.append((name, value, False))
        if not specs:
            raise UnsupportedPlatformError(
                "this platform has no memory-cap rlimit; "
                + unsupported_message(plat)
            )
        return specs
    aspace = _constant("RLIMIT_AS", True)
    assert aspace is not None  # required: _constant raises when missing
    return [("RLIMIT_AS", aspace, True)]


def memory_unsupported_message(limit_bytes: int, detail: str) -> str:
    """The clear error for a memory cap macOS refuses. Pure wording.

    It names macOS, states that memory caps are not supported there,
    and carries the detail: each rlimit attempt with its real error
    (EINVAL from the kernel), or the probe result that showed the
    cap does not hold. The workload never runs in this case.
    """
    return (
        f"memory limit of {limit_bytes} bytes could not be applied "
        f"on macOS: memory caps are not supported on macOS. {detail} "
        "The workload did not run. CPU throttling, watch, and info "
        "still work on macOS. Memory caps work on Linux."
    )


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


def plan_rlimit_attempts(
    limit_bytes: int,
    current_soft: int,
    current_hard: int,
    *,
    platform: Optional[str] = None,
    infinity: Optional[int] = None,
) -> List[Tuple[int, int]]:
    """Plan the ordered ``(soft, hard)`` attempts for one rlimit. Pure.

    Round 4. One planned pair is not enough on macOS: Python's
    ``resource.setrlimit`` refuses a pair whose soft value exceeds
    the hard value as Python reads it, and the hard value Python
    reads for ``RLIMIT_DATA`` on Darwin can be a small sentinel (0 or
    a value far below any useful cap) that does not match the limit
    the kernel would really accept. An unprivileged process cannot
    raise a hard limit, so no single pair is right on every host.
    The apply step therefore tries an ordered candidate list. The
    first pair the system accepts wins. The soft value of the
    winning pair is the effective cap.

    Darwin candidates, in order:

    1. ``(cap, cap)`` — the plain pair.
    2. ``(cap, RLIM_INFINITY)`` — asks the kernel for an unlimited
       hard limit. This passes Python's soft/hard check even when
       the hard value Python read was a bogus small sentinel, and
       the kernel accepts it when its own hard limit is unlimited.
    3. ``(cap, current_hard)`` when the current hard limit is finite
       and above the cap — keep the hard limit, set only the soft.
    4. ``(current_hard, current_hard)`` when the current hard limit
       is finite, positive, and below the cap — the soft limit is
       clamped to the hard limit. The effective cap is then the
       hard limit, not the requested cap. The caller reports that.

    Linux candidates, in order:

    1. ``(cap, cap)`` — the long-standing behavior.
    2. The clamp pair from step 4, only when it applies.

    ``current_soft`` is accepted for symmetry with the read pair;
    the plan does not depend on it. ``infinity`` defaults to the
    platform ``RLIM_INFINITY`` value and is a parameter so tests
    can pass fake limit readings.
    """
    plat = sys.platform if platform is None else platform
    if infinity is None:
        infinity = resource.RLIM_INFINITY if resource is not None else -1
    cap = limit_bytes
    attempts: List[Tuple[int, int]] = []

    def add(pair: Tuple[int, int]) -> None:
        if pair not in attempts:
            attempts.append(pair)

    add((cap, cap))
    if plat == "darwin":
        add((cap, infinity))
        if current_hard != infinity and current_hard > cap:
            add((cap, current_hard))
    if current_hard != infinity and 0 < current_hard < cap:
        add((current_hard, current_hard))
    return attempts


# --- setrlimit backends ---------------------------------------------------
#
# Round 5. On Darwin, CPython's ``resource.setrlimit`` is the blocker:
# its own validation refuses every pair the macOS CI tried, including
# equal soft/hard pairs and a pair whose hard value is the platform
# infinity, so the kernel call is never reached. The libc
# ``setrlimit`` call itself works on macOS (the shell's ``ulimit``
# uses it). The Darwin backend therefore calls libc ``setrlimit``
# directly through ctypes. Linux keeps the ``resource`` module path.
# Reading constants and current limits through ``resource`` is fine
# on both platforms; only the Darwin set call is broken.

_UINT64_MAX = (1 << 64) - 1


class _RlimitStruct(ctypes.Structure):
    """The C ``struct rlimit``: two unsigned 64-bit fields."""

    _fields_ = [("rlim_cur", ctypes.c_uint64), ("rlim_max", ctypes.c_uint64)]


def _rlim_uint(value: int) -> int:
    """Map a Python rlimit value to the C unsigned 64-bit value. Pure.

    ``RLIM_INFINITY`` reads as -1 through the ``resource`` module on
    some platforms. In C it is the all-ones unsigned value.
    """
    return int(value) & _UINT64_MAX


def _make_rlimit(soft: int, hard: int) -> _RlimitStruct:
    """Build one ``struct rlimit`` for a ``(soft, hard)`` pair. Pure."""
    return _RlimitStruct(_rlim_uint(soft), _rlim_uint(hard))


def _libc_setrlimit(constant: int, soft: int, hard: int) -> None:
    """Call libc ``setrlimit`` directly. Darwin only.

    Raises OSError with the real errno when the call returns -1.
    """
    libc = ctypes.CDLL(None, use_errno=True)
    setrlimit = libc.setrlimit
    setrlimit.argtypes = [ctypes.c_int, ctypes.POINTER(_RlimitStruct)]
    setrlimit.restype = ctypes.c_int
    pair = _make_rlimit(soft, hard)
    if setrlimit(int(constant), ctypes.byref(pair)) != 0:
        err_no = ctypes.get_errno()
        raise OSError(err_no, os.strerror(err_no))


def _resource_setrlimit(constant: int, soft: int, hard: int) -> None:
    """Set one rlimit through the ``resource`` module. Non-Darwin."""
    resource.setrlimit(constant, (soft, hard))


def _setrlimit_for(platform: Optional[str] = None) -> Callable[[int, int, int], None]:
    """Return the setrlimit backend for a platform. Pure selection."""
    plat = sys.platform if platform is None else platform
    if plat == "darwin":
        return _libc_setrlimit
    return _resource_setrlimit


def _apply_darwin_candidates(
    limit_bytes: int,
    setrlimit: Callable[[int, int, int], None],
) -> dict:
    """Try each Darwin candidate resource in order. Round 6.

    DATA first, then RSS, then AS, each through the libc backend.
    The first resource whose candidate pair the kernel accepts wins,
    and its record is returned. Every attempt's real error (the
    kernel errno, EINVAL for the refusals seen on macOS) is kept.
    When every candidate fails, MemoryLimitApplyError lists them
    all, and the caller turns that into the unsupported message.
    """
    errors: List[str] = []
    for name, constant, _required in memory_limit_specs("darwin"):
        try:
            current_soft, current_hard = resource.getrlimit(constant)
        except (OSError, ValueError) as exc:
            errors.append(
                f"{name}: could not read the current limit: "
                f"{type(exc).__name__}: {exc}"
            )
            continue
        attempts = plan_rlimit_attempts(
            limit_bytes, current_soft, current_hard, platform="darwin"
        )
        for soft, hard in attempts:
            try:
                setrlimit(constant, soft, hard)
                return {
                    "resource": name,
                    "requested_bytes": limit_bytes,
                    "effective_bytes": soft,
                    "hard_bytes": hard,
                }
            except (OSError, ValueError) as exc:
                errors.append(
                    f"{name} (soft={soft}, hard={hard}): "
                    f"{type(exc).__name__}: {exc}"
                )
    raise MemoryLimitApplyError("; ".join(errors))


def apply_memory_limit(
    limit_bytes: int, platform: Optional[str] = None
) -> Optional[dict]:
    """Apply the memory cap to the calling process. Normal code.

    This runs in the exec-wrapper process, not in a ``preexec_fn``.
    Each rlimit is set with the ordered candidate list from
    :func:`plan_rlimit_attempts`, through the platform backend from
    :func:`_setrlimit_for` (libc directly on Darwin, the
    ``resource`` module elsewhere). The first candidate the system
    accepts wins. Returns the applied record for the primary
    (required) resource: ``{resource, requested_bytes,
    effective_bytes, hard_bytes}``. ``effective_bytes`` is the soft
    value that really applied. It can differ from the request when
    the platform clamped the soft limit to its hard limit.

    On Darwin there is no single required resource: the apply step
    tries the candidate resources in order (see
    :func:`_apply_darwin_candidates`) and the first one the kernel
    accepts is the cap.

    Raises MemoryLimitApplyError when every candidate for a
    required limit fails. The message lists each attempt and its
    real error. The workload then never starts.
    """
    _validate_limit(limit_bytes)
    plat = sys.platform if platform is None else platform
    setrlimit = _setrlimit_for(plat)
    if plat == "darwin":
        return _apply_darwin_candidates(limit_bytes, setrlimit)
    applied: Optional[dict] = None
    for name, constant, required in memory_limit_specs(plat):
        try:
            current_soft, current_hard = resource.getrlimit(constant)
        except (OSError, ValueError) as exc:
            if required:
                raise MemoryLimitApplyError(
                    f"{name}: could not read the current limit: "
                    f"{type(exc).__name__}: {exc}"
                ) from exc
            continue
        attempts = plan_rlimit_attempts(
            limit_bytes, current_soft, current_hard, platform=plat
        )
        errors: List[str] = []
        record: Optional[dict] = None
        for soft, hard in attempts:
            try:
                setrlimit(constant, soft, hard)
                record = {
                    "resource": name,
                    "requested_bytes": limit_bytes,
                    "effective_bytes": soft,
                    "hard_bytes": hard,
                }
                break
            except (OSError, ValueError) as exc:
                errors.append(
                    f"{name} (soft={soft}, hard={hard}): "
                    f"{type(exc).__name__}: {exc}"
                )
        if record is None:
            if required:
                raise MemoryLimitApplyError("; ".join(errors))
            # Not-required limits (RLIMIT_RSS on Darwin) are applied
            # only where the system accepts them.
            continue
        if required and applied is None:
            applied = record
    return applied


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


def format_applied_record(record: dict) -> bytes:
    """Encode the wrapper success record. Pure.

    Format: ``applied<TAB>resource<TAB>effective_bytes<TAB>hard_bytes``
    plus a newline. The wrapper writes this record to the pipe after
    the cap applies and before it execs the target, so the parent
    learns the effective cap. The record goes over the pipe only.
    The target's stdout stays clean.
    """
    text = (
        f"applied\t{record['resource']}\t{record['effective_bytes']}"
        f"\t{record['hard_bytes']}\n"
    )
    return text.encode("utf-8", "replace")


def parse_applied_record(text: str) -> Optional[dict]:
    """Decode one ``applied`` record line. Pure. None when malformed."""
    parts = text.strip().split("\t")
    if len(parts) != 4 or parts[0] != "applied":
        return None
    try:
        return {
            "resource": parts[1],
            "effective_bytes": int(parts[2]),
            "hard_bytes": int(parts[3]),
        }
    except ValueError:
        return None


def parse_wrapper_messages(
    data: bytes,
) -> Tuple[Optional[dict], Optional[Tuple[str, int, str]]]:
    """Split wrapper pipe output into (applied record, error). Pure.

    On success the pipe holds one ``applied`` line and then reaches
    end-of-file when the wrapper execs. On an exec failure the pipe
    holds the applied line and then one error record. On an apply
    failure it holds one error record only. Either part can be
    None. Bad data still surfaces as an ``unknown`` error.
    """
    if not data:
        return None, None
    text = data.decode("utf-8", "replace")
    applied: Optional[dict] = None
    rest = text
    if text.startswith("applied\t"):
        line, _, remainder = text.partition("\n")
        applied = parse_applied_record(line)
        rest = remainder
    if not rest.strip():
        return applied, None
    return applied, parse_wrapper_error(rest.encode("utf-8", "replace"))


def spawn_with_memory_limit(
    command: Sequence[str],
    limit_bytes: int,
    **popen_kwargs: object,
) -> "subprocess.Popen[bytes]":
    """Spawn ``command`` under the memory cap through the exec wrapper.

    On Darwin the spawn first takes the probe verdict for this cap
    (see :func:`probe_memory_cap`). A cap that every rlimit form
    refuses, or that is set but does not hold, raises
    MemoryLimitApplyError with the unsupported message here too, so
    no caller can launch a workload under a cap that is not real.
    The probe is cached, and a real launch already paid for it
    through ``check_memory_limit``.
    """
    _validate_limit(limit_bytes)
    if sys.platform == "darwin":
        _applied, problem = probe_memory_cap(limit_bytes)
        if problem is not None:
            raise MemoryLimitApplyError(problem)
    return _spawn_with_memory_limit(command, limit_bytes, **popen_kwargs)


def _spawn_with_memory_limit(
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
    process itself: the wrapper exec'd into it. The returned Popen
    also carries a ``memory_applied`` attribute: the applied record
    the wrapper reported over the pipe (see
    :func:`format_applied_record`), or None when the wrapper
    reported none. Its ``effective_bytes`` is the cap that really
    applies. It can differ from ``limit_bytes`` when the platform
    clamped the soft limit to its hard limit.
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
    applied, error = parse_wrapper_messages(b"".join(chunks))
    if applied is not None:
        applied["requested_bytes"] = limit_bytes
    proc.memory_applied = applied  # type: ignore[attr-defined]
    if error is not None:
        # The wrapper reports a failure, then exits. The target never
        # ran. Surface the real error; never run unlimited instead.
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        kind, err_no, text = error
        if kind == "exec":
            raise wrapper_exec_exception(err_no, text)
        if sys.platform == "darwin":
            # Round 6: every Darwin candidate failed in the wrapper.
            # The honest outcome is the unsupported message. It names
            # macOS and lists each attempt with its real error.
            raise MemoryLimitApplyError(
                memory_unsupported_message(
                    limit_bytes,
                    f"The kernel refused every rlimit form: {text}.",
                )
            )
        cap = memory_capability()
        raise MemoryLimitApplyError(
            f"memory limit of {limit_bytes} bytes could not be applied "
            f"on this platform ({cap['resource']}): {text}"
        )
    return proc


#: Extra bytes the Darwin enforcement probe allocates past the cap.
_ENFORCEMENT_PROBE_MARGIN = 64 * 1024**2

_probe_cache: dict = {}


def _wait_probe(proc: "subprocess.Popen[bytes]") -> Optional[int]:
    """Wait for a probe process. Returns its status, or None on timeout."""
    try:
        return proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        return None


def probe_memory_cap(
    limit_bytes: int,
) -> Tuple[Optional[dict], Optional[str]]:
    """Probe the memory cap on this host. Cached per cap size.

    Returns ``(applied_record, problem)``. Exactly one of the two is
    not None. The probe runs through the same exec wrapper as a real
    launch: a trivial child must start and exit clean under the cap.

    On Darwin the probe goes one step further (round 6). A candidate
    resource counts only when it also holds: a second probe child
    that allocates past the cap must fail. A resource the kernel
    accepts but does not enforce — or one under which a minimal
    process cannot even start — is not a cap. When no candidate
    holds, the problem text is the unsupported message: it names
    macOS, the attempts, and the EINVAL result.
    """
    _validate_limit(limit_bytes)
    if limit_bytes in _probe_cache:
        return _probe_cache[limit_bytes]
    result = _probe_memory_cap_uncached(limit_bytes)
    _probe_cache[limit_bytes] = result
    return result


def _probe_memory_cap_uncached(
    limit_bytes: int,
) -> Tuple[Optional[dict], Optional[str]]:
    darwin = sys.platform == "darwin"
    try:
        memory_limit_specs()
    except (UnsupportedPlatformError, ValueError) as exc:
        return None, str(exc)
    try:
        proc = _spawn_with_memory_limit(
            [sys.executable, "-c", "pass"],
            limit_bytes,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except MemoryLimitApplyError as exc:
        return None, str(exc)
    except OSError as exc:
        if darwin:
            return None, memory_unsupported_message(
                limit_bytes,
                f"The cap could not be set: {type(exc).__name__}: {exc}.",
            )
        cap = memory_capability()
        return None, (
            f"memory limit of {limit_bytes} bytes could not be applied "
            f"on this platform ({cap['resource']}): {type(exc).__name__}: {exc}"
        )
    applied = getattr(proc, "memory_applied", None)
    returncode = _wait_probe(proc)
    if returncode is None or returncode != 0:
        detail = (
            "a probe process under the cap did not exit in time"
            if returncode is None
            else f"a probe process under the cap exited with status {returncode}"
        )
        if darwin:
            resource = applied["resource"] if applied else "the winning rlimit"
            return None, memory_unsupported_message(
                limit_bytes,
                f"{resource} was set, but {detail}. "
                "A cap a minimal process cannot run under is not a cap.",
            )
        cap = memory_capability()
        return None, (
            f"memory limit of {limit_bytes} bytes could not be applied "
            f"on this platform ({cap['resource']}): {detail}"
        )
    if darwin:
        # Enforcement probe: a child that allocates past the cap
        # must fail. If it runs clean, the winning resource does not
        # hold, and the honest outcome is the unsupported message.
        hog = (
            f"x = bytearray({limit_bytes + _ENFORCEMENT_PROBE_MARGIN})\n"
            "print(len(x))\n"
        )
        try:
            hog_proc = _spawn_with_memory_limit(
                [sys.executable, "-c", hog],
                limit_bytes,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except (MemoryLimitApplyError, OSError) as exc:
            return None, str(exc)
        hog_rc = _wait_probe(hog_proc)
        if hog_rc == 0:
            resource = applied["resource"] if applied else "the winning rlimit"
            return None, memory_unsupported_message(
                limit_bytes,
                f"{resource} was set, but a process that allocated "
                f"{limit_bytes + _ENFORCEMENT_PROBE_MARGIN} bytes "
                "ran clean past the cap. The limit does not hold.",
            )
    return applied, None


def check_memory_limit(limit_bytes: int) -> Optional[str]:
    """Probe whether the memory cap can be applied on this platform.

    Runs a trivial child under the same cap, through the same exec
    wrapper as a real launch. Returns None when the cap applies.
    Returns a clear error text when it does not. The text carries the
    real child-side error. On macOS, when every rlimit form is
    refused or does not hold, the text is the unsupported message.
    The caller can then fail before the real workload starts. The
    workload never runs unlimited in silence.
    """
    _validate_limit(limit_bytes)
    _applied, problem = probe_memory_cap(limit_bytes)
    return problem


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
