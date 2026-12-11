"""Regression tests for the dependable-limits fix set."""
import json
import math
import os
import signal
import subprocess
import sys
import time

import pytest

import sysgov.cli as cli
from sysgov import runner
from sysgov.cpu import govern
from sysgov.platform import capabilities, ensure_supported, is_supported
from sysgov.runner import GovernorError, process_identity, process_start_token, run_governed, validate_limits, watch_pid
from sysgov.units import parse_percent, parse_size


# --- non-finite and invalid limits ---------------------------------------

@pytest.mark.parametrize("text", ["nan", "inf", "-inf", "NaNG", "infG"])
def test_parse_size_rejects_non_finite(text):
    with pytest.raises(ValueError):
        parse_size(text)


@pytest.mark.parametrize("text", ["nan", "inf", "-inf"])
def test_parse_percent_rejects_non_finite(text):
    with pytest.raises(ValueError):
        parse_percent(text)


@pytest.mark.parametrize("argv", [
    ["run", "--period", "inf", "--", "/bin/true"],
    ["run", "--tick", "nan", "--", "/bin/true"],
    ["run", "--cpu", "nan", "--", "/bin/true"],
    ["run", "--mem", "inf", "--", "/bin/true"],
    ["watch", "--pid", "0"],
    ["watch", "--pid", "-3"],
])
def test_cli_rejects_bad_limits_before_launch(argv):
    with pytest.raises(SystemExit) as excinfo:
        cli.main(argv)
    assert excinfo.value.code == 2


def test_validate_limits_rejects_non_finite():
    with pytest.raises(ValueError):
        validate_limits(cpu_percent=math.inf)
    with pytest.raises(ValueError):
        validate_limits(cpu_percent=math.nan)
    with pytest.raises(ValueError):
        validate_limits(period=math.inf)
    with pytest.raises(ValueError):
        validate_limits(mem_bytes=-1)


def test_govern_rejects_non_finite():
    with pytest.raises(ValueError):
        govern(
            math.nan, ncpu=1, period=0.2, tick=0.05,
            is_alive=lambda: True, stop=lambda: None, resume=lambda: None,
            sample=lambda: 0.0, sleep=lambda s: None, clock=time.monotonic,
        )


def test_govern_overshoot_debt_holds_long_run_average():
    # One tick burns far more than one period's quota. Without debt carry
    # the average would stay far above target.
    class World:
        def __init__(self):
            self.now = 0.0
            self.consumed = 0.0
            self.running = True

        def is_alive(self):
            return self.now < 40.0

        def stop(self):
            self.running = False

        def resume(self):
            self.running = True

        def sample(self):
            return self.consumed

        def sleep(self, seconds):
            self.now += seconds
            if self.running:
                self.consumed += 4.0 * seconds

        def clock(self):
            return self.now

    world = World()
    govern(
        10.0, ncpu=1, period=1.0, tick=0.4,
        is_alive=world.is_alive, stop=world.stop, resume=world.resume,
        sample=world.sample, sleep=world.sleep, clock=world.clock,
    )
    avg = world.consumed / world.now
    assert avg <= 0.1 * 1 * 1.6  # target 0.1 cpu/s, with tick tolerance


# --- platform -------------------------------------------------------------

def test_unsupported_platform_error_is_actionable():
    assert not is_supported("win32")
    with pytest.raises(Exception) as excinfo:
        ensure_supported("win32")
    msg = str(excinfo.value)
    assert "Linux and macOS" in msg
    assert "WSL2" in msg
    assert "Linux workloads only" in msg


def test_cli_unsupported_platform_has_no_traceback(monkeypatch, capsys):
    monkeypatch.setattr(cli, "ensure_supported", lambda: (_ for _ in ()).throw(cli.UnsupportedPlatformError("unsupported platform: 'win32'. sysgov supports Linux and macOS only.")))
    assert cli.main(["run", "--", "/bin/true"]) == 2
    err = capsys.readouterr().err
    assert "Traceback" not in err
    assert "Linux and macOS" in err


def test_capabilities_describe_real_limit_kinds():
    caps = capabilities()
    assert caps["cpu"]["kind"] == "average_throttle"
    assert caps["cpu"]["hard_cap"] is False
    assert caps["memory"]["kind"] == "per_process_virtual_address_space"
    assert caps["memory"]["physical_ram"] is False
    assert caps["memory"]["combined_child_budget"] is False


# --- JSON -----------------------------------------------------------------

def test_info_json_is_parseable(capsys):
    assert cli.main(["info", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["capabilities"]["supported"] is True
    assert data["cpus"] >= 1


def test_run_json_keeps_child_output_off_stdout(capfd):
    rc = cli.main(["run", "--json", "--cpu", "50", "--mem", "512M", "--",
                   sys.executable, "-c", "print('child-marker')"])
    assert rc == 0
    captured = capfd.readouterr()
    data = json.loads(captured.out)
    assert data["status"] == "completed"
    assert data["exit_code"] == 0
    assert data["cpu"]["kind"] == "average_throttle"
    assert data["cpu"]["hard_cap"] is False
    assert data["memory"]["kind"] == "per_process_virtual_address_space"
    assert "child-marker" in captured.err


def test_run_json_preserves_exit_code_and_argv_boundaries(capfd):
    rc = cli.main(["run", "--json", "--", sys.executable, "-c",
                   "import sys; sys.exit(7)", "a b", "c"])
    assert rc == 7
    data = json.loads(capfd.readouterr().out)
    assert data["exit_code"] == 7
    assert data["command"][-2:] == ["a b", "c"]


def test_info_human_states_limit_kinds(capsys):
    assert cli.main(["info"]) == 0
    out = capsys.readouterr().out
    assert "average throttle" in out
    assert "not physical RAM" in out


# --- process identity -------------------------------------------------------

def test_process_identity_token_is_stable_for_live_process():
    proc = subprocess.Popen(["/bin/sleep", "5"], start_new_session=True)
    try:
        pgid1, tok1 = process_identity(proc.pid)
        pgid2, tok2 = process_identity(proc.pid)
        assert pgid1 == pgid2 == proc.pid
        assert tok1 is not None and tok1 == tok2
        assert process_start_token(proc.pid) == tok1
    finally:
        proc.terminate()
        proc.wait()


def test_process_identity_missing_process():
    with pytest.raises(ValueError, match="no such process"):
        process_identity(2**22 + 4242)


# --- governor failure must not leave the workload running unlimited --------

def test_sampling_failure_stops_workload(monkeypatch):
    monkeypatch.setattr(runner, "sample_group_cpu_seconds", lambda pgid: None)
    child = "import time\ntime.sleep(30)\n"
    start = time.monotonic()
    with pytest.raises(GovernorError, match="sampling failed"):
        run_governed([sys.executable, "-c", child], cpu_percent=10.0, period=0.2, tick=0.05)
    assert time.monotonic() - start < 10.0


def test_govern_resumes_on_sampling_error():
    calls = {"stop": 0, "resume": 0}

    def bad_sample():
        raise RuntimeError("sample boom")

    with pytest.raises(RuntimeError):
        govern(
            50.0, ncpu=1, period=0.2, tick=0.05,
            is_alive=lambda: True,
            stop=lambda: calls.__setitem__("stop", calls["stop"] + 1),
            resume=lambda: calls.__setitem__("resume", calls["resume"] + 1),
            sample=bad_sample, sleep=lambda s: None, clock=time.monotonic,
        )
    assert calls["resume"] >= 1


# --- watch release never leaves a workload suspended -----------------------

def _group_state(pgid):
    states = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat", "rb") as fh:
                data = fh.read()
            fields = data[data.rindex(b")") + 2:].split()
            if int(fields[2]) == pgid:
                states.append(fields[0].decode())
        except (OSError, IndexError, ValueError):
            continue
    return states


@pytest.mark.skipif(not os.path.isdir("/proc"), reason="needs /proc to read process states")
def test_watch_interrupt_leaves_no_suspended_process():
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time\nwhile True:\n    time.sleep(0.05)\n"],
        start_new_session=True,
    )
    watcher = subprocess.Popen(
        [sys.executable, "-m", "sysgov", "watch", "--pid", str(proc.pid), "--cpu", "5"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        time.sleep(1.5)  # let the governor stop the group at least once
        watcher.send_signal(signal.SIGINT)
        watcher.wait(timeout=10)
        time.sleep(0.3)
        states = _group_state(proc.pid)
        assert states, "watched process vanished unexpectedly"
        assert "T" not in states and "t" not in states
    finally:
        watcher.kill()
        proc.terminate()
        proc.wait()


def test_watch_returns_and_group_is_resumed():
    proc = subprocess.Popen(["/bin/sleep", "0.4"], start_new_session=True)
    try:
        assert watch_pid(proc.pid, cpu_percent=50.0) == 0
    finally:
        proc.wait()
    assert proc.returncode == 0
