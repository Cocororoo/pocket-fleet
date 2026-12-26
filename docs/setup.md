# Setup

[简体中文](zh-CN/setup.md)

Do the parts in order. Each one is useful without the next.

## 1. Hub

```bash
pipx install .                       # from the cloned repository
mkdir -p ~/.config/pocket-fleet
cp examples/config.toml ~/.config/pocket-fleet/config.toml
agentctl doctor
```

Sign in to Claude Code first (`claude`, then `/login`). If you have no PC, delete the `[worker]` sections from the config file.

Keep the Mac awake on AC power, and let it be woken over the network:

```bash
sudo pmset -c sleep 0 standby 0 tcpkeepalive 1 womp 1
```

## 2. Phone, through the Claude app

```bash
mkdir ~/fleet
cp -R examples/phone-folder/. ~/fleet/
cd ~/fleet && claude                 # accept the trust question once, then leave
```

When Claude first asks to run `agentctl list`, `show`, `wait` or `history`, choose to always allow it. They only read or wait.

Back in the repository:

```bash
zsh hub/install.sh --dry-run             # shows the launchd files
zsh hub/install.sh                       # installs the entry and the watchdog
```

The hub now appears in the Code list of the Claude app. The services run the scripts from this clone, so keep it in place. To change a folder or name, create `~/.config/pocket-fleet/hub.env`; the variables are listed in `hub/env.sh`. `FLEET_HOME` and `FLEET_PHONE_DIR` must match `home` and `phone_dir` in the config file.

## 3. Phone, through Antigravity (optional)

Start Antigravity's own remote control (`agy remote-control start`) and pair the phone as its documentation describes. Then:

```bash
cp -R skills/agents  ~/.gemini/config/skills/fleet-agents
cp -R skills/compute ~/.gemini/config/skills/fleet-compute
```

Merge `examples/antigravity-hooks.json` into `~/.gemini/config/hooks.json`, with the full path printed by `which agentctl`, and restart the daemon. One hook blocks direct calls to `claude -p` and `codex exec`; the other delivers reports whose push failed.

For Claude Code, copy the compute skill to `~/.claude/skills/fleet-compute`.

## 4. Worker PC (optional)

On the PC, in an administrator PowerShell:

```powershell
Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0
Set-Service sshd -StartupType Automatic; Start-Service sshd
$env:COMPUTERNAME                                   # -> [worker] name
Get-NetAdapter -Physical | Select Name, MacAddress  # -> [worker] mac
```

- Add the hub's public key. For an administrator account it goes in `C:\ProgramData\ssh\administrators_authorized_keys`, readable only by Administrators and SYSTEM; for other accounts in `~\.ssh\authorized_keys`.
- For Wake-on-LAN, enable it in the BIOS and in the network adapter's power settings, and turn off Windows Fast Startup.
- Give the PC a fixed address in your router.

On the hub, connect once by hand to check and accept the host key, because `pcctl` refuses unknown hosts:

```bash
ssh me@<pc-address> hostname
pcctl doctor
pcctl run --target win 'nvidia-smi -L'
```

Test waking and shutting down while you are near the PC:

```bash
pcctl power off
pcctl power on
```

For Blender, copy `worker/` to the PC, for example with `pcctl sync push worker 'D:\work\tools'`. Then find the best worker count for a scene:

```bash
pcctl submit --group gpu "& 'D:\work\tools\render_pool.ps1' -BlendFile 'D:\work\demo\scene.blend' -OutDir 'D:\work\demo' -StartFrame 1 -EndFrame 240 -Benchmark"
```

## 5. Scheduled jobs (optional)

Start headless jobs through `hub/run-scheduled.sh`, from launchd or cron:

```bash
zsh hub/run-scheduled.sh nightly-tests agy -p "Run the test suite in ~/code/my-app and summarise failures."
```

It prevents two runs at once and keeps task reports out of conversations nobody reads.

## Updating and removing

Update with `git pull && pipx install --force .`, then `zsh hub/install.sh`.

To remove everything:

```bash
for s in claude-remote watchdog; do
  launchctl bootout gui/$(id -u)/io.github.pocket-fleet.$s
  rm ~/Library/LaunchAgents/io.github.pocket-fleet.$s.plist
done
pipx uninstall pocket-fleet
```

Take the hooks out of `hooks.json` and delete the copied skills. Your tasks and logs stay in `~/.local/share/pocket-fleet` until you delete that folder. On the PC, job records are in `node_dir`.
