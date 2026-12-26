# 安装

[English](../setup.md)

按顺序进行。每一步单独都能用，不必全部装完。

## 1. Hub

```bash
pipx install .                       # 在克隆下来的仓库里执行
mkdir -p ~/.config/pocket-fleet
cp examples/config.toml ~/.config/pocket-fleet/config.toml
agentctl doctor
```

先登录 Claude Code（运行 `claude`，再输入 `/login`）。没有 PC 的话，删掉配置里的 `[worker]` 各段。想要中文输出，设 `language = "zh"`。

让 Mac 接电源时不休眠，并允许网络唤醒：

```bash
sudo pmset -c sleep 0 standby 0 tcpkeepalive 1 womp 1
```

## 2. 手机：通过 Claude App

```bash
mkdir ~/fleet
cp -R examples/phone-folder/. ~/fleet/
cd ~/fleet && claude                 # 确认一次“信任此目录”，然后退出
```

Claude 第一次请求运行 `agentctl list`、`show`、`wait` 或 `history` 时，选择始终允许即可，它们只读取信息或等待。

回到仓库目录：

```bash
zsh hub/install.sh --dry-run             # 只显示 launchd 文件
zsh hub/install.sh                       # 安装手机入口和看门狗
```

之后 hub 会出现在 Claude App 的 Code 列表里。服务直接运行这个仓库里的脚本，所以不要移动它。要改目录或名称，就新建 `~/.config/pocket-fleet/hub.env`，可用变量见 `hub/env.sh`。其中 `FLEET_HOME`、`FLEET_PHONE_DIR` 必须与配置文件里的 `home`、`phone_dir` 一致。

## 3. 手机：通过 Antigravity（可选）

按 Antigravity 官方文档启动远程控制（`agy remote-control start`）并配对手机，然后：

```bash
cp -R skills/agents  ~/.gemini/config/skills/fleet-agents
cp -R skills/compute ~/.gemini/config/skills/fleet-compute
```

把 `examples/antigravity-hooks.json` 合并进 `~/.gemini/config/hooks.json`，路径换成 `which agentctl` 输出的完整路径，再重启守护进程。两个钩子中，一个拦截直接调用 `claude -p` 和 `codex exec`，另一个补送推送失败的回报。

如果 Claude Code 也要用 PC，把 compute 这个 skill 复制到 `~/.claude/skills/fleet-compute`。

## 4. Worker PC（可选）

在 PC 上打开管理员 PowerShell：

```powershell
Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0
Set-Service sshd -StartupType Automatic; Start-Service sshd
$env:COMPUTERNAME                                   # 填到 [worker] name
Get-NetAdapter -Physical | Select Name, MacAddress  # 填到 [worker] mac
```

- 添加 hub 的公钥。管理员账号放在 `C:\ProgramData\ssh\administrators_authorized_keys`，且只允许 Administrators 和 SYSTEM 读取；普通账号放在 `~\.ssh\authorized_keys`。
- 要用局域网唤醒，需在 BIOS 和网卡的电源管理里启用，并关闭 Windows 快速启动。
- 在路由器里给 PC 分配固定地址。

在 hub 上先手动连接一次，核对并接受主机密钥，因为 `pcctl` 会拒绝未知主机：

```bash
ssh me@<PC 地址> hostname
pcctl doctor
pcctl run --target win 'nvidia-smi -L'
```

趁人在 PC 旁边，测试一次关机和唤醒：

```bash
pcctl power off
pcctl power on
```

要用 Blender 渲染，先把 `worker/` 复制到 PC，例如 `pcctl sync push worker 'D:\work\tools'`，再测出这个场景最合适的进程数：

```bash
pcctl submit --group gpu "& 'D:\work\tools\render_pool.ps1' -BlendFile 'D:\work\demo\scene.blend' -OutDir 'D:\work\demo' -StartFrame 1 -EndFrame 240 -Benchmark"
```

## 5. 定时任务（可选）

无人值守的任务请通过 `hub/run-scheduled.sh` 启动，可以由 launchd 或 cron 调用：

```bash
zsh hub/run-scheduled.sh nightly-tests agy -p "运行 ~/code/my-app 的测试，总结失败项。"
```

它能避免同一任务同时跑两份，也不会让任务回报进入没人看的对话。

## 更新与卸载

更新：`git pull && pipx install --force .`，然后运行 `zsh hub/install.sh`。

卸载：

```bash
for s in claude-remote watchdog; do
  launchctl bootout gui/$(id -u)/io.github.pocket-fleet.$s
  rm ~/Library/LaunchAgents/io.github.pocket-fleet.$s.plist
done
pipx uninstall pocket-fleet
```

再从 `hooks.json` 里去掉钩子，删除复制过去的 skill。任务和日志留在 `~/.local/share/pocket-fleet`，不需要时自行删除；PC 上的作业记录在 `node_dir`。
