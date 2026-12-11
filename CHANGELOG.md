# Changelog

## Unreleased

- sysgov now sets the memory cap in a small launcher process.
- The launcher sets the cap before it starts the command.
- A cap fault now shows the real error text.
- The error no longer hides the fault.
- macOS now keeps the system hard limit for the data segment.
- The soft limit still sets the cap.
- The cap still applies on macOS.
- sysgov now treats the macOS start time as plain text.
- A failed start-time read now reports a check failure.
- The report no longer claims a false identity change.
- A finished process now counts as finished on macOS.
- Watch mode now signals only the group the target leads.
- The CPU timing test now uses more work.
- The test result is now stable on busy machines.

- sysgov now samples CPU use on macOS.
- The macOS sampler reads `ps` output.
- The CPU limit now works on macOS.
- sysgov now caps the data segment on macOS.
- macOS uses `RLIMIT_DATA` for the memory cap.
- Linux still uses `RLIMIT_AS` for the memory cap.
- The report names the cap kind for the platform in use.
- sysgov now tests a memory cap before it starts the workload.
- A cap that the platform rejects stops the run.
- The error names the cap and the platform fault.
- The workload never runs with no limit.
- The tests now find `true` and `false` on both platforms.

- sysgov now reports the real limit kind.
- CPU is an average throttle.
- CPU is not a hard cap.
- Memory is a per-process virtual address-space cap.
- Memory is not a physical RAM cap.
- Memory is not one combined child budget.
- sysgov now prints the effective limit in JSON mode.
- sysgov now has a `--json` flag on `run`, `watch`, and `info`.
- Child output stays off stdout in JSON mode.
- sysgov now stops the workload when CPU sampling fails.
- sysgov does not run a workload with no limit after a control failure.
- sysgov now rejects invalid limits before launch.
- sysgov now rejects non-finite limits before launch.
- sysgov now checks the process identity before it watches a process.
- sysgov now checks the identity again during the watch.
- A reused PID now stops the watch.
- sysgov now resumes a watched group on every exit path.
- An interrupt does not leave a watched workload suspended.
- sysgov now prints a clear message on an unsupported platform.
- The message names the action to take.
- Native Windows stays unsupported.
- WSL governs Linux workloads only.
- The docs now state the tested platforms.
- The docs now state the real limitations.
- CI now runs on macOS too.
