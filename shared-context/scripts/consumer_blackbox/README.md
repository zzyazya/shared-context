# Consumer black-box Runner

这个目录提供使用端真实 Agent 黑盒的唯一安全执行器。它调用 Codex App Server，单轮和多轮都使用同一个 `ephemeral=true` 内存线程；没有 `codex exec`、persistent session、`resume` 或 `--last` 路径。

## 安全边界

- `--codex-home`、`--sqlite-home` 和 `--protected-real-codex-home` 都必须显式提供。
- 测试 Codex Home 与 SQLite 必须相互独立，且都不能位于真实 Codex Home 或项目工作区内。
- 隔离 Profile 只能由 `prepare` 从显式的非敏感参数生成。Runner 不复制、链接、解析或输出真实 `auth.json` / `config.toml`。
- Profile 固定使用 `cli_auth_credentials_store="file"`。若未来需要真实 turn，用户必须在这个隔离 Home 内单独完成登录；Runner 本身没有登录接口。
- 真实 Codex Home 只做路径、文件身份、大小和时间戳的前后元数据保护；不会读取其中任何文件正文，包括凭据、历史和 SQLite。
- MCP 只能由本次 App Server 进程的闭合 `-c mcp_servers=...` override 提供；允许的工具限定为只读消费工具。
- 所有 turn 固定为 `approvalPolicy=never`、read-only sandbox，不传 model 或 reasoning override。
- 没有 Prompt 时只能运行 no-turn preflight。存在 Prompt 时还必须同时提供 `--allow-model-turns` 和精确确认串 `send-isolated-ephemeral-model-turns`。
- 任一真实 Host 元数据变化、Profile 配置变化、非 ephemeral thread、认证缺失、协议异常或 thread 持久化见证失败都会令本次运行失败。

## 准备隔离 Profile

下面只是命令形态；创建 Profile 不会登录，也不会发送模型请求。路径应放在项目之外，例如专门的本地测试目录。

```powershell
python scripts/consumer_blackbox/runner.py prepare `
  --codex-home <isolated-codex-home> `
  --sqlite-home <isolated-sqlite-home> `
  --protected-real-codex-home C:\Users\Administrator\.codex `
  --workspace <workspace> `
  --runtime-home <isolated-shared-context-home> `
  --hook-python <python.exe> `
  --model <model> `
  --provider-name <provider> `
  --provider-base-url <provider-base-url>
```

生成结果只有最小 `config.toml`、项目 Hook 和不可变 Profile 清单，不包含凭据。不得用复制真实 `auth.json` 的方式补齐认证。

## no-turn 安全前置

第一步始终关闭 MCP，只完成 `initialize → account/read(refreshToken=false) → thread/start(ephemeral=true)`，不发送 `turn/start`：

```powershell
python scripts/consumer_blackbox/runner.py run `
  --codex <codex.exe> `
  --codex-home <isolated-codex-home> `
  --sqlite-home <isolated-sqlite-home> `
  --protected-real-codex-home C:\Users\Administrator\.codex `
  --workspace <workspace> `
  --output-dir <new-evidence-directory> `
  --mcp-mode disabled
```

通过后，再用新的证据目录运行一次 `--mcp-mode shared-context --enabled-tool assist_checkpoint_tool`，验证闭合的进程级 MCP 配置能被 App Server 接受。no-turn 阶段 MCP 可能惰性启动，因此它不等于真实工具调用已经通过。

## 未来单轮与多轮

认证隔离闭合后，一个 `--prompt-file` 表示单轮，多个 `--prompt-file` 表示同一 App Server 进程、同一 ephemeral thread 内的串行多轮。Runner 不会恢复已经退出的线程。真实执行顺序固定为：

1. no-MCP no-turn；
2. process-local MCP no-turn；
3. 单轮 ephemeral turn；
4. 同进程、同 ephemeral thread 多轮。

当前仓库测试只使用 fake App Server 验证协议和安全门，不会启动 Codex 或发送真实模型请求。

