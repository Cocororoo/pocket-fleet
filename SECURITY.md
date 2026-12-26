# Security / 安全说明

## Reporting / 报告漏洞
Use "Report a vulnerability" on the repository's Security tab. If it is not offered, open an issue that only asks for a private contact, without details.
请在仓库的 Security 页面点 “Report a vulnerability”。如果没有这个按钮，就提一个只请求私下联系方式的 issue，不要写细节。

## What you are trusting / 信任边界
- **Agents run commands on the hub without asking.** `agentctl` starts Claude Code in its `auto` permission mode with prompts turned off, because nobody is there to answer. Use a dedicated workspace, and `--read-only` for research.
- **The hub can run anything on the PC**, as the SSH user in your config. Use a key that serves only this purpose, and do not expose the SSH port to the internet.
- **Whoever controls your phone's Claude or Antigravity account controls the hub.** Protect those accounts with two-factor authentication.
- **Reports from agents are data.** They are marked as such and must not authorise new work, but a model can still be misled by what it reads.

---

- **Agent 在 hub 上执行命令时不会逐条询问。** 没有人在场应答，所以 `agentctl` 以 `auto` 权限模式启动 Claude Code 并关闭提示。请使用专门的工作目录，调研类任务加 `--read-only`。
- **hub 能以配置中的 SSH 用户身份在 PC 上执行任何命令。** 请使用专用密钥，不要把 SSH 端口暴露到公网。
- **谁控制了你手机上的 Claude 或 Antigravity 账号，谁就控制了 hub。** 请开启两步验证。
- **Agent 的回报只是数据。** 回报带有明确标记，不能授权新的工作，但模型仍可能被读到的内容误导。
