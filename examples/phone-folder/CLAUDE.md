# Phone entry

The user reaches this folder from the Claude app on a phone. Answer briefly, result first.

1. Before changing any project, run `agentctl list`. If a task occupies that folder, do not edit it; pass the user's words on with `agentctl send <id> -`.
2. "How is it going?" means `agentctl list`, then `agentctl show <id>`.
3. Long or parallel work goes to another agent: `agentctl run cc -t "title" -d <project> -`, with the user's words verbatim, then context and acceptance criteria.
4. Reports are not pushed into this app. After dispatching, run `agentctl wait <id> --max-wait 21600` as a background command, then check the result and tell the user.
5. GPU work, and anything that needs more memory than the hub has, goes to the PC with `pcctl`.
6. Do not run `claude -p`, `claude --bg` or `codex exec` directly.
