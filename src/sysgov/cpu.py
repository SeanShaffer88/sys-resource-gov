from __future__ import annotations

import math
import os
import subprocess
from typing import Callable, Optional


def cpu_count() -> int:
    """Number of usable CPUs."""
    try:
        return len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        return os.cpu_count() or 1


def _sample_procfs(pgid: int) -> float:
    ticks = float(os.sysconf("SC_CLK_TCK"))
    total = 0.0
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat", "rb") as fh:
                data = fh.read()
        except OSError:
            continue
        rparen = data.rindex(b")")
        fields = data[rparen + 2 :].split()
        # fields start at stat field 3 (state): pgrp is field 5 -> index 2,
        # utime is field 14 -> index 11, stime is field 15 -> index 12.
        try:
            if int(fields[2]) == pgid:
                total += (int(fields[11]) + int(fields[12])) / ticks
        except (IndexError, ValueError):
            continue
    return total


def parse_ps_cpu_time(text: str) -> float:
    """Parse one ``ps`` CPU-time value into seconds.

    BSD ``ps`` (macOS) prints cumulative CPU time as
    ``[[days-]hours:]minutes:seconds[.fraction]`` — for example
    ``0:01.23``, ``2:03:04``, or ``1-02:03:04.5``. A bare number is
    taken as seconds. Raises ValueError on text that fits no shape.
    """
    value = text.strip()
    if not value:
        raise ValueError("empty ps CPU time")
    days = 0.0
    if "-" in value:
        day_part, value = value.split("-", 1)
        days = float(day_part) * 86400.0
    parts = value.split(":")
    if len(parts) == 1:
        return days + float(parts[0])
    if len(parts) == 2:
        return days + int(parts[0]) * 60.0 + float(parts[1])
    if len(parts) == 3:
        return days + int(parts[0]) * 3600.0 + int(parts[1]) * 60.0 + float(parts[2])
    raise ValueError(f"unparsable ps CPU time: {text!r}")


def _sample_ps(pgid: int) -> float:
    """Group CPU seconds from ``ps``. This is the macOS sampler.

    Linux uses the /proc path instead. BSD ``ps`` has no ``times``
    column in seconds, so this reads the ``time`` column and parses
    its clock format. Raises on any real failure; the caller turns
    that into None, and the governor then fails loud.
    """
    out = subprocess.run(
        ["ps", "-axo", "pgid=,time="],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    total = 0.0
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2:
            try:
                if int(parts[0]) == pgid:
                    total += parse_ps_cpu_time(parts[1])
            except ValueError:
                continue
    return total


def sample_group_cpu_seconds(pgid: int) -> Optional[float]:
    """Total CPU seconds consumed by every process in the given process group."""
    try:
        if os.path.isdir("/proc"):
            return _sample_procfs(pgid)
        return _sample_ps(pgid)
    except (OSError, subprocess.CalledProcessError):
        return None


def govern(
    target_percent: float,
    *,
    ncpu: int,
    period: float,
    tick: float,
    is_alive: Callable[[], bool],
    stop: Callable[[], None],
    resume: Callable[[], None],
    sample: Callable[[], float],
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> None:
    """Duty-cycle a process group so its average CPU stays at or below target.

    ``target_percent`` is a percentage of total machine capacity (``ncpu`` cores).
    Each ``period`` wall-clock seconds the group may consume at most
    ``period * ncpu * target_percent / 100`` CPU seconds; once that quota is
    spent the group is stopped until the period ends. Sampling happens on
    ticks, so one period can overshoot its quota by up to one tick of burn.
    The overshoot is carried as debt into the next period, which then gets
    a smaller quota. The long-run average therefore stays at the target
    even when one period overshoots.
    """
    if not math.isfinite(target_percent) or not 0.0 < target_percent <= 100.0:
        raise ValueError("target_percent must be finite and in (0, 100]")
    if not math.isfinite(period) or not math.isfinite(tick) or period <= 0 or tick <= 0:
        raise ValueError("period and tick must be finite and positive")
    if tick > period:
        raise ValueError("tick must not exceed period")
    quota = period * ncpu * target_percent / 100.0
    debt = 0.0
    try:
        while is_alive():
            start = clock()
            base = sample()
            period_quota = quota - debt
            debt = 0.0
            stopped = False
            if period_quota <= 0.0:
                # A past overshoot used this whole period's quota.
                stop()
                stopped = True
                debt = -period_quota
                while clock() - start < period and is_alive():
                    sleep(tick)
            while clock() - start < period and is_alive():
                if stopped:
                    sleep(tick)
                    continue
                resume()
                sleep(tick)
                used = max(0.0, sample() - base)
                if used >= period_quota:
                    stop()
                    stopped = True
                    debt = used - period_quota
            if is_alive():
                resume()
    finally:
        # A governed group must never be left suspended, on any exit path:
        # normal end, workload exit, sampling error, or exception.
        try:
            resume()
        except Exception:
            pass
