# shared-context

面向 AI 辅助研发团队的共享上下文协作系统（Python ≥ 3.11）。

## 文档导航

- [产品与使用指南](../docs/01-产品与使用指南.md) — 核心能力、Unity/本机启动、日常 `@shared-context` 用法与权限边界
- [系统架构与 v2 重构设计](../docs/02-系统架构与v2重构设计.md) — 精简 MCP v2（9 工具）、混合检索、后台治理与可靠性加固
- [LLM 成本优化与 Agent 接入](../docs/03-LLM成本优化与Agent接入.md) — DeepSeek 实测降本对比、模型分级与 Codex CLI 四层隔离
- [Web 团队工作空间](../docs/04-Web团队工作空间.md) — 跨项目浏览、收件箱闭环操作、质量反馈与诊断面板
- [Unity 接入与 v2 实现审阅](../docs/05-Unity接入与v2实现审阅.md) — CLI 切换、发布范围、已修复问题与后续建议
- [个人蒸馏 v4 与中央服 MD-First 存储架构](../docs/08-个人蒸馏与中央服MD优先存储架构.md) — AI-to-AI 工作流 Playbooks、`MarkdownVault`、数据面隔离与一次性迁移切换指南

## 目录结构

```text
shared-context/
├── src/shared_context/
│   ├── contracts/   # 共享协议、PolicyGate、混合检索、LLM 统一传输与遥测
│   ├── plugin/      # Local Sidecar、后台抽取路由、联合预筛、Owner Endpoint、Assist
│   ├── central/     # Team Broker、三数据面、Feedback Store、Web 治理接口、Steward LLM
│   ├── mcp/         # MCP v2 精简工具门面（默认 9 工具）+ 会话状态管理
│   ├── cli.py       # ctx / shared-context 管理 CLI
│   ├── installer.py # Codex / Claude Code / Cursor / Antigravity / CodeMaker 注册器
│   └── hook_adapter.py # 防循环隔离的跨 Agent Hook 适配器
├── web/             # 团队 Web 工作空间（live.py 真实联调 + serve.py 演示站 + 静态前端）
├── scripts/         # Windows 启停安装脚本、Unity 成员包构建与 DeepSeek 成本基准脚本
└── tests/           # 自动化回归与 v2 端到端测试套件
```

## 快速开发与测试

```powershell
# 1. Windows 本机一键拉起（Broker + Sidecar + Codex MCP）
.\scripts\windows\local_dev.ps1

# 2. 运行核心测试套件（Windows 建议使用短临时路径避开 MAX_PATH）
.\.venv\Scripts\python.exe -m pytest --basetemp=f:\t tests\test_v2_refactor.py tests\test_llm_cost_optimization.py -q

# 3. 离线重放资料分类，仅读取当前登记的数据库
.\.venv\Scripts\python.exe scripts\benchmark_artifact_batches.py --database "$env:USERPROFILE\.shared-context-dev\team-broker\artifact-registry\artifact-registry.db" --workspace qz_luaworkspace

# 4. 运行 DeepSeek 实测成本前后对比，会产生 API 费用
.\.venv\Scripts\python.exe scripts\benchmark_llm_cost.py
```

## 核心 CLI 命令

| 命令 | 说明 |
|---|---|
| `ctx setup` / `ctx ready` | 注册身份并启用当前工作区 / 检查就绪状态 |
| `ctx mcp install --target <codex\|cursor\|claude-code\|antigravity\|codemaker\|all>` | 注册 MCP 与 Hook |
| `ctx service start\|stop\|status all` | 启动、认证停止或查看 Broker / Sidecar |
| `ctx doctor --workspace-path . [--check-llm]` | 诊断服务健康、Schema 契约与模型配置 |
| `ctx config llm-budget show\|unlimited\|limit` | 查看或切换 LLM 调用额度 |
| `ctx playbooks distill\|list\|read` | 提炼、检索或阅读 AI-to-AI 工作流 Playbooks |
| `ctx admin planes status\|reindex\|reset` | 管理中央服 MD-First 业务数据面（`identity` 永久保护） |
| `ctx dev reset --yes [--all --allow-central-reset]` | 安全停止并清理可重建派生状态 |
