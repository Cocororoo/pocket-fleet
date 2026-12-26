# Contributing / 参与贡献

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
ruff check . && pytest -n 4
```

- The tests use a fake `claude` and never touch a real PC. If you change `pcctl` or the hub scripts, also try them on real machines and say so in the pull request.
- No runtime dependencies: Python standard library only.
- Never commit addresses, host names, user names or keys. `tests/test_no_private_data.py` catches the common cases; use documentation addresses such as `192.0.2.10`.
- Documentation exists in English and Chinese. Change both.

---

- 测试使用模拟的 `claude`，不会连接真实 PC。改动 `pcctl` 或 hub 脚本时，请在真机上也试一遍，并在 PR 中说明。
- 运行时不引入第三方依赖，只用 Python 标准库。
- 不要提交地址、主机名、用户名或密钥。`tests/test_no_private_data.py` 会拦截常见情况；示例请用 `192.0.2.10` 这类文档专用地址。
- 文档有中英文两份，请同步修改。
