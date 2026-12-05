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


def test_run_with_mem_limit(capsys):
    hog = "bytearray(256 * 1024 * 1024)"
    assert main(["run", "--mem", "64M", "--", sys.executable, "-c", hog]) != 0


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
