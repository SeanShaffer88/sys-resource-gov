# Developer Notes — dependable limits

Technical notes for this change set. The user-facing changelog is
`CHANGELOG.md`. This file is not the changelog.

## Design

- `sysgov/platform.py` is new. It owns platform detection, the
  unsupported-platform message, and the stable capabilities record.
  `ensure_supported()` raises `UnsupportedPlatformError`. The CLI turns
  that into exit code 2 with a stderr message. No traceback is shown.
- `sysgov/memory.py` guards the `resource` import. A non-POSIX platform
  no longer fails at import time in the CLI path.
- Limit semantics:
  - CPU: duty-cycle average via SIGSTOP/SIGCONT in `sysgov/cpu.py:govern`.
    Quota per period is `period * ncpu * percent / 100` CPU seconds.
    Overshoot inside one period is bounded by roughly one tick of burn.
  - Memory: `RLIMIT_AS`, set in a preexec function in
    `sysgov/memory.py:memory_limit_preexec`. The limit is per-process and
    inherited at fork. It is not resident-set size and not a group budget.
- Governor failure handling:
  - `sysgov/runner.py:_govern_group` converts a `None` sample into
    `GovernorError` and stores thread errors for the owner thread.
  - `run_governed` polls the child. On a governor error it resumes the
    group, sends SIGTERM, waits, then sends SIGKILL. It then raises
    `GovernorError`. The CLI maps that to exit code 126 and, in JSON
    mode, to `status: governor_failed`.
  - `cpu.govern` resumes in a `finally` block. `_govern_group` and both
    public entry points also send SIGCONT in their `finally` blocks.
    Resume is idempotent and harmless for a dead group.
- Process identity:
  - `process_identity(pid)` returns `(pgid, start_token)`.
  - Linux token: `/proc/<pid>/stat` field 22 (starttime).
  - macOS token: `ps -p <pid> -o lstart=`.
  - `watch_pid` re-checks pgid and token while watching. A mismatch sets
    the identity-lost path. The watch ends, the group is resumed, and a
    `GovernorError` is raised.
  - The caller's group check stays. A self-PID check was added.
- Signal handling in `run_governed`: the forwarding handler sends the
  signal, then SIGCONT. A stopped group does not act on a pending
  SIGTERM until it is resumed.
- JSON contract:
  - `info --json`: `{capabilities, cpus, memory_bytes}`.
  - `run --json`: `{command, status, exit_code, cpu, memory}`.
    Child stdout and stderr are both redirected to stderr.
  - `watch --json`: `{pid, status, exit_code, cpu}`.
  - `cpu` record: `{requested_percent, effective_percent, kind:
    average_throttle, hard_cap: false}`.
  - `memory` record: `{requested_bytes, effective_bytes, kind:
    per_process_virtual_address_space, resource: RLIMIT_AS,
    physical_ram: false, combined_child_budget: false}`.
  - Keys are sorted. One record is printed per invocation.
- Validation: `runner.validate_limits` checks finiteness and range for
  API callers. The CLI type functions check the same rules for text
  input, including `--period` and `--tick`. `units.parse_size` and
  `units.parse_percent` reject NaN and infinity. `parse_size` also
  rejects a result below one byte.

## Verification notes

- Baseline gate on live `main` showed one load-sensitive failure in
  `test_cpu_limit_slows_busy_loop` on this shared VM. The same test
  passed in the post-change gate. Treat single-run throttle timing on a
  shared VM as load-sensitive.
- macOS: no local run was possible on this Linux VM. The POSIX paths are
  shared. CI now has macOS jobs. Label macOS Unverified until a CI run
  on this branch is seen.
- Fixture proof on this VM: a fixed-work burner reported its own CPU
  seconds and wall seconds. At `--cpu 10` it used about 10% of the
  visible 4-CPU capacity. At `--cpu 20` it used about 18% with no
  throttling, which is correct: it was already under target. Host
  contention lowers the burn rate a single thread can reach. Judge the
  average against visible capacity, not against one core.
- Known gap: a workload that calls `setsid` or `setpgid` to leave its
  group leaves the governor's reach. This is stated in the README.
