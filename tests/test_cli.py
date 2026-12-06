import sys

import pytest

from sysgov.cli import main


def test_info(capsys):
    assert main(["info"]) == 0
    out = capsys.readouterr().out
    assert "cpus:" in out
    assert "memory:" in out


def test_run_true():
    assert main(["run", "--cpu", "100", "--", "/bin/true"]) == 0


def test_run_without_double_dash():
    assert main(["run", "/bin/true"]) == 0


def test_run_exit_code_propagates():
    assert main(["run", "--", "/bin/sh", "-c", "exit 7"]) == 7


def test_run_requires_command():
    with pytest.raises(SystemExit) as excinfo:
        main(["run", "--cpu", "50"])
    assert excinfo.value.code == 2


def test_run_rejects_bad_mem():
    with pytest.raises(SystemExit) as excinfo:
        main(["run", "--mem", "banana", "--", "/bin/true"])
    assert excinfo.value.code == 2


def test_run_rejects_bad_cpu():
    with pytest.raises(SystemExit) as excinfo:
        main(["run", "--cpu", "0", "--", "/bin/true"])
    assert excinfo.value.code == 2


def test_run_rejects_tick_greater_than_period():
    with pytest.raises(SystemExit) as excinfo:
        main(["run", "--period", "0.2", "--tick", "0.3", "--", "/bin/true"])
    assert excinfo.value.code == 2


def test_watch_rejects_tick_greater_than_period():
    with pytest.raises(SystemExit) as excinfo:
        main(["watch", "--pid", "1", "--period", "0.2", "--tick", "0.3"])
    assert excinfo.value.code == 2


def test_run_with_mem_limit(capsys):
    hog = "bytearray(256 * 1024 * 1024)"
    assert main(["run", "--mem", "64M", "--", sys.executable, "-c", hog]) != 0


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
    assert main(["run", "--", "/bin/sh", "-c", "kill -TERM $$"]) == 143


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
