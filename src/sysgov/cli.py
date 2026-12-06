from __future__ import annotations

import argparse
import sys
from typing import List, Optional

from .cpu import cpu_count
from .memory import total_memory_bytes
from .runner import run_governed, watch_pid
from .units import format_bytes, parse_percent, parse_size


def _percent(text: str) -> float:
    try:
        return parse_percent(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def _size(text: str) -> int:
    try:
        return parse_size(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def _positive_float(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid number: {text!r}") from None
    if value <= 0:
        raise argparse.ArgumentTypeError(f"must be positive: {text!r}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sysgov",
        description=(
            "System Resource Governor: throttle CPU usage and memory allocation "
            "during local builds or heavy testing runs."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="run a command under CPU/memory governance")
    run.add_argument(
        "--cpu",
        type=_percent,
        default=None,
        metavar="PCT",
        help="max CPU as a percentage of total machine capacity (0-100, e.g. 40)",
    )
    run.add_argument(
        "--mem",
        type=_size,
        default=None,
        metavar="SIZE",
        help="max address space for the command and its children (e.g. 512M, 2G)",
    )
    run.add_argument("--period", type=_positive_float, default=0.2, help="control period in seconds")
    run.add_argument("--tick", type=_positive_float, default=0.05, help="sampling tick in seconds")
    run.add_argument("cmd", nargs=argparse.REMAINDER, help="command to run (after --)")

    watch = sub.add_parser("watch", help="throttle an already-running process until it exits")
    watch.add_argument("--pid", type=int, required=True, help="process id to govern")
    watch.add_argument(
        "--cpu",
        type=_percent,
        default=None,
        metavar="PCT",
        help="max CPU as a percentage of total machine capacity (0-100); defaults to 100 (no throttling)",
    )
    watch.add_argument("--period", type=_positive_float, default=0.2, help="control period in seconds")
    watch.add_argument("--tick", type=_positive_float, default=0.05, help="sampling tick in seconds")

    sub.add_parser("info", help="show detected CPU and memory capacity")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "run":
        if args.tick > args.period:
            parser.error("--tick must not exceed --period")
        cmd = list(args.cmd)
        if cmd and cmd[0] == "--":
            cmd = cmd[1:]
        if not cmd:
            parser.error("run requires a command, e.g. sysgov run --cpu 40 -- make test")
        try:
            return run_governed(
                cmd,
                cpu_percent=args.cpu,
                mem_bytes=args.mem,
                period=args.period,
                tick=args.tick,
            )
        except FileNotFoundError as exc:
            print(f"sysgov: {exc}", file=sys.stderr)
            return 127
        except PermissionError as exc:
            print(f"sysgov: {exc}", file=sys.stderr)
            return 126
        except OSError as exc:
            print(f"sysgov: {exc}", file=sys.stderr)
            return 126

    if args.command == "watch":
        if args.tick > args.period:
            parser.error("--tick must not exceed --period")
        try:
            return watch_pid(args.pid, cpu_percent=args.cpu if args.cpu is not None else 100.0, period=args.period, tick=args.tick)
        except ValueError as exc:
            print(f"sysgov: {exc}", file=sys.stderr)
            return 2

    if args.command == "info":
        mem = total_memory_bytes()
        print(f"cpus: {cpu_count()}")
        print(f"memory: {format_bytes(mem) if mem is not None else 'unknown'}")
        return 0

    parser.error(f"unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
