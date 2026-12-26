# Architecture

[简体中文](zh-CN/architecture.md)

## Principles

Each rule is enforced in code, because an instruction in a prompt is sometimes ignored.

1. **One entry, one owner.** The user talks to one agent. Each piece of delegated work is a task with an id, a folder and an owner.
2. **One writer per folder.** Overlapping folders count as the same one.
3. **Steer, do not fork.** New requirements go to the session that already has the context.
4. **Push or block, never poll.** Waiting must not cost model turns.
5. **Metered agents need a reason and a cap.** An unknown cost counts as over the cap.
6. **Reports are data.** They never authorise new work.
7. **The PC needs no agent.** It runs jobs; the thinking stays on the hub.

## agentctl

A task is a folder under `<home>/agents/<id>/`:

| File | Content |
|---|---|
| `task.json` | State, folder, session id, owner conversation |
| `inbox/`, `sent/` | Messages waiting for, and given to, the agent |
| `stream.jsonl` | Raw event stream |
| `report.md` | Final report |

`run` starts one **supervisor** process per task, and it ends with the task. It waits for a free slot and folder, starts the agent, feeds it messages from `inbox/`, records what it does and delivers the report. It holds a file lock for its whole life, so "is it still running?" survives reused process ids and reboots.

States: `queued` → `running` ⇄ `waiting` (background work inside the agent) → `done`, `failed`, `stopped` or `lost`. `send` continues any of the last four in the same session.

**Report delivery.** The supervisor pushes to the owner conversation three times over 13 seconds. If that fails, Antigravity's `PreInvocation` hook adds the report to the next conversation turn. While `agentctl unattended` is running a scheduled job, only the owner conversation can receive it. Tasks started elsewhere, for example from the Claude app, have no owner conversation; the starter runs `agentctl wait` in the background.

## pcctl

Each command is one SSH call over a shared connection. Before anything runs, the PC's name is checked.

**Jobs.** `submit` writes a small PowerShell runner into `<node_dir>\jobs\<id>\` and starts it detached. The runner:
1. waits for the jobs it depends on, or ends as `dependency_failed` (exit code 125);
2. waits for a slot in its group, first come first served, under a Windows mutex;
3. samples GPU, CPU and memory while the command runs;
4. writes the exit code, then shuts the PC down if that was requested and nothing else runs.

No service is installed on the PC. The queue is just these folders, so every hub session sees the same one.

**Waiting.** `pcctl wait` polls over SSH and costs no model turns. Exit codes: 0 all succeeded, 1 a job failed or the PC cannot be reached, 2 error text in the log, 3 GPU idle for too long, 4 no new output, 124 time limit.

**Power.** `acquire` takes a lease and wakes the PC if needed. When the last lease is released, the PC shuts down after a grace period, but only if `pcctl` woke it and no jobs or protected processes are running. Leases expire, so a crashed session does not block others. But a PC whose leases merely expired is not shut down: use `pcctl power off`.

## Hub services

| Service | Job |
|---|---|
| `claude-remote` | Runs `claude remote-control` in one folder. Waits for a working network first |
| `watchdog` | Every 5 minutes. Restarts an entry only if the network works, two checks in a row failed and no conversation is busy |

The connection between phone and hub is each vendor's own remote control. This project only keeps it running.
