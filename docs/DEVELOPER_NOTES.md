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
  - Memory: set by an exec wrapper, `sysgov/_execwrap.py`, launched
    through `sysgov/memory.py:spawn_with_memory_limit`. Round 2 set
    the limit in a `preexec_fn`; round 3 replaced that design (see
    the round-3 section below). `memory_limit_preexec` stays for API
    compatibility only. The limit is per-process and
    inherited at fork. It is not resident-set size and not a group budget.
    The rlimit depends on the platform
    (`sysgov/memory.py:memory_limit_specs`): Linux uses `RLIMIT_AS`
    (virtual address space). Darwin uses `RLIMIT_DATA` (data segment),
    required, plus `RLIMIT_RSS` only where the system accepts it — a
    small `RLIMIT_AS` cannot start a normal framework process on macOS.
    Every constant is resolved by name through `getattr` in
    `memory._constant`; a missing optional constant is skipped, a
    missing required one raises a clear platform error in the parent.
    `sysgov/platform.py:memory_capability` names the kind per platform,
    and the CLI JSON/info output uses it, so reports stay truthful.
  - Memory probe: `run_governed` calls
    `sysgov/memory.py:check_memory_limit` before launch. The probe runs
    a trivial child under the same cap, through the same exec wrapper
    as a real launch. A rejected cap raises
    `GovernorError` with a clear message before the workload starts.
    The workload never runs unlimited instead.
  - CPU sampling: Linux sums `/proc/<pid>/stat` for the group. macOS
    has no /proc; `sysgov/cpu.py:_sample_ps` runs `ps -axo pgid=,time=`
    and sums the rows for the group. BSD `ps` prints CPU time as a
    clock value, so `parse_ps_cpu_time` handles
    `[[days-]hours:]minutes:seconds[.fraction]`. The old sampler used a
    Linux-only `times` column, returned None on macOS, and the governor
    then stopped the workload. A sampler failure still returns None and
    still stops the workload — that fail-loud path stays.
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
  - macOS token: `ps -p <pid> -o lstart=`, kept as an opaque string
    and normalized by `runner.normalize_start_token` (round 3; see
    below). It is never parsed into a number.
  - `watch_pid` re-checks identity while watching through
    `runner._identity_status`, which returns `alive`, `gone`,
    `changed`, or `unverifiable`. A mismatch ends the watch, resumes
    the group, and raises `GovernorError`. A token read failure is
    `unverifiable`, with its own honest error. It is never treated
    as a changed token and never folded into a fake token value.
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
  - `memory` record: `{requested_bytes, effective_bytes, kind,
    resource, physical_ram: false, combined_child_budget: false}`.
    `kind`/`resource` come from `memory_capability()`: Linux reports
    `per_process_virtual_address_space` / `RLIMIT_AS`; macOS reports
    `per_process_data_segment` / `RLIMIT_DATA`.
  - Keys are sorted. One record is printed per invocation.
- Validation: `runner.validate_limits` checks finiteness and range for
  API callers. The CLI type functions check the same rules for text
  input, including `--period` and `--tick`. `units.parse_size` and
  `units.parse_percent` reject NaN and infinity. `parse_size` also
  rejects a result below one byte.

## Round 3 — macOS CI faults and one Ubuntu timing fault

CI on the round-2 head failed both macOS jobs on the memory tests
and the watch tests, and Ubuntu 3.9 failed the CPU timing test.
Root causes and fixes:

- Memory (suspect (b), tuple semantics, with the preexec layer as
  the hiding place): the child-side apply set
  `RLIMIT_DATA` to `(limit, limit)` on Darwin. Darwin refuses to
  lower the `RLIMIT_DATA` hard limit below the address space the
  process already holds and answers EINVAL; Python raises that as
  ValueError. The constants themselves exist on Darwin and were
  already `getattr`-guarded, so suspect (a) was not the cause. The
  ValueError died inside `preexec_fn`, and CPython reported only
  "Exception occurred in preexec_fn", so the real fault stayed
  invisible for two rounds. Fixes:
  - `memory.plan_rlimit_values` plans the pair per platform. The
    soft limit is always the cap; that is the value the kernel
    enforces. Linux also lowers the hard limit to the cap. Darwin
    keeps the current hard limit (raising it to the cap only when
    the current hard limit is finite and below the cap).
  - The apply step no longer runs in `preexec_fn`.
    `sysgov/_execwrap.py` is a small intermediate process: it calls
    `memory.apply_memory_limit` in normal code, writes one encoded
    error record (`memory.format_wrapper_error`) to a pipe on
    failure and exits, and on success marks the pipe close-on-exec
    and `os.execvp`s the target. The parent
    (`memory.spawn_with_memory_limit`) reads the pipe: end-of-file
    means the target started under the cap; a record raises
    `MemoryLimitApplyError` with the real type and message, or the
    matching OSError for an exec failure. The target keeps the
    wrapper's PID, process group, argv, and exit status.
- Watch identity: the recheck could read the Darwin token as
  unusable and the watch then reported a changed identity for a
  process that had not changed, and signal warnings (EPERM) fired
  into the watch loop. Fixes:
  - The Darwin token is the normalized `lstart` string itself,
    compared by equality. A failed token read is a distinct
    `unverifiable` state with its own error text.
  - `_pid_alive` on the no-/proc path reads the `ps` state and
    treats a zombie as dead. A zombie still answers `kill(pid, 0)`,
    so the old probe called a finished watched process alive and
    the identity check then failed on it.
  - Watch-mode signals go through `runner._signal_group_guarded`:
    the group is signalled only while the target leads it. A
    leaderless group gets at most a probed SIGCONT, so leftover
    members are not left suspended and foreign groups are never
    signalled. Signal faults no longer corrupt the identity check.
- Ubuntu timing: `test_cpu_limit_slows_busy_loop` measured a ratio
  of about 1.34 against the 1.4 bound on a loaded runner; the
  throttle itself worked. The test now uses a larger fixed-work
  burner and a 0.5 s governor period, so the ratio rests on many
  more governed periods. The 1.4 slowdown assertion is unchanged.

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
