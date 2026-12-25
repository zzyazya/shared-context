# shared-context LLM 成本优化与 Agent 接入指南

> 统一 LLM 传输层、DeepSeek 实测降本数据、Codex CLI 四层防循环隔离与 5-Agent 接入矩阵

---

## 1. 架构级降本机制

全仓 LLM 请求收敛到统一传输与遥测契约（`src/shared_context/contracts/llm_transport.py`）：

1. **KV Prefix Cache 友好重排 & 紧凑 JSON**：静态规则并入 `system`，工作区/项目稳定候选目录按 ID 排序前置，单次动态 `operation_id / input_chunks / material` 后置，统一无空格序列化。
2. **批处理 + 确定性快路径**：
   - Route 1 缺摘要文件按批增强（默认 8 文件/批）；
   - 本地预筛只过滤能确认内容完整的简单应答，保留“取消自动保存”等简短设计决定。
   - 路由领取任务后，设计与个人蒸馏可复用相同材料的判断。工作进度保留独立的工作包匹配。第 2 节为固定输入的历史基准，线上节省比例取决于预览内容和缓存命中率。
   - 中央资料分类先处理信息齐全的普通项目规则和技能。与同范围、同路由资料标题或内容相同的条目仍交给模型。快速处理后按权限范围补足批次，每批默认 8 条。网络错误按原批退避，结构化响应异常最多拆分一次。
   - 设计对象无候选时可直接创建，长文满足条件时使用增量合并。个人蒸馏始终保留中央独立复核的推荐配置。
   - 相同设计的正文、基础版本、引用和关键信息均未变化时复用当前版本。不同内容仍逐条审核。`SHARED_CONTEXT_CENTRAL_PROPOSAL_COALESCE_SECONDS` 只推迟处理，建议保持为 0。
3. **在线搜索零远程 LLM**：Generic 与 Handbook 补齐 300s 服务端 TTL 缓存；支持 `SHARED_CONTEXT_CENTRAL_SEARCH_RERANK_MODE=off`（推荐：由消费端 Codex/Agent 基于混合检索返回的 compact 摘要自行挑选，彻底消除 1.2s 超时浪费）。
4. **任务级模型分级**：轻量任务（Route 1 / Triage / Artifact 批量分类 / Steward / Rerank）走 `FAST_MODEL`（如 `deepseek-flash`），复杂多字段推理（Design Admission / Note / User Deep / Canonical Merge）走 `MAIN_MODEL`（如 `deepseek-v4-pro`）。
5. **DeepSeek 线上容错修复**：针对 DeepSeek `/beta/chat/completions` 严格 function calling 在 `deepseek-flash` 上偶发末尾多输出 stray `}` 的问题，在严格 `Draft202012Validator` 校验通过前提下安全恢复，消除整批无谓重试。

---

## 2. DeepSeek 真实 API 前后实测对比

复现命令：`shared-context\.venv\Scripts\python.exe shared-context\scripts\benchmark_llm_cost.py`  
测试口径：全程同一模型 **`deepseek-v4-pro`**（未叠加 `deepseek-flash` 降档红利；等效成本按 `miss=1.0`、`cache_hit=0.1`、`output=4.0` 计算）。

| 场景 | 调用次数 | Input Tokens | Cache Hit（命中率） | Output Tokens | 等效成本单位（省幅） |
|---|---|---|---|---|---|
| 1. Route 1 资产增强（6 文件） | 6 → **1** (-83%) | 6,023 → 2,006 | 89% → **96%** | 1,536 → 958 | 7,329 → 4,110 (**-43.9%**) |
| 2. 三路历史预筛（6 窗口） | 3 → **2** (-33%) | 4,542 → 2,452 | 68% → **99%** | 2,002 → 720 | 9,785 → 3,143 (**-67.9%**) |
| 3. Design Admission 连续 3 窗口 | 3 → 3 | 15,371 → 14,228 | **18% → 100%** | 1,050 → 1,070 | 17,037 → 5,721 (**-66.4%**) |
| 4. 在线 Handbook 重排（3 次） | 3 → **1** (`off` 为 **0**) | 2,157 → 719 | 89% → 89% | 431 → 149 | 2,153 → 739 (**-65.7%**, `off` **-100%**) |
| 5. 中央治理 + 新建 + 长文演进 | 8 → **2** (快路径 **1**) | 14,422 → 4,925 | 95% → **96%** | 4,572 → 2,499 | 20,384 → 10,659 (**-47.7%**) |
| **合计（同模型）** | **23 → 9 (-61%)** | **42,515 → 24,330 (-43%)** | **63% → 98%** | **9,591 → 5,396 (-44%)** | **56,687 → 24,372 (-57.0%)** |

这组固定输入会复用相同前缀，且未覆盖完整的个人抽取和中央审核。实际成本请按工作量、模型和缓存情况核算。运行上述真实 API 基准会产生费用。

### 离线比较资料分类

在 `shared-context` 目录运行以下命令。脚本以只读方式打开当前数据库，在临时副本上用模拟模型响应执行调度。它统计请求体中消息和结构化输出格式的 UTF-8 字节数，无需联网或 API Key。

```powershell
.\.venv\Scripts\python.exe scripts\benchmark_artifact_batches.py --database "$env:USERPROFILE\.shared-context-dev\team-broker\artifact-registry\artifact-registry.db" --workspace qz_luaworkspace --before "2026-12-22T17:00:00+08:00" --limit 300
```

本次截取最初的 300 条资料，用同一份目录快照模拟前后两种策略。原策略按每 8 条一批、同范围最近 12 条候选估算。新策略有 71 条直接分类，请求由 38 次降至 29 次，输入由 1,722,717 字节降至 619,948 字节，减少 64.01%。目录变化后重放结果可能变化。这些数值仅反映资料分类的输入量，计费还受输出、分词、缓存和模型单价影响。

### 线上核账

网页「系统诊断」按服务器本地时间展示今天的请求次数、传输或结构校验失败数、输入命中与未命中、输出及模型。状态目录下的 `runtime/llm-usage.sqlite3` 按小时累计，写入时清理 30 天以前的数据。已完成的历史请求不会从旧的额度预留记录补计。主机本人可同时查看同一状态目录内的插件数据，其他用户仅能查看中央服用量。独立成员机的插件数据保留在各自电脑。

输入命中率按命中 Token 除以全部输入 Token 计算。HTTP 请求失败、CLI 无用量回执等情况单列为未知用量。对账时按各模型实际单价分别乘以缓存命中输入、未命中输入和输出。供应商已经返回正常 JSON，随后业务规则拒绝内容时，该次请求仍计入用量，业务重试另计一次。

---

## 3. 本机免独立 API Key：Codex CLI (`codex_cli`) 协议与四层防循环隔离

设置 `SHARED_CONTEXT_PLUGIN_LLM_API_PROTOCOL=codex_cli` 后，本机后台抽取调用 `codex exec`。实际模型、鉴权和费用取决于本机 Codex 配置的服务商。

Unity 面板只列出已实现的抽取方式。Codex、Claude Code、Cursor、Antigravity、CodeMaker 的 Agent 接入清单与后台推理能力分开维护。切换抽取方式不会切换中央服模型。中央服若配置 `SHARED_CONTEXT_CENTRAL_LLM_KEY_SOURCE=member`，仍只读取同一服务地址上保存的 Chat Completions 凭据。清除这把 Key 会影响中央服。

「检测 CLI」核对程序、必要参数、服务商配置和官方登录状态。Windows 上检测通过后还会显示 CLI 来源、版本和协作终端的启动策略，检测本身不会创建交互会话。「测试推理」调用当前选择的模型，发送一道固定算术题，验证 JSON 结构及答案，不读取项目内容，不保存修改。

Windows 自动查找时优先使用 Codex 桌面版内置的 CLI，其次查找 PATH、npm 和 WindowsApps 别名。可用环境变量 `SHARED_CONTEXT_CODEX_CLI_BIN` 指向指定的 `codex.exe`。本机服务启动时会传递已解析的路径，安装或切换版本后可重启 Unity 和本机服务以重新检测。

协作终端新建或续接交互会话时，如果所选 CLI 的 `--help` 列出 `--no-daemon`，则使用该参数独立运行，避免桌面版因缺少完整 CLI 包而无法启动后台服务。旧版不支持该参数或探测失败时保留原命令。快速查询和后台推理仍使用 `codex exec`。

### CLI 后台任务与排查

中央服使用 CLI 时，分类、设计演进和个人知识合并共用并发名额。排队与推理分别计时，检索及连通性测试仍受各自的请求时限约束。中央服重启后读取以下设置。

| 环境变量 | 默认值 | 作用 |
| --- | --- | --- |
| `SHARED_CONTEXT_CENTRAL_CLI_CONCURRENCY` | 2 | 同时运行的 CLI 请求上限，范围 1–8 |
| `SHARED_CONTEXT_CENTRAL_CLI_QUEUE_SECONDS` | 10 | 后台等待执行名额的秒数，范围 1–60。超时报 `codex_cli_queue_timeout` |
| `SHARED_CONTEXT_CENTRAL_CLI_TIMEOUT_SECONDS` | 至少 180 秒，保留更长的通用超时 | 每次后台推理可用的秒数，可显式设为 10–300。超时报 `codex_cli_timeout` |
| `SHARED_CONTEXT_CENTRAL_CLI_BATCH_SIZE` | 3 | 分类批次上限，范围 1–8，同时受通用分类批次配置限制 |

成员端的设计演进和个人蒸馏各自每次最多预筛 3 个窗口。CLI 预筛超时后缩至单窗口。第 6 次及后续 CLI 失败会延长重试间隔，从 30 分钟逐步增加到 6 小时。成功结果正常提交，暂时失败的窗口留在队列中。

成员端 `/health` 的 `design_extraction` 汇总当前用户各工作区的数据。`discovered` 是当前可读的历史绑定数，`triage.relevant` 包含被保留继续判断的不确定窗口。`projections` 统计仍有处理回执的深化结果，`proposals` 是本地生成数。`last_sync.submitted` 和 `last_sync.receipts` 只统计上一次同步的提交和回执，缺失值表示该轮没有可用记录。`last_sync.projection_conflicts` 记录回执冲突数。个人卡片出现正式资源 ID 冲突时，原绑定保持不变，其他卡片继续同步，单卡详情可在本机 `runtime/governance-sync/last-sync.json` 中查看。

成员程序从 `$CODEX_HOME/config.toml` 或 `~/.codex/config.toml` 读取默认模型和当前服务商。面板填写的 CLI 模型 ID 优先。自定义服务商支持 Responses 接口，可使用 `env_key` 或 `experimental_bearer_token`。凭据通过子进程环境传递，不写入参数、日志、成员设置或分发包。无法解析自定义服务商时停止调用并报错。

后台抽取通过以下措施减少循环调用和历史污染。
1. 每次在 `<state_home>/runtime/cli-sandbox` 下创建独立临时目录，结束后删除本次输入架构和输出文件。
2. 必须支持 `--ephemeral`、`--ignore-user-config`、`--no-subagents` 和 `--output-schema`。使用本机登录状态，不复制登录文件。
3. **禁用 MCP、工具与 Hook**：`-c mcp_servers={}`、`--sandbox read-only`、`--output-schema <schema.json>`、Prompt 经 `stdin` 传入；子进程注入 `SHARED_CONTEXT_INTERNAL_LLM_CALL=1`，`hook_adapter.py` 与 `codemaker_plugin.py` 入口检测到即静默返回。
4. **扫描器内容双保险**：Prompt 首行带 `[shared-context-internal-llm]` 标记，`CodexHistoryResolver` 显式跳过该标记与 `cli-sandbox` 目录。

---

## 4. 推荐生产配置

```dotenv
# 方案 A：DeepSeek 分级配置（低成本高稳定）
SHARED_CONTEXT_PLUGIN_LLM_ENDPOINT=https://api.deepseek.com
SHARED_CONTEXT_PLUGIN_LLM_MODEL=deepseek-v4-pro
SHARED_CONTEXT_PLUGIN_LLM_FAST_MODEL=deepseek-flash
SHARED_CONTEXT_CENTRAL_LLM_ENDPOINT=https://api.deepseek.com
SHARED_CONTEXT_CENTRAL_LLM_MODEL=deepseek-v4-pro
SHARED_CONTEXT_CENTRAL_LLM_FAST_MODEL=deepseek-flash

# 方案 B：本机走 Codex CLI（免个人 API Key）
# SHARED_CONTEXT_PLUGIN_LLM_API_PROTOCOL=codex_cli
# SHARED_CONTEXT_PLUGIN_LLM_CLI_MODEL=
# SHARED_CONTEXT_ENDPOINT_LLM_CONCURRENCY=2

# 推荐降本开关（插件 + 中央）
SHARED_CONTEXT_ROUTE1_LLM_BATCH_SIZE=8
SHARED_CONTEXT_TRIAGE_CHEAP_GATE=1
SHARED_CONTEXT_UNIFIED_HISTORY_TRIAGE=1
SHARED_CONTEXT_CENTRAL_SEARCH_RERANK_MODE=off
SHARED_CONTEXT_CENTRAL_STEWARD_BATCH_SIZE=8
SHARED_CONTEXT_CENTRAL_ARTIFACT_FAST_PATH=1
SHARED_CONTEXT_CENTRAL_DESIGN_ZERO_CANDIDATE_FAST_PATH=1
SHARED_CONTEXT_CENTRAL_USER_ZERO_CANDIDATE_FAST_PATH=0
SHARED_CONTEXT_CENTRAL_DESIGN_INCREMENTAL_MERGE=1
SHARED_CONTEXT_CENTRAL_PROPOSAL_COALESCE_SECONDS=0
```

---

## 5. 五种 Agent 接入矩阵

| Agent | 注册方式 | 对话观察机制 |
|---|---|---|
| **Codex** | `ctx mcp install --target codex` / Unity 面板 | `UserPromptSubmit` Hook + `~/.codex/sessions` 本地会话扫描 |
| **Claude Code** | `ctx mcp install --target claude-code --workspace-path <目录>` | `.mcp.json` + 用户级 Hook + `~/.claude/projects` 会话扫描 |
| **Cursor** | `ctx mcp install --target cursor` | 用户级 MCP + Hook + 本地会话扫描 |
| **Antigravity** | `ctx mcp install --target antigravity` / Unity 面板 | `PreInvocation` 注入会话指引 + `Stop` 采集回合增量 |
| **CodeMaker CLI** | `ctx mcp install --target codemaker` / Unity 面板 | 本地 JS 插件监听 `chat.message` 与 `session.idle` |
