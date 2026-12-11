"""Exec wrapper: apply the memory cap in normal code, then exec.

Usage: ``python -m sysgov._execwrap LIMIT_BYTES ERR_FD -- COMMAND...``

This process is the intermediate launcher for a memory-capped run.
It replaces ``preexec_fn``. A ``preexec_fn`` runs between fork and
exec, and CPython reports any failure there only as the opaque text
"Exception occurred in preexec_fn" — the real exception is lost.
This wrapper runs the same apply step as ordinary code before exec,
so a failure can be reported in full: it writes one encoded error
record (see ``sysgov.memory.format_wrapper_error``) to ERR_FD and
exits. On success it first writes one applied record (see
``sysgov.memory.format_applied_record``) that names the effective
cap, then marks ERR_FD close-on-exec and execs the target.
A successful exec closes the fd, so the parent reads end-of-file on
the pipe and knows the target started under the cap. The target
inherits this process's PID, process group, and exit-status channel:
after exec, this process *is* the target.
"""
from __future__ import annotations

import os
import sys

from .memory import apply_memory_limit, format_applied_record, format_wrapper_error

EXIT_APPLY_FAILED = 70
EXIT_EXEC_FAILED = 127


def _report(err_fd: int, kind: str, exc: BaseException) -> None:
    try:
        os.write(err_fd, format_wrapper_error(kind, exc))
    except OSError:
        pass


def main(argv: list) -> int:
    if len(argv) < 4 or argv[2] != "--":
        print(
            "usage: python -m sysgov._execwrap LIMIT_BYTES ERR_FD -- COMMAND...",
            file=sys.stderr,
        )
        return 2
    try:
        limit_bytes = int(argv[0])
        err_fd = int(argv[1])
    except ValueError:
        print("sysgov._execwrap: bad LIMIT_BYTES or ERR_FD", file=sys.stderr)
        return 2
    target = argv[3:]
    if not target:
        _report(err_fd, "exec", ValueError("no command given"))
        return EXIT_EXEC_FAILED
    try:
        applied = apply_memory_limit(limit_bytes)
    except BaseException as exc:  # report the real error, then stop
        _report(err_fd, "limit", exc)
        return EXIT_APPLY_FAILED
    if applied is not None:
        # Report the effective cap over the pipe before exec. The
        # parent reads this record, so it can report the cap that
        # really applies. The target's stdout stays clean.
        try:
            os.write(err_fd, format_applied_record(applied))
        except OSError:
            pass
    # A successful exec must close the error fd, so the parent sees
    # end-of-file. A failed exec returns here, and the fd is still
    # open for the report.
    try:
        os.set_inheritable(err_fd, False)
    except OSError:
        pass
    try:
        os.execvp(target[0], target)
    except BaseException as exc:  # exec failed; report and stop
        if isinstance(exc, OSError) and not exc.filename:
            # Keep the program name in the report, as a plain Popen
            # launch error carries it.
            exc = OSError(exc.errno or 0, exc.strerror or str(exc), target[0])
        _report(err_fd, "exec", exc)
        return EXIT_EXEC_FAILED
    return EXIT_EXEC_FAILED  # pragma: no cover - execvp never returns on success


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
