# pocket-fleet

[English](README.md) | 简体中文

用手机指挥编程 agent。一台常开的小 Mac 接收消息、派发任务；同一局域网里的 Windows PC 在需要显卡或大量算力时自动开机，干完活再关机。

```mermaid
flowchart LR
  phone["手机<br/>Claude App 或 Antigravity App"] -->|官方远程控制| hub
  subgraph hub["Hub：常开的 Mac"]
    entry["入口 agent<br/>对话、决策、验收"] -->|agentctl run / send| cc["Claude Code<br/>长时间的工程任务"]
    entry -->|agentctl，须说明理由| codex["Codex<br/>按量计费，最后才用"]
    cc -.->|回报| entry
  end
  entry -->|pcctl| pc["Worker：Windows PC<br/>队列、显卡、WSL2"]
  cc -->|pcctl| pc
```

它由两个命令行工具、几个 shell 脚本，以及教 agent 使用它们的说明（skill）组成。没有自建服务器，不需要额外的 VPN，除 Python 外没有运行时依赖。

> **状态：alpha。** 它原本是为一个人的几台机器写的，整理成通用版本后公开。使用前请先看[实测评估](docs/zh-CN/evaluation.md)，里面也写了出过的问题。

## 能做什么

**`agentctl`** 把其他 agent 当作任务来管理。
- 一个项目同时只有一个写入者：目录被占用时，第二个任务会被拒绝或排队。
- `send` 可以给运行中的 Claude Code 会话追加要求，也可以在结束后接着做，不会意外分叉出新的上下文。
- 任务结束后，回报会推送到派发它的 Antigravity 对话。在其他地方用 `agentctl wait` 阻塞等待，不消耗模型轮次去轮询。
- 按量计费的 agent 必须说明理由，并受每日花费上限约束。

**`pcctl`** 把 Windows PC 变成无人值守的计算节点。
- 局域网唤醒、租约、空闲关机。你自己开的机器，释放租约时不会被关掉。
- 作业和依赖图在 PC 上按资源（`gpu`、`cpu`、`io`、`wsl`）排队，断线也不受影响。
- 日志报错、显卡空转或产出停滞时，`wait` 会提前返回。每个作业都会记录 GPU、CPU、内存和功耗。
- 文件直接同步到 NTFS 或 WSL2。

**`hub/`** 用 launchd 保持手机入口在线。**`worker/`** 是一个 Blender 渲染池，能按场景测出最合适的进程数。

## 环境要求

| 设备 | 需要 |
|---|---|
| 手机 | Claude App 或 Antigravity App，已登录你的账号 |
| Hub | macOS、Python 3.12+、订阅版 [Claude Code](https://code.claude.com/docs)。可选：Antigravity CLI、Codex |
| Worker（可选） | Windows 10/11，已装 OpenSSH Server，网线接入同一局域网。可选：NVIDIA 显卡、WSL2 |

## 快速开始

```bash
git clone https://github.com/Cocororoo/pocket-fleet.git && cd pocket-fleet
pipx install .

mkdir -p ~/.config/pocket-fleet
cp examples/config.toml ~/.config/pocket-fleet/config.toml   # 然后修改；language = "zh" 输出中文

agentctl doctor
pcctl doctor        # 有 PC 时才需要
```

派一个任务：

```bash
agentctl run cc -t "修复登录" -d ~/code/my-app "登录测试在 CI 上失败，找出原因并修好。"
agentctl list
agentctl wait last
```

使用 PC：

```bash
pcctl acquire --reason "渲染"
pcctl dag submit examples/pipeline.json
pcctl wait --dag <dag_id>
pcctl release <lease_id>
```

手机入口、skill 和 Windows 端的配置见[安装指南](docs/zh-CN/setup.md)。

## 文档

- [安装](docs/zh-CN/setup.md)：hub、手机、worker、定时任务、卸载
- [架构](docs/zh-CN/architecture.md)：各部分如何工作，为什么这样设计
- [评估](docs/zh-CN/evaluation.md)：五天真实使用的数据、发现的故障、局限
- [安全说明](SECURITY.md)：信任边界。**Agent 在 hub 上执行命令时不会先问你**
- [参与贡献](CONTRIBUTING.md) · [更新日志](CHANGELOG.md)

## 许可证

[MIT](LICENSE)。本项目与 Anthropic、Google、OpenAI、Blender 基金会均无关联。
