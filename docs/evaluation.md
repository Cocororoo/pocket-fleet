# Evaluation

[简体中文](zh-CN/evaluation.md)

This is a review of the private setup that this project came from, based on its own logs and job records from 22 to 26 December 2026. It covers one user, three devices and five days. There is no comparison group, so it shows how the system behaved, not how much time it saved.

## Summary

- **The compute side works well.** It ran 216 jobs, mostly unattended, and GPU jobs kept the GPU busy.
- **Dispatching works, but there is little evidence.** Only three delegated tasks were on record. All three finished; none of their reports reached the user directly.
- **The weakest part is the network, and how the services reacted to it.** One morning outage caused more than 500 pointless restarts.

## Compute (`pcctl`)

| Measure | Result |
|---|---|
| Jobs recorded | 216, of which 41 were steps of dependency graphs |
| Ended with exit code 0 | 186 (86%) |
| Other endings | 12 errors, 10 terminated, 7 skipped because an earlier step failed, 1 unknown |
| Job time, last 200 jobs | 43.4 hours |
| GPU jobs of a minute or more | 45 |
| Share of time the GPU was busy, median | 97.6% |
| Average GPU load, median | 94.1% |
| Power draw against the card's limit, median | 59.3% |
| GPU jobs busy less than 70% of the time | 10 of 45 |

"Terminated" includes jobs stopped on purpose after a preview showed a problem, so it is not a failure rate.

## Dispatch (`agentctl`)

| Task | Ran for | Report reached a conversation after |
|---|---|---|
| Claude Code | 1 h 43 min | 2 h 11 min |
| Codex | 2 min 33 s | 8 h 50 min |
| Codex | 1 min 9 s | 8 h 3 min |

Each report arrived a few seconds after a scheduled job started. That was the cause; see fault 1.

## Faults found, and what changed here

**1. Scheduled runs swallowed task reports.** If a push failed, a hook delivered the report on the next turn of *any* conversation. The next turn was often a headless scheduled job that nobody reads. Now scheduled jobs run through `agentctl unattended`, which holds reports back until a person's next turn. A task that did not come from an Antigravity conversation no longer leaves a report pending.

**2. The phone service restarted 524 times in 2 h 17 min.** The proxy was down, so every TLS connection failed. The service checked only for a default route, started, failed and was restarted by launchd every 15 seconds or so. It now waits for a real HTTPS answer, with growing pauses.

**3. The watchdog made the outage worse.** Of its 17 restarts of the other phone entry, 14 fell in that same outage. A restart cannot repair a network. The watchdog now does nothing while the network is down.

**4. The "GPU underused" warning was mostly noise.** It fired on 27 of 45 jobs, 17 of which were busy at least 70% of the time. Ray tracing can keep a GPU fully loaded far below its power limit. Low power now counts only when the load is low too; on the same records that leaves 16 warnings.

**5. The cost cap had a gap.** `run` refused Codex when today's cost could not be read, but `send` treated an unreadable cost as zero. Both refuse now.

**6. A launch could run twice.** After a dropped connection the launch command was sent again, although the first one might have arrived. This was found by reading the code; it was never observed. A launch is no longer repeated.

The CPU figures in older records were also far too low, because a Windows counter (`LoadPercentage`) read 8–23% at a real load of about 60%. That had already been fixed in the private version, and CPU results are left out above.

## How this version was checked

- 48 automated tests with a fake `claude`, including faults 1, 4, 5 and 6.
- On a real PC: status, sync to Windows, a five-step graph across Windows and WSL2 with a deliberate failure, and a small Blender render through the pool.
- Hub scripts: run in a separate home folder, with a simulated outage.
- **Not checked on real machines:** Wake-on-LAN and shutdown in this version, launchd installation, and real Claude Code, Codex or Antigravity sessions with the changed code. The logic is carried over from the private version, except that the PC's on/off state is now read from its SSH server.

## Known limits

- The hub is a single point of failure. After a reboot with FileVault someone must sign in at the Mac.
- A Codex task cannot be steered in the middle of a turn, only afterwards.
- `agentctl history` and `agentctl phone` read files that Claude Code keeps for itself, and may break with a new version.
- Waking the PC works only while the hub is on the same local network.
- The cost cap needs CC Switch's database. Without it, every Codex task needs the user's consent.
