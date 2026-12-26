# pocket-fleet

English | [简体中文](README.zh-CN.md)

Run coding agents from your phone. A small, always-on Mac receives your messages and dispatches the work; a Windows PC on the same network wakes up for GPU and other heavy jobs, then shuts down again.

```mermaid
flowchart LR
  phone["Phone<br/>Claude app or Antigravity app"] -->|vendor's remote control| hub
  subgraph hub["Hub: always-on Mac"]
    entry["Entry agent<br/>talks, decides, checks"] -->|agentctl run / send| cc["Claude Code<br/>long engineering work"]
    entry -->|agentctl, with a reason| codex["Codex<br/>metered, last resort"]
    cc -.->|report| entry
  end
  entry -->|pcctl| pc["Worker: Windows PC<br/>queue, GPU, WSL2"]
  cc -->|pcctl| pc
```

It is two command-line tools, a few shell scripts, and instructions ("skills") that teach agents to use them. There is no server of its own, no extra VPN and no runtime dependency beyond Python.

> **Status: alpha.** It was built for one person's machines and generalised for publication. Read [what we measured](docs/evaluation.md), including what went wrong, before relying on it.

## What it does

**`agentctl`** manages other agents as tasks.
- One writer per project: a second task in an occupied folder is refused or queued.
- `send` reaches a running Claude Code session, or continues it later. The context is never forked by accident.
- When a task ends, the report is pushed into the Antigravity conversation that asked for it. Elsewhere, `agentctl wait` blocks until it is done, so no model turns are spent polling.
- Metered agents need a stated reason and stop at a daily cost cap.

**`pcctl`** turns a Windows PC into a headless worker.
- Wake-on-LAN, leases, and shutdown when idle. A PC you switched on yourself is never shut down by a lease.
- Jobs and dependency graphs are queued on the PC by resource (`gpu`, `cpu`, `io`, `wsl`), so they survive a lost connection.
- `wait` returns early on error text, an idle GPU or stalled output. Every job records GPU, CPU, memory and power.
- File sync straight to NTFS or WSL2.

**`hub/`** keeps the phone entries alive with launchd. **`worker/`** has a Blender render pool that benchmarks the best worker count per scene.

## Requirements

| Machine | Needs |
|---|---|
| Phone | The Claude app or the Antigravity app, signed in to your account |
| Hub | macOS, Python 3.12+, [Claude Code](https://code.claude.com/docs) with a subscription. Optional: Antigravity CLI, Codex |
| Worker (optional) | Windows 10/11 with OpenSSH Server, wired to the same LAN. Optional: NVIDIA GPU, WSL2 |

## Quick start

```bash
git clone https://github.com/Cocororoo/pocket-fleet.git && cd pocket-fleet
pipx install .

mkdir -p ~/.config/pocket-fleet
cp examples/config.toml ~/.config/pocket-fleet/config.toml   # then edit it

agentctl doctor
pcctl doctor        # only with a worker PC
```

Dispatch something:

```bash
agentctl run cc -t "fix login" -d ~/code/my-app "The login test fails on CI. Find out why and fix it."
agentctl list
agentctl wait last
```

Use the PC:

```bash
pcctl acquire --reason "render"
pcctl dag submit examples/pipeline.json
pcctl wait --dag <dag_id>
pcctl release <lease_id>
```

The phone entries, the skills and the Windows side are covered in the [setup guide](docs/setup.md).

## Documentation

- [Setup](docs/setup.md): hub, phone, worker, scheduled jobs, removal
- [Architecture](docs/architecture.md): how the parts work and why
- [Evaluation](docs/evaluation.md): five days of real use, faults found, limits
- [Security](SECURITY.md): what you are trusting. **Agents run commands on the hub without asking you first**
- [Contributing](CONTRIBUTING.md) · [Changelog](CHANGELOG.md)

## License

[MIT](LICENSE). Not affiliated with Anthropic, Google, OpenAI or the Blender Foundation.
