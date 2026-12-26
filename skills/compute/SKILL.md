---
name: fleet-compute
description: >-
  Run GPU, CUDA, rendering, video encoding, high-memory, many-core, Docker or Windows-only work on the
  Windows PC via `pcctl`. Use whenever the hub is short of memory or the PC does the job much better.
---

# Compute on the worker PC (`pcctl`)

1. **You plan and judge; the PC queues and grinds.** Submit the whole pipeline once, then block on one `pcctl wait` started as a background command. Never guess a duration and never loop over `pcctl job`: it is easy to miss a final state (`finished`, `dependency_failed`, `cancelled`, `exited_unknown`).
2. **Keep data where it is computed.** Windows tools read NTFS paths (`--target win`); Linux tools read the WSL file system (`--target wsl`), never `/mnt/<drive>`. Copy once between them as a step of its own.
3. **Overlap stages, not GPU jobs.** Groups limit what runs together (`gpu`, `cpu`, `io`, `wsl`; see `pcctl groups`).
4. **Measure before a long run.** Smoke-test three frames, benchmark the worker count for that scene, and settle look and motion in cheap previews first.
5. **Read the telemetry that `wait` returns.** Busy below 70% means a CPU-bound stage, uncached simulation or too few workers. `cpu_avg_pct` covers all threads: one full thread out of 16 shows as 6%.

```bash
pcctl acquire --reason "short description" --ttl 90     # wakes the PC; keep lease_id
pcctl sync push --incremental ./project 'D:\work\project'
pcctl dag submit pipeline.json                          # see examples/pipeline.json
pcctl wait --dag <dag_id> --max-wait 3600               # as a background command
pcctl sync pull --no-compress ./out 'D:\work\project\out.mp4'
pcctl release <lease_id>                                # shuts the PC down only if pcctl woke it
```

`wait` exit codes: 0 all succeeded, 1 a job failed, 2 error text in the log, 3 GPU idle for too long, 4 no new output files, 124 time limit.

If `acquire` answers `protected_processes_active`, do not compete with them unless the user agrees (`--ignore-protected`). Use `pcctl run` only for commands under a minute; it keeps no record and dies with the connection.
