# sys-resource-gov

**System Resource Governor** — `sysgov` keeps a build or test run from
taking the whole machine. It throttles average CPU use and caps
per-process memory while a command runs.

## Quick start

```sh
pip install .
sysgov run --cpu 40 --mem 2G -- make test
```

Run one command with a CPU limit only:

```sh
sysgov run --cpu 25 -- pytest -x
```

Throttle a process that already runs:

```sh
sysgov watch --pid 4123 --cpu 30
```

Show machine capacity and the real limit kinds:

```sh
sysgov info
sysgov info --json
```

## What the limits mean

- **CPU is an average throttle. It is not a hard cap.**
  The governor samples the process group in each control period.
  The group may use its CPU quota for that period.
  The governor then pauses the group with `SIGSTOP`.
  It resumes the group with `SIGCONT` at the period end.
  Short bursts can pass the target inside one period.
  The average over many periods stays at or near the target.
  The tolerance depends on the period and tick.
  Short periods give a tighter average.
  Measure the average as CPU seconds used, divided by wall seconds,
  divided by the CPU count from `sysgov info`.
  On a shared or busy host, a workload that stays under the target
  needs no pause. The governor adds no pause in that case.
- **Memory is a per-process cap. The kind depends on the platform.**
  On Linux, `run --mem` sets `RLIMIT_AS` in the launched process.
  The cap is a virtual address-space cap.
  Each child gets the same cap.
  The cap is not a physical RAM cap.
  The cap is not one combined budget for all children.
  sysgov tests the cap before it starts the workload.
  A cap that the platform rejects stops the run with a clear error.
  The workload never runs with no limit.
- **Memory caps are not supported on macOS.**
  The macOS kernel refuses every rlimit form for a memory cap.
  `RLIMIT_DATA`, `RLIMIT_RSS`, and `RLIMIT_AS` fail with EINVAL,
  or a form is set but does not hold.
  sysgov tries each form in that order before it gives the result.
  On macOS, `run --mem` fails before launch with a clear error.
  The error names macOS, each attempt, and the EINVAL result.
  The workload does not run.
  CPU throttling, `watch`, and `info` work on macOS.
  `sysgov info` reports memory cap support as false on macOS.
  It gives the reason.
  Linux memory caps work.
- **The effective cap can differ from the requested cap.**
  sysgov tries more than one way to set the cap.
  The first way the system accepts wins.
  On Linux, the system can clamp the cap to a lower hard limit.
  The effective cap is then that lower value.
  `run --json` reports both values.
  The record holds `requested_bytes` and `effective_bytes`.
  The record sets `effective_differs` when the two values differ.
- **The reported limit is the effective limit.**
  `info --json` reports the capability kinds.
  `run --json` and `watch --json` report the requested and effective limits.
- **A failed control stops the workload.**
  sysgov does not keep a workload running with no limit.
  A sampling failure stops the workload.
  sysgov then reports the failure and exits with a failure code.

## JSON for scripts

`--json` prints one JSON record on stdout.
Child output goes to stderr in JSON mode.
Scripts can parse stdout without child text mixed in.

```sh
sysgov run --json --cpu 40 --mem 2G -- make test
sysgov watch --json --pid 4123 --cpu 30
sysgov info --json
```

`run` keeps the child exit code in normal mode.
In JSON mode the record also carries that code in `exit_code`.
Argument boundaries are kept. sysgov passes argv to the OS as-is.
No shell splits the command.

## Watch safety

- sysgov checks the process identity before it sends any signal.
  It stores the process start time.
  It checks the identity again while it watches.
  A reused PID stops the watch.
- sysgov refuses to govern its own process group.
- sysgov refuses to govern itself.
- A released group is always resumed.
  Normal end, error, and interrupt paths all send `SIGCONT`.
  An interrupted watch never leaves a workload suspended by sysgov.
- `watch` cannot set a memory limit.
  Memory limits must be set at launch. Use `run` for that.

## Platforms

| Platform | Status |
| --- | --- |
| Linux | Tested |
| macOS | CPU throttle, `watch`, and `info` are supported. Memory caps are not supported: the OS refuses every rlimit form. CI runs on macOS. Local macOS run is not part of this change set. |
| Windows native | Not supported |
| WSL2 | Supported for Linux workloads only. It does not govern native Windows processes. |

On an unsupported platform, sysgov prints a clear action message.
It does not print an import traceback.
There is no native Windows backend.

## Install

```sh
pip install .
```

Python 3.9 or newer is required.

## Real limitations

- The CPU throttle needs permission to signal the target group.
  Another user's processes cannot be governed.
- The governor needs CPU sampling.
  Linux reads `/proc`. macOS reads `ps`.
  If sampling fails, the workload stops and sysgov reports the failure.
- A process can leave its process group.
  A process that leaves the group leaves the governor's reach.
- On Linux, `RLIMIT_AS` can fail a program that reserves large virtual
  space but uses little RAM. Set the cap with care for such programs.
- On macOS, memory caps are not supported.
  The kernel refuses `RLIMIT_DATA`, `RLIMIT_RSS`, and `RLIMIT_AS`
  with EINVAL, or a form is set but does not hold.
  `run --mem` fails before launch on macOS.
  The workload never runs with no cap.
  Use a Linux host or a Linux VM for memory-capped runs.

## License

MIT — see [LICENSE](LICENSE).

## Development

```sh
pip install -e .
python -m pytest
```
