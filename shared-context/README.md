# shared-context

正式共享上下文与能力推荐插件工程。工程根目录名、Python 包名、MCP 服务名、用户显式触发命令统一使用 `shared-context`。

## 1. 定位

| 项 | 当前口径 |
|---|---|
| 工程根目录名 | `shared-context` |
| MCP 服务名 | `shared-context` |
| 用户显式触发命令 | `@shared-context` |
| 日常入口 | Cursor / Codex / Claude Code 通过 MCP 调用 |
| 管理入口 | `ctx` / `shared-context` CLI、Windows 一键脚本 |
| 正式工程目录 | `D:\aiapp\main\governance\agents\共享上下文能力推荐插件\shared-context` |

## 2. 已确认决策

| 主题 | 当前选择 | 工程状态 |
|---|---|---|
| Team Broker | 内网 HTTP 服务形态，第一版数据库先用本地文件视图 | 已提供 `shared-context-broker` / `ctx serve broker`；底层按 `overview / resources / projects / users / capabilities / timeline / indexes` 落盘 |
| 身份输入 | 手填 user_id，但普通用户在 Agent 对话中完成；Windows prompt 仅作为 CLI fallback | MCP 返回 `agent_setup_flow`；user_id 会规范化和校验 |
| Read-through | owner-side read-through + 授权摘要快照 fallback | Broker 只通过 HTTP Owner Endpoint 读取；owner 不在线或不可达时走授权摘要快照 |
| 安装分发 | 团队 git / svn 拉取后，一键安装、写入中央服默认配置、注册 Cursor / Codex / Claude Code MCP，并默认注册 Cursor / Codex 通用 hook adapter | 已支持 `install_or_update.ps1 -Target all` 和 `ctx mcp install --target all` |
| 云文档 | 方案未定，本轮不实现 | 仅保留文档冻结说明，无代码入口 |
| LLM | 拆成插件侧 LLM 和中央服 LLM：插件侧服务本机抽取，中央服 Central Steward LLM 服务团队仓库治理 | 插件侧 LLM 可选启用并默认复用 `CHAT_*` 环境变量，负责本机 summary / tags / intents / `project_context_role` / evidence 预处理；中央服 Central Steward LLM 是必需能力，专注中央服视图治理 |
| 识别与抽取路由 | 必须使用 `ContextEvent -> SourceCollector -> MaterialBundle -> SignalDetector -> RouteRule -> Ability -> EffectApplier` 分层框架 | Route 1 已按 `routes/route-1-project-context-assets.md` 落地，不再按触发时机定义；旧 `workspace_enabled` 触发型语义不保留兼容 |
| 项目视图 / 公共项目 | `projects/` 表示项目维度视图，public / private 是项目治理状态；公共项目不是文件缓存 | 已实现项目维度落盘；Central Steward LLM 可把项目相关资源归入 private project，负责人通过 Agent / MCP / CLI 显式提升为 public project |
| 进度 / 统计 | 方案未定，本轮不实现 | 已移除相关功能入口 |
| 表现层 | 先保持 CLI + MCP，不做设置页 UI | 当前仅提供命令和 MCP |

## 3. 工程结构

```text
shared-context
├── src/shared_context
│   ├── contracts           # 共享协议、Manifest 数据结构、PolicyGate、路径、JSON 存储、HTTP/serde 工具
│   ├── plugin              # Local Sidecar、本机状态、资源发现、extraction 路由、Owner Endpoint、Broker HTTP Client、Context Pack
│   ├── mcp                 # MCP stdio 适配层，服务名 shared-context
│   ├── central             # Team Broker、Central Registry、Central Steward LLM、Broker HTTP 服务
│   ├── cli.py              # ctx / shared-context CLI，调用 plugin / central 的正式入口
│   ├── installer.py        # Cursor / Codex / Claude Code MCP 配置写入
│   └── version.py          # 版本号
├── tests                   # 正式回归测试
├── scripts/windows         # Windows 安装、诊断、启用、清理脚本
├── shared-context.config.json # 团队默认中央服配置
└── docs                    # 实现 Review 与验收记录
```

## 4. 快速使用

开发安装：

```powershell
python -m pip install -e .
```

一键安装并注册 Cursor / Codex / Claude Code MCP：

```powershell
.\scripts\windows\install_or_update.ps1 -Target all -WorkspacePath .
```

这一步会把仓库里的 `shared-context.config.json` 写入本机 `~/.shared-context/config.json`，同时注册 shared-context MCP 和 Cursor / Codex 的用户级 hook adapter，默认启动本机 owner Sidecar。只有当配置里的 central URL 指向本机时，脚本才会同时启动中央 Broker；普通成员机器不会各自启动一套中央服。

或直接使用 CLI：

```powershell
ctx mcp install --target all --workspace-path .
```

注意：`ctx mcp install` 只写入本机运行配置并注册默认用户级 hook，不负责启动 HTTP 服务；需要一键启动时使用 Windows `install_or_update.ps1`，或手动运行 `ctx service start all`。Claude Code 的用户级 hook 不在 `--target all` 默认安装中写入，因为 Cursor 会读取 Claude user hooks 并显示为 `Claude User config`；需要时可显式使用 `ctx mcp install --target claude-code`。

首次启用当前工作区的推荐路径是在 Agent 中输入：

```text
@shared-context 启用当前项目
@shared-context 帮我加载当前项目规则
```

如果尚未初始化，MCP 会返回 `agent_setup_flow`，Agent 会在聊天里询问 user_id；拿到 `gz####` 后，Agent 调用 `setup_workspace_tool` 完成启用。

注意：在 shared-context 语境里，“启用当前项目”表示把当前 Agent 打开的目录接入 shared-context 工作区，做身份 / workspace / 本机索引初始化；不是启动服务器项目、不是运行 npm / Java / Python 服务，也不是打开数据库。

个人权限优先在 Agent 里用自然语言设置，例如：

```text
@shared-context 关闭团队分享，只保留本机推荐
@shared-context 恢复默认权限
@shared-context 允许团队共享
```

Agent 会先调用路由器识别个人权限意图，再预览 `changed_fields` 并请求用户确认，确认后才调用 `set_personal_permissions_tool` 写入本机 `LocalPolicies`。这个入口只控制本机是否参与路由、索引、发布、团队 Broker、owner read-through、个人资产发现等能力，不授予团队角色、不设置项目负责人，也不修改中央服资源 ACL。

CLI fallback：

```powershell
ctx setup --workspace-path . --prompt-user-id
```

诊断：

```powershell
ctx service status all
ctx doctor --workspace-path .
```

本机产品冒烟测试建议先测这一条链路：

```powershell
ctx service start broker --host 0.0.0.0 --broker-port 8766 --token <central-token>
ctx service start sidecar --host 0.0.0.0 --sidecar-port 8765
# Sidecar 优先使用 8765；若被占用会自动改用 18765-18865 中的空闲端口，并写回本机 config.json
ctx service status all
ctx mcp install --target all --workspace-path .
```

然后重启目标 Agent，在 Agent 里输入 `@shared-context 帮我加载当前项目规则`，按返回的 `agent_setup_flow` 填写 `gz####` user_id 并确认启用。跑完后停止和重置：

```powershell
ctx service stop all
ctx dev reset --yes --all --allow-central-reset --remove-mcp --workspace-path .
```

启动 MCP：

```powershell
shared-context-mcp
```

启动内网 HTTP Sidecar / Broker：

```powershell
shared-context-sidecar --host 0.0.0.0 --port 8765 --token <owner-token>
shared-context-broker --host 0.0.0.0 --port 8766 --token <central-token>
```

`ctx serve sidecar/broker` 或上面的脚本入口适合前台开发调试；`ctx service start/stop/status` 适合产品测试和后台运行。

中央服文件默认不在仓库里，而在本机 shared-context 状态目录：

```text
~/.shared-context/team-broker/
  overview/
  resources/
  projects/
  users/
  capabilities/
  timeline/
  indexes/
```

Windows 一键 `start_services.bat` / `stop_services.bat` 是自动模式：central URL 指向本机时会操作 Broker + Sidecar；central URL 指向其他机器时只操作本机 Sidecar。`reset_local_state.bat` 只停止本机 Sidecar 并清理本机状态；`reset_all.bat` 也会先判断 central URL，普通成员机器会降级为本机重置 + MCP 清理，不会停止或清理远端中央服。Broker 会按团队配置读取 central token 并绑定到 `0.0.0.0`，Sidecar 也默认绑定到 `0.0.0.0`，便于中央服按授权回连 owner Sidecar。

未写入中央服配置时，Local Sidecar 仍可做本机 workspace 启用、索引和推荐；当前工作区本机文件只返回 `local_file_references`，由 Agent 原生文件工具读取。发布、公共项目、跨用户 read-through 等团队能力会返回 `central_not_configured`，不会再在插件进程内实例化中央服实现。

中央搜索索引分两层：`by_project / by_user / by_type / by_tag / by_intent / by_question_type` 是稳定、可读的分类薄索引；高基数词项和实体线索放在 `indexes/search/lexical/terms` 与 `indexes/search/lexical/entities` 的固定 shard 中，避免为 `and`、`before` 或每个路径 token 生成大量碎文件。LLM 只看 top candidates 和 compact 摘要，不会整块读取 lexical 索引文件。

## 5. 核心命令

| 命令 | 作用 |
|---|---|
| `ctx ready` | 检查 identity / workspace 是否就绪 |
| `ctx setup` | 注册身份并启用当前 Agent 打开的目录 |
| `ctx setup --prompt-user-id` | CLI fallback：通过 Windows prompt 或命令行填写 user_id |
| `ctx index` | 刷新 Route 1 项目上下文资产治理：项目 rules / skills / workflows / agent assets / project tooling 候选 |
| `ctx artifact <path>` | 登记 artifact manifest，不缓存全文 |
| `ctx recommend` | 从 manifest 推荐资源列表 |
| `ctx read-resource <resource_id> --operation search --query <text>` | 在同事 / 团队可见资源内按 `resource_id` 搜索；当前工作区本机文件返回原生文件工具指引 |
| `ctx read-resource <resource_id> --operation line_range --start-line 1 --line-count 80` | 在同事 / 团队可见资源内读取指定行范围；当前工作区本机文件返回原生文件工具指引 |
| `ctx pack <resource_id>` | 生成 Context Pack；当前工作区本机文件进入 `local_file_references`，不由 shared-context 读取正文 |
| `ctx pack <resource_id> --max-tokens 6000` | 按 token 预算生成 Context Pack，超出时裁剪并说明原因 |
| `ctx publish <resource_id>` | 发布到 Team Broker，默认 owner_read_through；中央服快速写 manifest / search index，并把 Central Steward 治理放入维护队列 |
| `ctx project promote --confirmed-by-user` | 负责人显式把当前 workspace 建立为公共项目视图 |
| `ctx project maintainers --project-id <id> --set gz1270` | 设置公共项目负责人 |
| `ctx revoke <resource_id>` | owner 撤回资源 |
| `ctx serve sidecar/broker` | 前台启动本机或内网 HTTP 服务，适合开发调试 |
| `ctx service start all` | 手动强制后台启动中央 Broker 和本机 Sidecar，并记录 PID / 日志 |
| `ctx service stop all` | 手动强制停止后台中央 Broker 和本机 Sidecar；普通同事建议使用自动判断的 `stop_services.bat` |
| `ctx service status all` | 查看后台服务 PID、状态和记录文件 |
| `ctx mcp install --target all` | 注册 Cursor / Codex / Claude Code MCP，并默认注册 Cursor / Codex 用户级 hook adapter |
| `ctx mcp uninstall` | 移除 shared-context 自己写入的 MCP 注册，保留其它 MCP 服务 |
| `ctx config show` | 查看本机 shared-context 运行配置，敏感字段会脱敏 |
| `ctx config init --overwrite` | 从团队默认配置重写本机运行配置 |
| `ctx doctor` | 诊断 Sidecar、Broker、Registry、审计和缓存边界 |
| `ctx dev reset --yes` | 停止本机 Sidecar，清理本机 shared-context 状态，不修改业务工作区 |
| `ctx dev reset --yes --all --allow-central-reset --remove-mcp` | 中央服机器全量重测清理：停止服务，删除本地状态、中央服文件状态和 shared-context MCP 注册；普通同事建议使用自动判断的 `reset_all.bat` |

## 6. 身份规则

`user_id` 当前采用手填方案，但不要求用户记复杂命令。普通路径是 Agent 在首次 `@shared-context` 触发时通过聊天询问；CLI 可通过 `--prompt-user-id` 弹出 Windows 输入框或回退到命令行输入。

当前校验规则：

| 规则 | 说明 |
|---|---|
| 格式 | `gz` + 4 位数字 |
| 示例 | `gz1270` |
| 正则 | `^gz\d{4}$` |
| 归一化 | 自动 trim 并转小写 |
| 禁止 | 中文、空格、姓名拼音、工号外的任意前缀或后缀 |

## 7. LLM 配置口径

shared-context 的 LLM 分两层：

| LLM 类型 | 位置 | 用途 | 当前状态 |
|---|---|---|---|
| 插件侧 LLM | Local Sidecar / Agent 插件侧 | 本机抽取、摘要、标签、证据整理、资源类型识别 | 可选启用；优先复用已有 description，缺失时生成轻量预处理字段，失败降级到确定性摘要。 |
| 中央服 LLM | Team Broker / Central Server | Central Steward 仓库治理、分类分流、去重、维护、治理置信度、风险降权、读取风险策略、维护任务队列 | 必需能力；默认不阻塞发布 / 启用项目，资源先入 manifest 和搜索索引，再由维护队列异步治理；工程层负责 schema 校验、权限边界、落盘、推荐降权、读取风险阻断和审计。 |

插件侧 LLM 和中央服 LLM 不是同一个治理角色。插件侧 LLM 只能处理本机授权材料，目标是把本机文件先整理成更好的 manifest；中央服 LLM 只能处理中央服已登记的 manifest / view slice / 授权摘要，目标是做团队目录治理。

本机预处理策略：

| 情况 | 行为 |
|---|---|
| skill / rule / workflow 已声明 `description` | 直接复用 description，不调用插件侧 LLM。 |
| 无 description 且插件侧 LLM 可用 | 生成 summary、tags、intents、examples、`project_context_role` 和项目绑定证据。 |
| 插件侧 LLM 不可用、失败或返回非法 | 降级为确定性摘要和路径 / 类型规则，索引不阻塞。 |
| 上传外部事实型资源到中央服 | Route 1 等只上传 manifest / summary / tags / hash / relative_path / owner_endpoint_id 等安全字段，不上传项目源文件正文。 |

`design_thinking` Route 的本地 LLM 只根据授权聊天安全投影和 Artifact 正文生成有界 `Design Change Proposal`；中央 Broker 的独立后台 worker 按 governed scope + 上层 object identity，把不同窗口、Codex / Cursor / Claude Code 和 endpoint 的兼容 Proposal 合并为一个 canonical `summary + evolution_text` revision。Proposal 与 canonical Note 都不包含原始聊天、LLM 思维链或项目文件正文。`upload_enabled + team_broker_enabled` 控制是否提交，`share_enabled` 只控制是否扩大现有 ACL，不新增权限。

生成正文采用有界快照，而不是永久完整 revision 链：每个资源在本机和中央都只保留 `latest.md/json`、`previous.md/json` 与最多 100 条无正文的 `history.json`。新设备直接恢复 latest；parent/base hash 只校验当前写入。中央判断 Proposal 已被当前 canonical 吸收时返回 `noop`，不因 LLM 重新措辞增版。queued / retryable / conflict Proposal 保留独立文件，普通终态 Proposal 删除正文，只在单个 `receipts.json` 中保留最多 5000 条幂等回执。

该 Route 只支持当前 `Admission -> Design Change Proposal -> central canonical revision` 契约：不接受旧 one-pass LLM 输出，不保留本地 Note 直接发布中央的入口，不读取无原生 turn 边界的旧 Codex transcript，也不迁移旧 adoption 状态。旧数据由试用环境清库重建，不在运行时代码中维护兼容层。

Design Artifact 先批量分类并做父对象分组：只有产品 / 主要能力、系统 / 框架 / 跨模块约束和整体视觉系统成为独立 `design_artifact`；具体路由、组件和动效作为父对象的 `artifact_members`，使用端仍可定位其相对路径。开发 skill、守门 Agent、代码审查 / 测试工具和个人开发工作流默认不进入 Design Route，除非证据明确说明它本身是面向最终用户的产品能力。LLM 只输出唯一的 `artifact_disposition`，内部布尔状态由工程派生；单项分类修复失败只重试该文档，不阻塞同批合法项。精确 current-solution 查询走工程快速路径；歧义、宽泛和原因类查询才调用中央 LLM，语义缓存按实际 top-K candidate digest 失效。

Design 治理只覆盖产品、技术、美术三类持久设计对象。后台先运行 Admission Pass，依次判断 Persistent Object、Design Value 和 governed object binding；只有 `bound` 对象才进入 Note Maintenance Pass。分享稿、汇报、普通文档编辑和一次性执行过程不会生成 Note；对象有长期价值但归属不足时只写本机 `runtime/design-thinking/unbound-candidates.json`，不会进入 Manifest、中央队列或搜索。聊天所在 source workspace 与对象真实 governed scope 分开保存，跨 workspace 继续讨论不会改变既有对象的归属或 ACL。

`design_thinking` 首次接管只读取 adoption boundary 之前滚动最近 30 天且有可靠时间戳的聊天，以覆盖三到四周前仍有价值的设计测试和讨论。Codex 历史优先使用原生 Handoff Summary、用户输入和 `task_complete.last_agent_message` 构造窗口安全投影；双重消息表示、reasoning、工具调用 / 输出、token、patch、过程播报，以及强签名的 AGENTS/environment/system-reminder/中断注入不会进入设计治理 LLM。当前增量和显式治理请求优先于历史 backfill。旧 14 天 adoption 状态不迁移、不保留运行时兼容；试用环境按当前 30 天契约清库重建。

首次接管完成后，普通 reconcile 不再枚举 Codex / Claude Code / Cursor 的历史目录。当前聊天由 Hook 在事件节流前写入本机 conversation inbox：只保留 user、原生 compact summary 和 assistant final，按 turn/content hash 幂等去重；Route 每次只消费 `last_processed_cursor..high_watermark`。Codex / Claude Code 的 `Stop` 仅从已记录 transcript byte offset 读取本 turn 新增尾部，Cursor 历史不可安全读取时从启用后的 `beforeSubmitPrompt` / `afterAgentResponse` 开始。inbox 正文使用 14 天 retention cutoff，活跃窗口按日机会式清理、后台 reconcile 清理 workspace；正文不进入 ContextEvent、audit、diagnostic 或中央服。

中央服 LLM 配置使用 OpenAI API 兼容变量。默认读取项目通用 `CHAT_API_KEY`，也可以用中央服专用变量覆盖：

| 配置 | 环境变量 |
|---|---|
| Endpoint | `SHARED_CONTEXT_CENTRAL_LLM_ENDPOINT`；未设置时读取 `CHAT_ENDPOINT`；默认 `https://aicode-api.gz4399.com/api` |
| Model | `SHARED_CONTEXT_CENTRAL_LLM_MODEL`；未设置时读取 `CHAT_MODEL`；默认 `gpt-5.5` |
| API Key | 优先读取 `SHARED_CONTEXT_CENTRAL_LLM_API_KEY`，否则读取 `SHARED_CONTEXT_CENTRAL_LLM_API_KEY_ENV` 指向的变量；默认变量名为 `CHAT_API_KEY` |
| 同步发布治理 | `SHARED_CONTEXT_CENTRAL_STEWARD_SYNC_ON_PUBLISH=1` 仅用于诊断 / 同步分类测试；产品默认是 `0`，发布不等待中央 LLM |
| 批量治理大小 | `SHARED_CONTEXT_CENTRAL_STEWARD_BATCH_SIZE`，默认 `3`；只批量传 manifest 摘要、标签、意图和轻量相关候选，不上传正文 |

插件侧 LLM 和中央服 LLM 使用不同前缀：

| 配置层 | 前缀 |
|---|---|
| 插件侧 LLM | `SHARED_CONTEXT_PLUGIN_LLM_*` |
| 中央服 LLM | `SHARED_CONTEXT_CENTRAL_LLM_*` |

插件侧 LLM 默认读取当前通用环境变量，不需要普通用户再填第二套 key：

| 配置 | 环境变量 |
|---|---|
| Enabled | `SHARED_CONTEXT_PLUGIN_LLM_ENABLED`，默认 `auto`：有 key 时尝试，失败安全降级。 |
| Endpoint | `SHARED_CONTEXT_PLUGIN_LLM_ENDPOINT`；未设置时读取 `CHAT_ENDPOINT`。 |
| Model | `SHARED_CONTEXT_PLUGIN_LLM_MODEL`；未设置时读取 `CHAT_MODEL`。 |
| API Key | 优先读取 `SHARED_CONTEXT_PLUGIN_LLM_API_KEY`，否则读取 `SHARED_CONTEXT_PLUGIN_LLM_API_KEY_ENV` 指向的变量；默认变量名为 `CHAT_API_KEY`。 |
| Design 后台超时 | `SHARED_CONTEXT_DESIGN_LLM_TIMEOUT_SECONDS`，默认 `120`；独立于交互式 `SHARED_CONTEXT_PLUGIN_LLM_TIMEOUT_SECONDS`。 |
| 后台维护兜底周期 | `SHARED_CONTEXT_BACKGROUND_MAINTENANCE_SECONDS`，默认 `300`；只用于丢失 wake signal、重启和 retry 恢复，不再决定首次处理延迟。 |
| 后台 wake 检查 | `SHARED_CONTEXT_BACKGROUND_WAKE_POLL_SECONDS`，默认 `1`；只检查本机轻量 durable signal，不扫描历史、不调用 LLM。 |

工程不会把 API Key 写入源码或文档。Central Steward LLM 输出结构化 action，经工程层校验后更新 Manifest / View / Index，并在 `timeline/steward_actions` 记录原因；`risk_flags` 会进入推荐降权、确认提示和高风险读取 / snapshot 阻断，`duplicate_hint` / `maintenance_actions` / pending 重试会进入 `timeline/maintenance_jobs`，可通过 `ctx maintenance run` 或 MCP 的 `run_central_maintenance_tool` 非破坏性处理。发布快路径会先把资源写入 `resources`、授权摘要和 `indexes/search`，并记录 `llm_deferred_to_maintenance`；任何 LLM 都不能绕过 RouteRule / Ability / EffectApplier 直接写权威状态。缺少 key、调用失败或返回非法 schema 时，资源只保留在 `resources` 和基础 owner/user 索引中，`central_steward_status=pending`，不会用写死逻辑伪造分类结果。

## 8. 数据边界

- 默认登记 Resource Manifest（资源清单）、摘要、hash、标签、权限和 locator，不长期缓存完整正文。
- 同事本机资源只能通过 HTTP owner-side read-through 按 `resource_id` 只读读取。
- Team Broker 第一版使用本地 JSON 文件视图，已按 `overview / resources / projects / users / capabilities / timeline / indexes` 落盘。
- 安装脚本会从 `shared-context.config.json` 写入本机中央服配置，Local Sidecar 自动通过 HTTP Broker 发布、列出和 read-through。
- 插件目录不 import 中央服实现；MCP 只调用插件侧 API；中央服不 import 插件实现。根包只保留 `cli.py`、`installer.py`、`version.py` 和包初始化文件。
- 云文档、功能统计、产品 UI 当前冻结，等方案明确后再进入实现。

中央服最终产品视角的目录结构：

```text
team-broker
├── overview
├── resources
│   └── authorized_summaries
├── projects
├── users
│   └── owner-endpoints.json
├── capabilities
├── timeline
│   ├── steward_actions
│   └── maintenance_jobs
├── indexes
│   ├── by_project
│   ├── by_user
│   ├── by_tag
│   ├── by_intent
│   └── by_type
└── audit.jsonl
```

当前代码已按上述产品视图落盘。`projects/` 现在表示项目维度，不再只表示公共项目。普通资源发布不会自动创建 public project；当 Central Steward LLM 将资源分到 `projects` 且能识别 workspace / repo fingerprint 时，会创建或更新 private project view，并写入 `indexes/search/by_project` 搜索薄索引。负责人显式确认后，项目才会升级为 public project，并启用 official resource 权限模型与公共项目本地 checkout 优先命中；official resource 挂载当前已有 Broker / HTTP 内部 API，CLI / MCP 操作入口待补。

中央服配置文件：

| 配置位置 | 作用 |
|---|---|
| `shared-context.config.json` | 团队默认配置，团队维护一次，普通成员不需要改 IP。 |
| `~/.shared-context/config.json` | 安装脚本写入的本机运行配置，Sidecar 默认读取这里。 |

环境变量 `SHARED_CONTEXT_BROKER_URL` / `SHARED_CONTEXT_BROKER_TOKEN` / `SHARED_CONTEXT_OWNER_URL` / `SHARED_CONTEXT_OWNER_TOKEN` 仍保留为高级调试覆盖入口，不是普通新人必填项。

## 8.1 项目视图、公共项目与中央服目录口径

启用项目的产品含义是把当前 Agent 打开的目录纳入 shared-context 的本机可读、可索引、可路由范围；它不等于默认上传项目内容，也不等于把当前目录变成公共项目。

`projects/` 表示项目维度视图，不表示“只有公共项目”。项目负责人进入真实项目目录后，在 Agent 中声明“把当前项目作为公共项目管理”，系统沿用普通 workspace 识别流程，把已有项目视图提升为 public project，保存项目识别信息、repo fingerprint、负责人和 official resource id；独立 route config 结构待后续补齐，当前路由线索主要保存在 route hint / steward action / indexes 中。

| 场景 | 当前产品规则 |
|---|---|
| 普通用户启用目录 | 创建本机 workspace、本机 manifest、本机索引和路由输入，不自动创建 public project。 |
| LLM 判定资源服务某项目 | 资源进入项目维度；如果没有已匹配项目，中央服可创建 private project view。 |
| 公共项目 | private project 经过负责人显式确认后升级为 public project，才能启用 official resource 权限模型和公共项目本地 checkout 命中；official resource 的 CLI / MCP 管理入口待补。 |
| 项目公共文件 | 如果所有开发者都 checkout 到本地，中央服不缓存正文，只保存必要索引。 |
| 中央服目录 | 按 overview / resources / projects / users / capabilities / timeline / indexes 组织 Manifest、视图、索引和审计。 |

该产品口径已写入方案。`@shared-context 把当前项目提成公共项目` 会走显式 public project 提升；普通用户启用目录只建立本机 workspace 和本机索引。项目负责人可以用 `ctx project maintainers` 设置负责人 id。治理端 Route 1 已重新定义为“项目上下文资产治理”，`workspace_enabled` 只是触发事件之一。

本地文件判断采用三档：

| 判断 | 行为 |
|---|---|
| `owner_endpoint_id == 当前 local_device_id` | 同设备资源，优先返回本机文件引用。 |
| 当前资源属于当前 workspace | 返回 `local_file_references`，Agent 用原生文件工具读取。 |
| 公共项目资源且当前 checkout 的 Git remote / SVN 指纹与项目匹配，`relative_path` 本地存在 | 返回当前 checkout 的本地文件引用；找不到则回退 read-through / snapshot。 |

## 8.2 治理端路由框架恢复口径

当前代码已在 `src/shared_context/plugin/extraction/` 按 `routes/route-1-project-context-assets.md` 落地以下主链路；Route 1 是项目上下文资产治理，旧 `workspace_enabled` 触发型语义不再保留兼容：

```text
ContextEvent
  -> EventRouter
  -> SourceCollector
  -> MaterialBundle
  -> ExtractionContext
  -> SignalDetector
  -> ContextSignal + evidence
  -> ExtractionRouteRule
  -> ExtractionPlan
  -> ExtractionAbility
  -> ContextEffect
  -> EffectApplier
```

新 Route 1 按治理目标定义，`workspace_enabled`、`ctx index`、用户说“刷新当前项目规则”等事件都只是触发入口。

Route 1 只处理项目上下文资产：

```text
project_context_assets
  -> 收集当前 workspace 内允许的项目 rules / skills / workflows / agent assets / project tooling 候选
  -> 结合内容意图、项目绑定、使用对象、可执行性和权限边界判断 project_context_role
  -> 高置信资产写本机 manifest，并在策略允许时提交 manifest-only 到中央服
  -> 不确定候选进入 pending/review hint，不按路径硬判
```

第一阶段不处理：

- artifact 路由。
- 聊天窗口和 hook。
- 同事补充。
- 任务完成 / 方法论蒸馏。
- 进度统计。
- file watcher。

恢复时需要坚持：

- Detector 只产出带 evidence 的 `ContextSignal`，不直接建 manifest、不写 queue、不发中央服。
- RouteRule 只把 signal 转成 plan，不读取任意路径，不直接写状态。
- Ability 只输出 `ContextEffect`。
- EffectApplier 统一负责本机 runtime/cache、manifest、route hint、中央服 manifest-only 提交和审计写入；中央服 view/index 由 Central Steward 处理。
- 插件侧 LLM 可以辅助本机 Detector / Ability，但只能处理本机授权材料，输出 summary / tags / intents / examples / `project_context_role` / evidence 等中间字段；不能决定权限、发布或中央服视图。
- Central Steward LLM 可以自动分类分流，但必须挂在 Central Steward Ability 下输出结构化 action，经校验后通过 Effect 自动落库。

## 9. 测试

```powershell
python -m pytest -p no:cacheprovider
```

当前正式测试覆盖：

- 首次启用和身份缺失流程。
- Agent 对话式 `agent_setup_flow` 可完成 user_id 填写和 workspace 启用。
- 当前目录作为 workspace 边界，不自动提升到 Git / SVN 根。
- Registry 和 list / inspect 不返回完整正文。
- `read_context_resource` / `ctx read-resource` 支持按 `resource_id` 做 summary、search、line_range、full_text 渐进读取；当前工作区本机文件返回原生文件工具指引。
- Context Pack 的 loaded / local_file_references / skipped / boundaries / must_not_claim。
- Context Pack `max_tokens` 裁剪和裁剪说明。
- Team Broker owner-side read-through 只按 `resource_id` 通过 HTTP Owner Endpoint 读取。
- Team Broker owner-side read-through 支持资源内 search / line_range，不暴露 owner 机器上的 locator。
- Team Broker 发布资源后先写入 `resources / users / indexes / overview`；`projects` / `capabilities` 由后续 Central Steward LLM 的 `view_route`、项目身份或 official resource 关系驱动，不靠资源类型或路径写死推断。
- 使用端只能基于本机资源或当前用户可见团队资源继续 inspect / check / pack，不能靠猜 resource_id 读取隐藏团队资源。
- LLM 分到 `projects` 的资源会进入项目维度索引；未匹配公共项目时创建 private project view，负责人显式提升为 public project 后才允许 official resource 挂载，挂载要求 maintainer 权限；当前挂载能力已有 Broker / HTTP 内部 API，CLI / MCP 入口待补。
- Sidecar 通过 HTTP Broker 发布、列出和加载团队资源。
- 安装器会写入本机中央服配置，Sidecar 可不依赖环境变量接入 HTTP Broker。
- HTTP Sidecar token 校验和 HTTP owner read-through。
- Route 1 已按项目上下文资产治理落地；代码验收以 `routes/route-1-project-context-assets.md` 为准，旧 `workspace_enabled` 触发型语义不作为兼容目标。高置信项目上下文资产会 manifest-only 自动提交中央服，不确定候选进入 pending/review。
- Route 1 和 `read_context_resource` 会写 source fingerprint cache，仅保存 hash / mtime / size / access_status / 操作边界，不缓存正文、命中片段或 query。
- Design Route 的 30 天历史边界、Codex 原生 summary / turn final 投影、双记录去重、执行噪声排除、旧历史过滤和当前增量优先级。
- MCP JSON-RPC tools/list 返回显式 inputSchema，initialize 版本读取包版本；FastMCP / Cursor 路径保留真实函数签名，20 个工具都有字段级 schema，避免参数退化为 `kwargs`；新增个人权限工具支持 Agent 对话式预览和确认写入；`@shared-context 启用当前项目` 会被路由为 workspace setup，不会被解释成启动业务服务器。
- 服务生命周期和全量重测清理：`ctx service start/stop/status`、`ctx mcp uninstall`、`ctx dev reset --all --allow-central-reset --remove-mcp`；Windows bat 默认按中央服地址自动降级，避免成员机器误清中央服资源。
- Central Steward LLM 默认由维护队列触发，分类、分流、更新治理置信度、提示重复/风险、记录 `llm_classification` / `duplicate_hint` / `maintenance_action` steward action；发布快路径先记录 `llm_deferred_to_maintenance`，LLM 缺失或非法时记录 `llm_required_but_unavailable` / `llm_invalid_response` 并等待重试。使用端在线推荐重排待接入，当前推荐由确定性 manifest scoring 完成。
- Project View、Steward Action、Maintenance Job 具备文件落盘结构。
- 项目负责人设置入口要求团队管理员或现有项目负责人；首次公共项目负责人配置允许 bootstrap。
- 使用端 visible catalog cache 有 TTL、catalog_version、permission_version 和离线 stale fallback；Broker 不可用时可支撑 inspect / summary 级渐进披露，Broker 在线确认权限变化时不使用旧缓存，不缓存同事正文。
- 同设备资源和公共项目本地 checkout 会优先本地化为 `local_file_references`，公共项目未命中本地文件时回退 shared-context 授权读取链。
- publish 会写入 Team Broker，并由 Central Steward 维护队列异步分流；public project 提升仍需要负责人显式确认。
- owner offline 时使用授权摘要快照 fallback。
- Cursor / Codex / Claude Code MCP 安装配置写入。
- owner offline、撤回和 MCP 工具描述。

## 10. 关联文档

- `../任务卡.md`
- `../产品方案.md`
- `../确定性上下文加载MVP技术方案.md`
- `../完整实现任务书.md`
- `docs/implementation_review.md`
