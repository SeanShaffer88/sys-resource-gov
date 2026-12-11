"""Round-3 regression tests.

Group 1: the macOS memory cap failed in preexec with an opaque
error. The apply step now runs in an exec wrapper, constants are
resolved with getattr, Darwin keeps its hard limit, and the real
child-side error reaches the caller.

Group 2: the Darwin watch identity token collapsed on recheck. The
token is now an opaque normalized string, a token read failure is
"unverifiable" (never a fake token), and a zombie counts as dead.

Group 3 lives in tests/test_runner.py (a larger burner and a longer
governor period for the CPU timing test).
"""
import shutil
import subprocess
import sys
import types

import pytest

try:
    import resource
except ImportError:  # pragma: no cover - non-POSIX
    resource = None

import sysgov.memory as memory
import sysgov.runner as runner
from sysgov.memory import (
    MemoryLimitApplyError,
    apply_memory_limit,
    check_memory_limit,
    format_wrapper_error,
    memory_limit_specs,
    parse_wrapper_error,
    plan_rlimit_values,
    spawn_with_memory_limit,
)
from sysgov.platform import UnsupportedPlatformError
from sysgov.runner import _identity_status, normalize_start_token, process_identity

SLEEP = shutil.which("sleep") or "/bin/sleep"

pytestmark = pytest.mark.skipif(resource is None, reason="needs the POSIX resource module")


# --- Group 1: constant resolution -----------------------------------------

def test_constant_resolves_a_present_value():
    fake = types.SimpleNamespace(RLIMIT_AS=12345)
    assert memory._constant("RLIMIT_AS", True, module=fake) == 12345


def test_constant_skips_a_missing_optional():
    fake = types.SimpleNamespace()
    assert memory._constant("RLIMIT_RSS", False, module=fake) is None


def test_constant_raises_for_a_missing_required():
    fake = types.SimpleNamespace()
    with pytest.raises(UnsupportedPlatformError):
        memory._constant("RLIMIT_AS", True, module=fake)


def test_darwin_specs_are_candidates_in_order():
    # Round 6: Darwin specs are the ordered candidate list. DATA
    # goes first, then RSS, then AS. No single candidate is
    # required; the set is. A host may lack a constant (Darwin's
    # Python can lack RLIMIT_RSS), so the list is the expected
    # order with missing names skipped.
    specs = memory_limit_specs("darwin")
    names = [name for name, _value, _required in specs]
    assert names[0] == "RLIMIT_DATA"
    expected = ["RLIMIT_DATA", "RLIMIT_RSS", "RLIMIT_AS"]
    assert names == [name for name in expected if name in names]
    for _name, _constant_value, required in specs:
        assert isinstance(_constant_value, int)
        assert required is False


# --- Group 1: rlimit pair planning -----------------------------------------

def test_plan_lowers_hard_limit_on_linux():
    assert plan_rlimit_values(1000, 5000, 9000, lower_hard=True) == (1000, 1000)


def test_plan_keeps_an_infinite_hard_limit_on_darwin():
    inf = resource.RLIM_INFINITY
    assert plan_rlimit_values(1000, inf, inf, lower_hard=False) == (1000, inf)


def test_plan_keeps_a_finite_hard_limit_above_the_cap():
    assert plan_rlimit_values(1000, 2000, 4000, lower_hard=False) == (1000, 4000)


def test_plan_raises_the_hard_limit_when_it_is_below_the_cap():
    assert plan_rlimit_values(1000, 400, 500, lower_hard=False) == (1000, 1000)


# --- Group 1: real error surfacing -----------------------------------------

def test_apply_memory_limit_surfaces_the_real_error(monkeypatch):
    def boom(_constant, _soft, _hard):
        raise ValueError("current limit exceeds maximum limit")

    if sys.platform == "darwin":
        # Darwin applies through the libc backend, not the resource
        # module. Break that backend instead.
        monkeypatch.setattr(memory, "_libc_setrlimit", boom)
    else:
        monkeypatch.setattr(memory, "_resource_setrlimit", boom)
    with pytest.raises(MemoryLimitApplyError) as excinfo:
        apply_memory_limit(64 * 1024**2)
    text = str(excinfo.value)
    assert "ValueError" in text
    assert "current limit exceeds maximum limit" in text
    # The first resource name is platform-specific: RLIMIT_AS on
    # Linux, RLIMIT_DATA on macOS. Expect the platform's own name.
    assert memory_limit_specs()[0][0] in text


def test_wrapper_error_roundtrip():
    try:
        raise OSError(2, "No such file or directory")
    except OSError as exc:
        data = format_wrapper_error("exec", exc)
    kind, err_no, text = parse_wrapper_error(data)
    assert kind == "exec"
    assert err_no == 2
    assert "No such file or directory" in text


def test_wrapper_exec_exception_reads_once():
    exc = memory.wrapper_exec_exception(2, "FileNotFoundError: [Errno 2] No such file or directory (/x)")
    assert isinstance(exc, FileNotFoundError)
    assert str(exc) == "[Errno 2] No such file or directory (/x)"
    plain = memory.wrapper_exec_exception(0, "ValueError: no command given")
    assert str(plain) == "no command given"


def test_wrapper_error_bad_data_still_surfaces():
    kind, err_no, text = parse_wrapper_error(b"garbage without tabs")
    assert kind == "unknown"
    assert err_no == 0
    assert "garbage" in text


def test_spawn_with_memory_limit_runs_the_target(memory_mode):
    if memory_mode(512 * 1024**2) == "unsupported":
        # macOS: the spawn fails with the unsupported message. The
        # target never starts.
        with pytest.raises(MemoryLimitApplyError) as excinfo:
            spawn_with_memory_limit(
                [sys.executable, "-c", "import sys; sys.exit(3)"],
                512 * 1024**2,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        assert "macOS" in str(excinfo.value)
        assert "not supported" in str(excinfo.value)
        return
    proc = spawn_with_memory_limit(
        [sys.executable, "-c", "import sys; sys.exit(3)"],
        512 * 1024**2,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    assert proc.wait(timeout=30) == 3


def test_spawn_with_memory_limit_missing_program_is_file_not_found(memory_mode):
    if memory_mode(512 * 1024**2) == "unsupported":
        # macOS: the cap fails first, before the exec is reached.
        with pytest.raises(MemoryLimitApplyError):
            spawn_with_memory_limit(
                ["/nonexistent/sysgov-no-such-program"],
                512 * 1024**2,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        return
    with pytest.raises(FileNotFoundError):
        spawn_with_memory_limit(
            ["/nonexistent/sysgov-no-such-program"],
            512 * 1024**2,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def test_unworkable_cap_error_has_real_detail_and_no_preexec_text():
    problem = check_memory_limit(1024**2)
    assert problem is not None
    assert "could not be applied" in problem
    assert "preexec_fn" not in problem


# --- Group 2: token handling ------------------------------------------------

def test_normalize_start_token_collapses_whitespace():
    assert normalize_start_token("  Thu Dec  11   01:55:52 2026 \n") == "Thu Dec 11 01:55:52 2026"


def test_normalize_start_token_empty_is_none():
    assert normalize_start_token("") is None
    assert normalize_start_token("   \n ") is None
    assert normalize_start_token(None) is None


def test_identity_status_alive_for_a_live_process():
    proc = subprocess.Popen([SLEEP, "5"], start_new_session=True)
    try:
        pgid, token = process_identity(proc.pid)
        assert _identity_status(proc.pid, pgid, token) == "alive"
    finally:
        proc.terminate()
        proc.wait()


def test_identity_status_gone_after_exit():
    proc = subprocess.Popen([SLEEP, "0.1"], start_new_session=True)
    pgid, token = process_identity(proc.pid)
    proc.wait()
    assert _identity_status(proc.pid, pgid, token) == "gone"


def test_identity_status_changed_for_a_wrong_token():
    proc = subprocess.Popen([SLEEP, "5"], start_new_session=True)
    try:
        pgid, _token = process_identity(proc.pid)
        assert _identity_status(proc.pid, pgid, "a-different-start-token") == "changed"
    finally:
        proc.terminate()
        proc.wait()


def test_identity_status_unverifiable_when_the_token_read_fails(monkeypatch):
    proc = subprocess.Popen([SLEEP, "5"], start_new_session=True)
    try:
        pgid, token = process_identity(proc.pid)
        assert token is not None
        monkeypatch.setattr(runner, "process_start_token", lambda _pid: None)
        assert _identity_status(proc.pid, pgid, token) == "unverifiable"
    finally:
        proc.terminate()
        proc.wait()
