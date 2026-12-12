# System Resource Governor roadmap

[Latest release](https://github.com/SeanShaffer88/sys-resource-gov/releases/tag/v0.4.0) · [Platform limits](README.md#platforms)

Sysgov throttles average CPU use, not peak use. It can cap per-process memory on Linux. It refuses memory-capped runs on macOS and does not govern native Windows processes.

## Next

1. Check CPU limits against real builds on Linux and macOS. Record the workload, sample length, CPU use, and time to finish.
2. Verify that canceling watch mode resumes the original process and never signals a process that reused its ID.
3. Keep the command-line output clear about requested and effective limits. Continue to refuse unsupported limits before launching the command.
