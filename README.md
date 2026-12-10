# sys-resource-gov

**System Resource Governor** — throttles CPU usage and memory allocation during
local builds or heavy testing runs to keep background system performance smooth.

**On this page:** [Start here](#start-here) · [Guide](#help-and-reference)

## Start here

`sysgov` wraps a command (or an already-running process) and enforces two kinds
of limits while it runs:

- **CPU** — a duty-cycle governor keeps the workload's average CPU usage at or
  below a chosen percentage of total machine capacity by pausing (`SIGSTOP`) and
  resuming (`SIGCONT`) the whole process group.
- **Memory** — the command and all its children get a hard address-space cap
  (`RLIMIT_AS`), so a runaway test or compiler fails fast instead of swapping
  the machine.

## Install

```sh
pip install .
```

Requires Python 3.9+. Works on Linux (via `/proc`) and macOS (via `ps`).

## Help and reference

<details>
<summary>Usage and troubleshooting</summary>

## Usage

Run a build or test suite capped at 40% of total CPU and 2 GiB of memory:

```sh
sysgov run --cpu 40 --mem 2G -- make test
```

Run with only a CPU cap:

```sh
sysgov run --cpu 25 -- pytest -x
```

Throttle a process that is already running (CPU only — memory limits cannot be
applied retroactively, use `run` for that). `watch` pauses and resumes the
entire process group containing the PID; avoid targeting your own process group
or an interactive shell, since the whole group may freeze:

```sh
sysgov watch --pid 4123 --cpu 30
```

Show detected capacity:

```sh
sysgov info
```

### Options

| Command | Option | Meaning |
| --- | --- | --- |
| `run` | `--cpu PCT` | Max CPU as a percentage of total machine capacity, `0 < PCT <= 100` |
| `run` | `--mem SIZE` | Max address space for the command and its children, e.g. `512M`, `2G`, `1.5G` |
| `run` / `watch` | `--period SEC` | Governor control period (default `0.2`) |
| `run` / `watch` | `--tick SEC` | CPU sampling tick (default `0.05`) |
| `watch` | `--pid PID` | Process id to govern until it exits |

`run` exits with the wrapped command's exit code and forwards `SIGINT` /
`SIGTERM` / `SIGHUP` to the command's process group.

## How it works

- The wrapped command is started in its own session/process group, so the
  governor can address the command and every subprocess it spawns.
- Each control period the governor samples the group's cumulative CPU time
  (from `/proc/<pid>/stat` on Linux, `ps` elsewhere). When the group has
  consumed its quota for the period — `period * cpus * PCT / 100` CPU seconds —
  it is stopped until the period ends.
- `--mem` is applied with `resource.setrlimit(RLIMIT_AS)` in the child before
  `exec`, so the cap is inherited by the whole build tree.

## License

MIT — see [LICENSE](LICENSE).

</details>

<details>
<summary>Build, tests and automation</summary>

## Development

```sh
pip install -e .
python -m pytest
```

</details>
