import shutil
import sys

import pytest

from sysgov.cli import main

# Portable command paths: true/false live in /usr/bin on macOS and in
# /bin or /usr/bin on Linux, so resolve them instead of hard-coding.
TRUE = shutil.which("true") or "/usr/bin/true"
SH = shutil.which("sh") or "/bin/sh"


def test_info(capsys):
    assert main(["info"]) == 0
    out = capsys.readouterr().out
    assert "cpus:" in out
    assert "memory:" in out


def test_run_true():
    assert main(["run", "--cpu", "100", "--", TRUE]) == 0


def test_run_without_double_dash():
    assert main(["run", TRUE]) == 0


def test_run_exit_code_propagates():
    assert main(["run", "--", SH, "-c", "exit 7"]) == 7


def test_run_requires_command():
    with pytest.raises(SystemExit) as excinfo:
        main(["run", "--cpu", "50"])
    assert excinfo.value.code == 2


def test_run_rejects_bad_mem():
    with pytest.raises(SystemExit) as excinfo:
        main(["run", "--mem", "banana", "--", TRUE])
    assert excinfo.value.code == 2


def test_run_rejects_bad_cpu():
    with pytest.raises(SystemExit) as excinfo:
        main(["run", "--cpu", "0", "--", TRUE])
    assert excinfo.value.code == 2


def test_run_rejects_tick_greater_than_period():
    with pytest.raises(SystemExit) as excinfo:
        main(["run", "--period", "0.2", "--tick", "0.3", "--", TRUE])
    assert excinfo.value.code == 2


def test_watch_rejects_tick_greater_than_period():
    with pytest.raises(SystemExit) as excinfo:
        main(["watch", "--pid", "1", "--period", "0.2", "--tick", "0.3"])
    assert excinfo.value.code == 2


def test_run_with_mem_limit(capsys, memory_mode):
    hog = "bytearray(256 * 1024 * 1024)"
    rc = main(["run", "--mem", "64M", "--", sys.executable, "-c", hog])
    assert rc != 0
    if memory_mode(64 * 1024**2) == "unsupported":
        # macOS: exit 126 before launch, with the unsupported error.
        assert rc == 126
        err = capsys.readouterr().err
        assert "macOS" in err
        assert "not supported" in err


def test_run_missing_command_returns_127(capsys):
    assert main(["run", "--", "/nonexistent-sysgov-cmd-xyz"]) == 127
    assert "sysgov:" in capsys.readouterr().err


def test_run_permission_denied_returns_126(tmp_path, capsys):
    script = tmp_path / "not-executable.sh"
    script.write_text("#!/bin/sh\necho hi\n")
    script.chmod(0o644)
    assert main(["run", "--", str(script)]) == 126
    assert "sysgov:" in capsys.readouterr().err


def test_run_signal_killed_child_returns_128_plus_signum():
    # SIGTERM is 15 -> shell convention 143
    assert main(["run", "--", SH, "-c", "kill -TERM $$"]) == 143


def test_watch_missing_pid(capsys):
    assert main(["watch", "--pid", str(2**22 + 999)]) == 2
    assert "no such process" in capsys.readouterr().err


def test_module_invocation():
    import subprocess

    proc = subprocess.run(
        [sys.executable, "-m", "sysgov", "info"],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0
    assert "cpus:" in proc.stdout
