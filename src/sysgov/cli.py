from __future__ import annotations

import argparse
import json
import math
import sys
from typing import List, Optional

from .cpu import cpu_count
from .memory import total_memory_bytes
from .platform import UnsupportedPlatformError, capabilities, ensure_supported, memory_capability
from .runner import GovernorError, run_governed, watch_pid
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
    if not math.isfinite(value):
        raise argparse.ArgumentTypeError(f"must be finite: {text!r}")
    if value <= 0:
        raise argparse.ArgumentTypeError(f"must be positive: {text!r}")
    return value


def _pid(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid pid: {text!r}") from None
    if value <= 0:
        raise argparse.ArgumentTypeError(f"pid must be positive: {text!r}")
    return value


def _cpu_record(percent: Optional[float]) -> Optional[dict]:
    if percent is None:
        return None
    return {
        "requested_percent": percent,
        "effective_percent": percent,
        "kind": "average_throttle",
        "hard_cap": False,
    }


def _mem_record(
    mem_bytes: Optional[int], applied: Optional[dict] = None
) -> Optional[dict]:
    if mem_bytes is None:
        return None
    cap = memory_capability()
    effective: Optional[int] = mem_bytes
    resource = cap["resource"]
    record = {
        "requested_bytes": mem_bytes,
        "kind": cap["kind"],
        "resource": resource,
        "physical_ram": False,
        "combined_child_budget": False,
    }
    if applied:
        if isinstance(applied.get("effective_bytes"), int):
            effective = applied["effective_bytes"]
        if applied.get("resource"):
            resource = applied["resource"]
            record["resource"] = resource
        record["supported"] = True
    elif cap.get("supported") is False:
        # No cap applied: the platform refuses every form. Report
        # no effective cap, not the requested value dressed as one.
        effective = None
        record["supported"] = False
        record["reason"] = cap.get("reason")
    record["effective_bytes"] = effective
    record["effective_differs"] = effective is not None and effective != mem_bytes
    return record


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sysgov",
        description=(
            "System Resource Governor: throttle average CPU use and cap "
            "per-process memory during local builds or heavy test runs. "
            "The memory cap kind depends on the platform; run "
            "`sysgov info` to see the kind this platform applies. "
            "Linux and macOS only."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="run a command under CPU/memory governance")
    run.add_argument(
        "--cpu",
        type=_percent,
        default=None,
        metavar="PCT",
        help="average CPU cap as a percentage of total machine capacity (0-100, e.g. 40); an average throttle, not a hard cap",
    )
    run.add_argument(
        "--mem",
        type=_size,
        default=None,
        metavar="SIZE",
        help="per-process memory cap for the command, inherited by its children (e.g. 512M, 2G); virtual address space on Linux; not supported on macOS, where the run fails before launch; not a physical RAM cap",
    )
    run.add_argument("--period", type=_positive_float, default=0.2, help="control period in seconds")
    run.add_argument("--tick", type=_positive_float, default=0.05, help="sampling tick in seconds")
    run.add_argument(
        "--json",
        action="store_true",
        help="print one JSON outcome record on stdout; the command's own output goes to stderr",
    )
    run.add_argument("cmd", nargs=argparse.REMAINDER, help="command to run (after --)")

    watch = sub.add_parser("watch", help="throttle an already-running process until it exits")
    watch.add_argument("--pid", type=_pid, required=True, help="process id to govern")
    watch.add_argument(
        "--cpu",
        type=_percent,
        default=None,
        metavar="PCT",
        help="average CPU cap as a percentage of total machine capacity (0-100); defaults to 100 (no throttling)",
    )
    watch.add_argument("--period", type=_positive_float, default=0.2, help="control period in seconds")
    watch.add_argument("--tick", type=_positive_float, default=0.05, help="sampling tick in seconds")
    watch.add_argument(
        "--json",
        action="store_true",
        help="print one JSON outcome record on stdout when watching ends",
    )

    info = sub.add_parser("info", help="show detected CPU and memory capacity")
    info.add_argument("--json", action="store_true", help="print capabilities and capacity as JSON")
    return parser


def _emit_json(record: dict) -> None:
    print(json.dumps(record, sort_keys=True))


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "info":
        caps = capabilities()
        if args.json:
            mem = total_memory_bytes() if caps["supported"] else None
            _emit_json(
                {
                    "capabilities": caps,
                    "cpus": cpu_count() if caps["supported"] else None,
                    "memory_bytes": mem,
                }
            )
            return 0
        try:
            ensure_supported()
        except UnsupportedPlatformError as exc:
            print(f"sysgov: {exc}", file=sys.stderr)
            return 2
        mem = total_memory_bytes()
        print(f"platform: {caps['platform']}")
        print(f"cpus: {cpu_count()}")
        print(f"memory: {format_bytes(mem) if mem is not None else 'unknown'}")
        print("cpu limit: average throttle over each control period; not a hard cap")
        cap = caps["memory"]
        if cap.get("supported") is False:
            print("memory limit: not supported on macOS")
            print(f"reason: {cap.get('reason')}")
            return 0
        label = {
            "per_process_data_segment": "per-process data segment",
            "per_process_resident_set": "per-process resident set",
        }.get(cap["kind"], "per-process virtual address space")
        print(
            f"memory limit: {label} ({cap['resource']}); "
            "not physical RAM; not one combined budget for all children"
        )
        return 0

    try:
        ensure_supported()
    except UnsupportedPlatformError as exc:
        if getattr(args, "json", False):
            _emit_json({"status": "unsupported_platform", "error": str(exc)})
        print(f"sysgov: {exc}", file=sys.stderr)
        return 2

    if args.command == "run":
        if args.tick > args.period:
            parser.error("--tick must not exceed --period")
        cmd = list(args.cmd)
        if cmd and cmd[0] == "--":
            cmd = cmd[1:]
        if not cmd:
            parser.error("run requires a command, e.g. sysgov run --cpu 40 -- make test")
        applied: dict = {}
        try:
            rc = run_governed(
                cmd,
                cpu_percent=args.cpu,
                mem_bytes=args.mem,
                period=args.period,
                tick=args.tick,
                child_stdout=sys.stderr if args.json else None,
                child_stderr=sys.stderr if args.json else None,
                applied_out=applied,
            )
        except GovernorError as exc:
            if args.json:
                _emit_json(
                    {
                        "command": cmd,
                        "status": "governor_failed",
                        "error": str(exc),
                        "cpu": _cpu_record(args.cpu),
                        "memory": _mem_record(args.mem, applied),
                    }
                )
            print(f"sysgov: {exc}", file=sys.stderr)
            return 126
        except KeyboardInterrupt:
            return 130
        except FileNotFoundError as exc:
            if args.json:
                _emit_json({"command": cmd, "status": "launch_failed", "error": str(exc)})
            print(f"sysgov: {exc}", file=sys.stderr)
            return 127
        except PermissionError as exc:
            if args.json:
                _emit_json({"command": cmd, "status": "launch_failed", "error": str(exc)})
            print(f"sysgov: {exc}", file=sys.stderr)
            return 126
        except (OSError, ValueError) as exc:
            if args.json:
                _emit_json({"command": cmd, "status": "launch_failed", "error": str(exc)})
            print(f"sysgov: {exc}", file=sys.stderr)
            return 126
        if args.json:
            _emit_json(
                {
                    "command": cmd,
                    "status": "completed",
                    "exit_code": rc,
                    "cpu": _cpu_record(args.cpu),
                    "memory": _mem_record(args.mem, applied),
                }
            )
        return rc

    if args.command == "watch":
        if args.tick > args.period:
            parser.error("--tick must not exceed --period")
        percent = args.cpu if args.cpu is not None else 100.0
        try:
            rc = watch_pid(args.pid, cpu_percent=percent, period=args.period, tick=args.tick)
        except GovernorError as exc:
            if args.json:
                _emit_json({"pid": args.pid, "status": "governor_failed", "error": str(exc), "cpu": _cpu_record(percent)})
            print(f"sysgov: {exc}", file=sys.stderr)
            return 126
        except KeyboardInterrupt:
            return 130
        except ValueError as exc:
            if args.json:
                _emit_json({"pid": args.pid, "status": "error", "error": str(exc)})
            print(f"sysgov: {exc}", file=sys.stderr)
            return 2
        if args.json:
            _emit_json({"pid": args.pid, "status": "exited", "exit_code": rc, "cpu": _cpu_record(percent)})
        return rc

    parser.error(f"unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
